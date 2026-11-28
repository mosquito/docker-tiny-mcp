"""HTTP and stdio entry points.

Settings precedence: the command line, the DOCKER_TINY_MCP_* environment, then
the config file.
"""

from __future__ import annotations

import asyncio
import logging
from importlib.metadata import version
from pathlib import Path
from typing import Literal

import argclass
from aiodocker import Docker
from aiohttp import web
from aiohttp_tiny_mcp import CacheHint, Endpoint, Icons, Registry, run_stdio
from aiohttp_tiny_mcp.auth import Authorization, Header, Query
from aiohttp_tiny_mcp.auth.jwt import HMACJWTVerifier
from aiohttp_tiny_mcp.console import Console
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore, SqliteStorage

from .consent import LEVELS, Policy
from .events import watch
from .models import DEFAULT_CREATE_LIMITS, CreateLimits
from .server import build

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


class Parser(argclass.Parser):
    """docker-tiny-mcp -- an MCP server for Docker."""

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
    stdio: bool = argclass.Argument(
        default=False,
        help="Talk over standard input and output instead of listening on a port.",
    )
    stdio_resources: Literal["native", "tool"] = argclass.Argument(
        default="native",
        choices=("native", "tool"),
        help="Select native resources or resource tools for stdio clients.",
    )
    stdio_prompts: Literal["native", "resource"] = argclass.Argument(
        default="native",
        choices=("native", "resource"),
        help="Add prompts to the resource catalogue for stdio clients.",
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
    confirm: str = argclass.Argument(
        default="destructive",
        choices=LEVELS,
        help=(
            "What to ask a person about. 'destructive' asks only before what "
            "cannot be undone; 'never' asks nothing, for a host that already "
            "asks its own permission; 'changes' asks before anything that "
            "changes anything."
        ),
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


def assemble(parser: Parser) -> tuple[Registry, SqliteStorage, Docker]:
    """Build the server from settings, independently of command-line parsing."""
    create_limits = CreateLimits(max_shm_size=parser.max_shm_size)
    storage = SqliteStorage(parser.state)
    client = Docker(url=parser.docker_url) if parser.docker_url else Docker()
    catalogue = CacheHint(cache_ttl=60, scope="private")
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
            Policy(parser.confirm),
            unprivileged=parser.unprivileged,
            network=parser.network,
            create_limits=create_limits,
        ),
        storage,
        client,
    )


async def background(registry: Registry, storage: SqliteStorage, client: Docker):
    """Manage background tasks for the application lifetime.

    `sweeping` removes expired sessions and stale events. One file means
    workers on one machine, and a few of them deleting the same rows costs
    little.
    """
    tasks = [
        asyncio.ensure_future(storage.sweeping()),
        asyncio.ensure_future(watch(registry, client)),
    ]
    return tasks


async def serve(parser: Parser) -> None:
    registry, storage, client = assemble(parser)
    endpoint = Endpoint(
        registry,
        # A set, because the published Endpoint signature names `set[str]`.
        allowed_origins=set(parser.allowed_origin) or None,
        # Behind a reverse proxy, uncomment this and let the proxy check Origin.
        # trust_proxy_origin_validation=True,
    )
    app = endpoint.app(parser.path)
    if parser.console:
        Console(
            parser.path,
            title="Docker",
            description=(
                "Inspect and control the Docker daemon this server is pointed "
                "at. Anything that removes, writes or creates asks first."
            ),
        ).setup(app, parser.console)

    async def start(_: web.Application):
        tasks = await background(registry, storage, client)
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close()
        await storage.close()

    app.cleanup_ctx.append(start)
    log.info("listening on http://%s:%s%s", parser.host, parser.port, parser.path)
    if parser.console:
        log.info("console on http://%s:%s%s", parser.host, parser.port, parser.console)
    await web._run_app(app, host=parser.host, port=parser.port, print=None)


async def stdio(parser: Parser) -> None:
    registry, storage, client = assemble(parser)
    if registry.auth is not None:
        # One process, one caller, no HTTP request to carry a token.
        log.warning("the pre-shared key authenticates HTTP requests only; stdio ignores it")
    tasks = await background(registry, storage, client)
    try:
        await run_stdio(registry, resources=parser.stdio_resources, prompts=parser.stdio_prompts)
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
