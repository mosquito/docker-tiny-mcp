"""HTTP and stdio entry points.

Settings precedence: the command line, the DOCKER_TINY_MCP_* environment, then
the config file.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from configparser import ConfigParser
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import argclass
from aiodocker import Docker
from aiohttp import web
from aiohttp_tiny_mcp import AdapterSet, CacheHint, Endpoint, Icons, Registry, run_stdio
from aiohttp_tiny_mcp.auth import Authorization, Header, Query
from aiohttp_tiny_mcp.auth.jwt import HMACJWTVerifier
from aiohttp_tiny_mcp.console import Console
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore, SqliteStorage

from .consent import LEVELS, Confirmation, Policy
from .events import announce_tools, watch
from .models import DEFAULT_CREATE_LIMITS, CreateLimits
from .runs import Runs
from .server import build
from .shares import Shares, Sharing, VolumeReader
from .uploads import Uploading, Uploads

log = logging.getLogger("docker_tiny_mcp")


class JWT(argclass.Group):
    """HS256 JWT authentication with a pre-shared key."""

    psk: str = argclass.Secret(
        default="",
        help=(
            "Pre-shared key, at least 32 bytes. Prefer the config file or the "
            "environment variable: another user on this machine can read a command line."
        ),
    )
    audience: str = argclass.Argument(
        default="",
        help=(
            "Public URL of this endpoint. A token must name it in 'aud', and it is "
            "published as the protected resource. Required with a pre-shared key."
        ),
    )
    issuer: str = argclass.Argument(
        default="",
        help="Required 'iss' claim. Empty accepts a token from any issuer.",
    )
    query_token: bool = argclass.Argument(
        default=False,
        action=argclass.Actions.STORE_TRUE,
        help=(
            "Read the 'token' query argument if the Authorization header is empty or missing. "
            "The access log masks that argument. The URL still reaches browser history "
            "and client settings."
        ),
    )


CONFIRM_TOOL = argclass.EnumArgument(Confirmation, lowercase=True, required=False)


class Confirm(argclass.Group):
    mode: str = argclass.Argument(
        "--confirm",
        default="destructive",
        env_var="DOCKER_TINY_MCP_CONFIRM",
        choices=LEVELS,
        help="Default confirmation policy for tools without an override.",
    )
    commit: Confirmation | None = CONFIRM_TOOL
    containers: Confirmation | None = CONFIRM_TOOL
    create: Confirmation | None = CONFIRM_TOOL
    create_volume: Confirmation | None = CONFIRM_TOOL
    events: Confirmation | None = CONFIRM_TOOL
    exec: Confirmation | None = CONFIRM_TOOL
    images: Confirmation | None = CONFIRM_TOOL
    logs: Confirmation | None = CONFIRM_TOOL
    networks: Confirmation | None = CONFIRM_TOOL
    prune: Confirmation | None = CONFIRM_TOOL
    pull: Confirmation | None = CONFIRM_TOOL
    read: Confirmation | None = CONFIRM_TOOL
    remove: Confirmation | None = CONFIRM_TOOL
    remove_image: Confirmation | None = CONFIRM_TOOL
    remove_volume: Confirmation | None = CONFIRM_TOOL
    restart: Confirmation | None = CONFIRM_TOOL
    run: Confirmation | None = CONFIRM_TOOL
    share: Confirmation | None = CONFIRM_TOOL
    start: Confirmation | None = CONFIRM_TOOL
    stats: Confirmation | None = CONFIRM_TOOL
    stop: Confirmation | None = CONFIRM_TOOL
    tag: Confirmation | None = CONFIRM_TOOL
    untag: Confirmation | None = CONFIRM_TOOL
    upload_start: Confirmation | None = CONFIRM_TOOL
    upload_status: Confirmation | None = CONFIRM_TOOL
    volumes: Confirmation | None = CONFIRM_TOOL
    wait: Confirmation | None = CONFIRM_TOOL
    write: Confirmation | None = CONFIRM_TOOL

    def policy(self) -> Policy:
        return Policy(
            self.mode,
            overrides={
                name: value
                for name in self.__annotations__
                if isinstance(value := getattr(self, name), Confirmation)
            },
        )


class ConfigDefaults(argclass.INIDefaultsParser):
    """Map the old INI confirmation mode to the confirm group."""

    def parse(self) -> Mapping[str, Any]:
        values = super().parse()
        confirm = values.get("confirm")
        if isinstance(confirm, str):
            self._values["confirm"] = {"mode": confirm}
        elif isinstance(confirm, dict) and "mode" not in confirm:
            # The confirm section replaces the same key from DEFAULT.
            ini = ConfigParser(allow_no_value=True, strict=self._strict)
            ini.read(self.loaded_files)
            if (mode := ini.defaults().get("confirm")) is not None:
                confirm["mode"] = mode
        return self._values


#: The values of the stdio options. They are the values of the URL parameters
#: `tools`, `resources`, `prompts` and `extensions` of the HTTP endpoint.
TOOL_FORMS = ("native", "code")
RESOURCE_FORMS = ("native", "tool", "code")
PROMPT_FORMS = ("native", "resource", "tool", "code")
EXTENSION_FORMS = ("native", "core")


class Parser(argclass.Parser):
    """docker-tiny-mcp -- an MCP server for Docker."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("config_parser_class", ConfigDefaults)
        super().__init__(*args, **kwargs)

    state: Path = argclass.Argument(
        default=Path("docker-tiny-mcp.sqlite3"),
        help="SQLite file holding sessions and events. Several workers may share one.",
    )
    docker_url: str = argclass.Argument(
        default="",
        help="Where the daemon is. Empty means the usual socket for this machine.",
    )
    unprivileged: bool = argclass.Argument(
        default=False,
        help="Forbid host mounts and privileged container access; allow named local volumes.",
    )
    network: str = argclass.Argument(
        default="",
        help="Fix the container network and disable network management tools.",
    )
    max_shm_size: int = argclass.Argument(
        default=DEFAULT_CREATE_LIMITS.max_shm_size,
        help="Maximum explicit /dev/shm size in MiB for the create tool.",
    )
    no_share: bool = argclass.Argument(
        default=False,
        help="Turn off the share tool, its links and its nginx container.",
    )
    no_upload: bool = argclass.Argument(
        default=False,
        help="Turn off the upload tools and their links.",
    )
    upload_max_bytes: int = argclass.Argument(
        default=1024**3,
        help="The largest file in bytes that the upload tools accept.",
    )
    upload_dir: str = argclass.Argument(
        default="",
        help=(
            "Directory of the temporary files of uploads. One file can have "
            "--upload-max-bytes bytes. Empty means the temporary directory of the system."
        ),
    )
    no_code_mode: bool = argclass.Argument(
        default=False,
        help=(
            "Turn off the code_mode tool, which runs a sandboxed Python program that "
            "combines tool calls. The tool needs Python 3.11 or later."
        ),
    )
    code_mode_timeout: float = argclass.Argument(
        default=300.0,
        help=(
            "Seconds that one code_mode program can run. The time includes the wait "
            "for a worker and the tool calls. A timeout does not undo completed changes."
        ),
    )
    code_mode_turn_timeout: float = argclass.Argument(
        default=1.0,
        help=(
            "Seconds that one code_mode program can compute between two calls. "
            "The limit stops a program that does not call the server, such as an endless loop."
        ),
    )
    code_mode_user_concurrency: int = argclass.Argument(
        default=16,
        help="Programs of one user that code_mode runs at the same time.",
    )
    code_mode_max_calls: int | None = argclass.Argument(
        default=None,
        help=(
            "Calls that one code_mode program can make. Tool calls, resource reads, "
            "prompt requests and calls to the sandbox module count. Without a value, "
            "the limit of aiohttp-tiny-mcp applies."
        ),
    )
    share_image: str = argclass.Argument(
        default="nginx:alpine",
        help=(
            "Image of the nginx container that serves shared volume files, and of the "
            "container through which an upload writes into a volume. It must "
            "have nginx and a shell. The server pulls the image if it is missing."
        ),
    )
    share_publish: str = argclass.Argument(
        default="127.0.0.1",
        help=(
            "Where Docker publishes nginx of the share container on its host: "
            "ADDRESS or ADDRESS:PORT. Without a port, Docker selects one."
        ),
    )
    share_upstream: str = argclass.Argument(
        default="",
        help=(
            "URL at which this server reaches nginx of the share container. Empty "
            "means the published address. Set it if the Docker daemon is on another host."
        ),
    )
    stdio: bool = argclass.Argument(
        default=False,
        help="Talk over standard input and output instead of listening on a port.",
    )
    stdio_mcp: str | None = argclass.Argument(
        default=None,
        choices=AdapterSet.default().versions,
        help=(
            "Use this protocol revision for stdio clients, as `?mcp=` does for HTTP. "
            "Without a value, the server and the client agree on a revision."
        ),
    )
    stdio_tools: list[str] = argclass.Argument(
        choices=TOOL_FORMS,
        default=[],
        help=(
            "Show stdio clients the Docker tools (native), code_mode (code) or both. "
            "Without a value, the clients see both."
        ),
    )
    stdio_resources: list[str] = argclass.Argument(
        choices=RESOURCE_FORMS,
        default=["native"],
        help=(
            "Give stdio clients native resources, resource tools (tool), resources "
            "inside code_mode (code), or more than one of them."
        ),
    )
    stdio_prompts: list[str] = argclass.Argument(
        choices=PROMPT_FORMS,
        default=["native"],
        help="Select one or more prompt interfaces for stdio clients.",
    )
    stdio_extensions: list[str] = argclass.Argument(
        choices=EXTENSION_FORMS,
        default=[],
        help=(
            "Select the form of the extensions for stdio clients on a revision with "
            "native extensions: their methods only (native), or also their tools (core)."
        ),
    )
    jwt = JWT(
        title="JWT authentication",
        description="Verify an HS256 JWT on every HTTP request. Without a key, nothing is asked.",
    )
    host: str = argclass.Argument(default="127.0.0.1", help="Address to listen on.")
    port: int = argclass.Argument(default=8080, help="Port to listen on.")
    path: str = argclass.Argument(default="/mcp", help="Path to mount the endpoint at.")
    console: str = argclass.Argument(
        default="/console",
        help="Path to mount the web console at. Empty turns it off.",
    )
    allowed_origin: frozenset[str] = argclass.Argument(
        default=[],
        nargs=argclass.Nargs.ZERO_OR_MORE,
        type=str,
        converter=frozenset,
        help=(
            "Browser origins to accept. Any Origin not listed is refused. The "
            "environment variable and the config file hold a Python list, such "
            'as ["https://docker.example.com"].'
        ),
    )
    confirm = Confirm(
        title="Tool confirmations",
        description="Set a tool to ask or allow. Omit it to use the default policy.",
    )
    session_ttl: int = argclass.Argument(default=3600, help="Seconds a session lives without use.")
    generate_config = argclass.Argument(
        action=argclass.GenerateConfigAction,
        generator=argclass.INIConfigGenerator,
        metavar="FILE",
        help=(
            "Write every setting and its default to a config file, then exit. "
            "'-' writes to standard output."
        ),
    )
    log_level: str = argclass.Argument(
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="How much this server writes to its own log.",
    )


def authentication(parser: Parser) -> Authorization | None:
    """Build the Bearer policy from the pre-shared key, or nothing without a key.

    The audience is the endpoint's public URL. It is what a token must name, and
    what the endpoint publishes as its protected resource.
    """
    key = str(parser.jwt.psk)
    if not key:
        return None
    if not parser.jwt.audience:
        raise SystemExit("--jwt-audience is required with a pre-shared key")
    verifier = HMACJWTVerifier(key, issuer=parser.jwt.issuer, audience=parser.jwt.audience)
    header = Header("Bearer")
    sources = (header, Query("token")) if parser.jwt.query_token else (header,)
    return Authorization(verifier, resource=parser.jwt.audience, sources=sources)


def check_stdio_forms(parser: Parser, code_mode: bool) -> None:
    """Refuse stdio options that the server cannot serve, and name the option.

    `run_stdio` refuses the same values with a traceback. The environment and
    the config file can hold a value that is not one of the choices.
    """
    for flag, forms, allowed in (
        ("--stdio-tools", parser.stdio_tools, TOOL_FORMS),
        ("--stdio-resources", parser.stdio_resources, RESOURCE_FORMS),
        ("--stdio-prompts", parser.stdio_prompts, PROMPT_FORMS),
        ("--stdio-extensions", parser.stdio_extensions, EXTENSION_FORMS),
    ):
        if unknown := sorted(set(forms) - set(allowed)):
            raise SystemExit(f"{flag} must be {', '.join(allowed)}, not {', '.join(unknown)}")
    tools = parser.stdio_tools
    if "code" in tools and not code_mode:
        raise SystemExit("--stdio-tools code needs Code Mode")
    shown = code_mode and (not tools or "code" in tools)
    for flag, forms in (
        ("--stdio-resources", parser.stdio_resources),
        ("--stdio-prompts", parser.stdio_prompts),
    ):
        if "code" in forms and not shown:
            raise SystemExit(f"{flag} code needs Code Mode and code in --stdio-tools")


def assemble(parser: Parser) -> tuple[Registry, SqliteStorage, Docker, Sharing | None]:
    """Build the server from settings, independently of command-line parsing.

    The last value is the share feature. It is None on stdio, which has no URL to
    share, and when the settings turn it off. The registry provides the upload
    feature under the same conditions.
    """
    if parser.upload_max_bytes <= 0:
        raise SystemExit("--upload-max-bytes must be greater than 0")
    if parser.code_mode_timeout <= 0:
        raise SystemExit("--code-mode-timeout must be greater than 0")
    if parser.code_mode_turn_timeout <= 0:
        raise SystemExit("--code-mode-turn-timeout must be greater than 0")
    if parser.code_mode_user_concurrency <= 0:
        raise SystemExit("--code-mode-user-concurrency must be greater than 0")
    if parser.code_mode_max_calls is not None and parser.code_mode_max_calls <= 0:
        raise SystemExit("--code-mode-max-calls must be greater than 0")
    code_mode = not parser.no_code_mode and find_spec("pydantic_monty") is not None
    if parser.stdio:
        check_stdio_forms(parser, code_mode)
    create_limits = CreateLimits(max_shm_size=parser.max_shm_size)
    storage = SqliteStorage(parser.state)
    client = Docker(url=parser.docker_url) if parser.docker_url else Docker()
    catalogue = CacheHint(cache_ttl=60, scope="private")
    sharing = None
    if not (parser.stdio or parser.no_share):
        try:
            reader = VolumeReader(
                client,
                parser.share_image,
                publish=parser.share_publish,
                upstream=parser.share_upstream,
            )
        except ValueError as error:
            raise SystemExit(str(error)) from error
        sharing = Sharing(Shares(storage), reader)
    uploading = None
    if not (parser.stdio or parser.no_upload):
        uploading = Uploading(
            Uploads(storage),
            client,
            parser.share_image,
            max_bytes=parser.upload_max_bytes,
            directory=parser.upload_dir or None,
        )
    registry = Registry(
        "docker",
        version("docker-tiny-mcp"),
        icons=[Icons.BOX],
        website_url="https://github.com/mosquito/docker-tiny-mcp",
        hub=SqliteHub(storage),
        session_store=SqliteSessionStore(storage),
        session_ttl_seconds=parser.session_ttl,
        auth=authentication(parser),
        cache_hints={
            "tools/list": catalogue,
            "prompts/list": catalogue,
            "resources/list": catalogue,
            "resources/templates/list": catalogue,
        },
    )
    return (
        build(
            registry,
            client,
            parser.confirm.policy(),
            unprivileged=parser.unprivileged,
            network=parser.network,
            create_limits=create_limits,
            sharing=sharing,
            uploading=uploading,
            code_mode=code_mode,
            code_mode_timeout=parser.code_mode_timeout,
            code_mode_turn_timeout=parser.code_mode_turn_timeout,
            code_mode_user_concurrency=parser.code_mode_user_concurrency,
            code_mode_max_calls=parser.code_mode_max_calls,
        ),
        storage,
        client,
        sharing,
    )


async def background(
    registry: Registry, storage: SqliteStorage, client: Docker, sharing: Sharing | None = None
):
    """Manage background tasks for the application lifetime.

    `sweeping` removes expired sessions and stale events. One file means
    workers on one machine, and a few of them deleting the same rows costs
    little.
    """
    # `run` gets the same object from the registry, so it can start a sweep.
    runs = registry.providers[Runs].value
    tasks = [
        asyncio.ensure_future(storage.sweeping()),
        asyncio.ensure_future(watch(registry, client, sharing.shares if sharing else None, runs)),
        asyncio.ensure_future(runs.following()),
    ]
    if sharing:
        await sharing.start()
        tasks.append(asyncio.ensure_future(sharing.shares.sweeping()))
    if Uploading in registry.providers:
        tasks.append(asyncio.ensure_future(registry.providers[Uploading].value.uploads.sweeping()))
    return tasks


def console_for(parser: Parser, registry: Registry) -> Console:
    """Build the web console for the MCP endpoint of this server."""
    return Console(
        parser.path,
        title="Docker",
        description=(
            "Inspect and control the Docker daemon this server is pointed "
            "at. Anything that removes, writes or creates asks first."
        ),
        # The console offers the `tools` option only when the server has Code Mode.
        code_mode=registry.code_mode is not None,
    )


async def serve(parser: Parser) -> None:
    registry, storage, client, sharing = assemble(parser)
    endpoint = Endpoint(
        registry,
        # A set, because the published Endpoint signature names `set[str]`.
        allowed_origins=set(parser.allowed_origin) or None,
        # Behind a reverse proxy, uncomment this and let the proxy check Origin.
        # trust_proxy_origin_validation=True,
    )
    app = endpoint.app(parser.path)
    if sharing:
        sharing.setup(app)
    uploading = registry.providers[Uploading].value if Uploading in registry.providers else None
    if uploading:
        uploading.setup(app)
    if parser.console:
        console_for(parser, registry).setup(app, parser.console)

    async def start(_: web.Application):
        tasks = await background(registry, storage, client, sharing)
        await announce_tools(registry)
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if sharing:
            await sharing.close()
        await client.close()
        await storage.close()

    app.cleanup_ctx.append(start)
    log.info("listening on http://%s:%s%s", parser.host, parser.port, parser.path)
    if parser.console:
        log.info("console on http://%s:%s%s", parser.host, parser.port, parser.console)
    await web._run_app(app, host=parser.host, port=parser.port, print=None)


async def stdio(parser: Parser) -> None:
    registry, storage, client, _ = assemble(parser)
    if registry.auth is not None:
        # One process, one caller, no HTTP request to carry a token.
        log.warning("the pre-shared key authenticates HTTP requests only; stdio ignores it")
    # `check_stdio_forms` accepted these values. An empty set selects the default.
    forms: dict[str, Any] = {
        "tools": frozenset(parser.stdio_tools) or None,
        "resources": frozenset(parser.stdio_resources) or None,
        "prompts": frozenset(parser.stdio_prompts) or None,
        "extensions": frozenset(parser.stdio_extensions) or None,
    }
    tasks = await background(registry, storage, client)
    try:
        await run_stdio(registry, mcp=parser.stdio_mcp, **forms)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close()
        await storage.close()


def main() -> None:
    parser = Parser(
        auto_env_var_prefix="DOCKER_TINY_MCP_",
        # A later file overrides an earlier one, and a missing file is skipped:
        # the machine's file, then this user's, then this directory's.
        config_files=["/etc/docker/mcp.ini", "~/.config/docker/mcp.ini", ".docker-tiny-mcp.ini"],
        config_argument="--config",
    )
    parser.parse_args()
    logging.basicConfig(level=parser.log_level.upper(), stream=None)
    asyncio.run(stdio(parser) if parser.stdio else serve(parser))


if __name__ == "__main__":
    main()
