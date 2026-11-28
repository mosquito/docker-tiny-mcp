"""Register Docker handlers, descriptions, and annotations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiodocker import Docker
from aiohttp_tiny_mcp import Hint, Icons, Registry

from . import prompts, resources, tools
from .consent import ASKS_IN_HANDLER, Confirmation, Policy
from .models import DEFAULT_CREATE_LIMITS, CreateLimits
from .resources import templates
from .tools.create import fixed_network_create, unprivileged_create
from .tools.prune import prune_fixed_network
from .tools.read import read, read_unprivileged

INSTRUCTIONS = (
    "Inspect and control Docker. Start with `containers` to find a target. "
    "Read `docker://containers/{name}` for details, and use `logs`, `stats` "
    "and `events` to investigate. Read `docker://info` to identify the daemon.\n\n"
    "Use `read` with a container name and an absolute path to read a complete file. "
    "You can also read it through `docker://containers/{name}/files{+path}`.\n\n"
    "To change something: `create` makes and starts a container, `start`, "
    "`stop` and `restart` do the obvious, `wait` holds until a container is "
    "running or healthy, `exec` runs a command inside one, and `write` puts a "
    "file into one. `prune`, `remove` and `remove_image` reclaim space.\n\n"
    "Use `create_volume` to make a named volume with a description. "
    "Check `volumes` for its description and the containers that mount it. "
    "Use `remove_volume` to delete one volume and its data.\n\n"
    "To save a prepared container as a `localhost/` image, write `/AGENTS.md` "
    "at its root, then use `stop`, then `commit`. Record its base image and what "
    "you installed, its purpose, and how to reproduce it. Include the working "
    "directory, commands, volume names and mount paths, and environment "
    "variable names. Keep secrets out of the file and the container. To use a "
    "saved image, find it in `images` and use `read` on `/AGENTS.md` in a container "
    "created from that image.\n\n"
    "The default policy skips confirmation for reads and read-only commands such as "
    "`ls` and `cat`. It asks before `remove`, `remove_image`, `remove_volume`, `prune`, "
    "overwriting an image with `commit`, or running a command that can change the container. "
    "A person who approves an action can save the approval."
)

READS = Hint.READ_ONLY | Hint.IDEMPOTENT

WATCHES = Hint.READ_ONLY


def build(
    registry: Registry,
    client: Docker,
    policy: Policy | None = None,
    *,
    unprivileged: bool = False,
    network: str | None = None,
    create_limits: CreateLimits = DEFAULT_CREATE_LIMITS,
) -> Registry:
    """Register handlers and provide the Docker client and deployment settings."""
    registry.instructions = INSTRUCTIONS
    registry.provide_instance(client)
    policy = policy or Policy()
    registry.provide_instance(policy)
    registry.provide_instance(create_limits)

    def register_tool(
        handler: Callable[..., Awaitable[Any]], *, name: str | None = None, **options: Any
    ) -> None:
        name = name or getattr(handler, "__name__", repr(handler))
        if name not in ASKS_IN_HANDLER:
            confirmation = policy.overrides.get(name, Confirmation.ALLOW)
            handler = confirmation.wrap(handler, name=name, title=f"Run {name}")
        registry.tool(handler, name=name, **options)

    if unprivileged:
        registry.instructions += (
            "\n\nUnprivileged mode: host mounts and privileged containers are forbidden. "
            "Use named local volumes for persistent data. The server selects the network."
        )
    if network:
        registry.instructions += (
            "\n\nThe network is fixed by the server; network management is disabled."
        )

    register_tool(tools.containers, annotations=READS, icons=[Icons.BOX])
    register_tool(tools.images, annotations=READS, icons=[Icons.LAYER_GROUP])
    if not network:
        register_tool(tools.networks, annotations=READS, icons=[Icons.NETWORK_WIRED])
    register_tool(tools.volumes, annotations=READS, icons=[Icons.HARD_DRIVE])
    register_tool(tools.logs, annotations=WATCHES, icons=[Icons.FILE_LINES])
    register_tool(tools.stats, annotations=WATCHES, icons=[Icons.CHART_LINE])
    register_tool(tools.events, annotations=WATCHES, icons=[Icons.CLOCK_ROTATE_LEFT])
    register_tool(tools.wait, annotations=WATCHES, icons=[Icons.HOURGLASS_HALF])
    register_tool(
        read_unprivileged if unprivileged else read,
        name="read",
        annotations=READS,
        icons=[Icons.FILE],
    )

    if unprivileged:
        register_tool(
            unprivileged_create(network),
            name="create",
            annotations=Hint.OPEN_WORLD,
            icons=[Icons.PLUS],
        )
        register_tool(
            tools.start_unprivileged, name="start", annotations=Hint.IDEMPOTENT, icons=[Icons.PLAY]
        )
        register_tool(tools.restart_unprivileged, name="restart", icons=[Icons.ARROWS_ROTATE])
        register_tool(
            tools.write_unprivileged, name="write", annotations=Hint.DESTRUCTIVE, icons=[Icons.PEN]
        )
        register_tool(
            tools.exec_unprivileged,
            name="exec",
            annotations=Hint.DESTRUCTIVE | Hint.OPEN_WORLD,
            icons=[Icons.TERMINAL],
        )
    else:
        if network:
            register_tool(
                fixed_network_create(network),
                name="create",
                annotations=Hint.OPEN_WORLD,
                icons=[Icons.PLUS],
            )
        else:
            register_tool(tools.create, annotations=Hint.OPEN_WORLD, icons=[Icons.PLUS])
        register_tool(tools.start, annotations=Hint.IDEMPOTENT, icons=[Icons.PLAY])
        register_tool(tools.restart, icons=[Icons.ARROWS_ROTATE])
        register_tool(tools.write, annotations=Hint.DESTRUCTIVE, icons=[Icons.PEN])
        register_tool(
            tools.exec, annotations=Hint.DESTRUCTIVE | Hint.OPEN_WORLD, icons=[Icons.TERMINAL]
        )

    register_tool(tools.stop, annotations=Hint.IDEMPOTENT, icons=[Icons.STOP])
    register_tool(tools.commit, annotations=Hint.DESTRUCTIVE, icons=[Icons.FLOPPY_DISK])
    register_tool(tools.create_volume, annotations=Hint.IDEMPOTENT, icons=[Icons.HARD_DRIVE])
    register_tool(tools.remove, annotations=Hint.DESTRUCTIVE, icons=[Icons.TRASH_CAN])
    register_tool(tools.remove_image, annotations=Hint.DESTRUCTIVE, icons=[Icons.TRASH_CAN])
    register_tool(tools.remove_volume, annotations=Hint.DESTRUCTIVE, icons=[Icons.TRASH_CAN])
    if network:
        register_tool(
            prune_fixed_network, name="prune", annotations=Hint.DESTRUCTIVE, icons=[Icons.BROOM]
        )
    else:
        register_tool(tools.prune, annotations=Hint.DESTRUCTIVE, icons=[Icons.BROOM])
    register_tool(tools.pull, streaming=True, annotations=Hint.OPEN_WORLD, icons=[Icons.DOWNLOAD])

    registry.resource(
        "docker://info", resources.info, mime_type="application/json", icons=[Icons.CIRCLE_INFO]
    )
    registry.resource(
        "docker://containers", resources.containers, mime_type="application/json", icons=[Icons.BOX]
    )
    registry.resource(
        "docker://containers/{name}",
        templates.container,
        name="container",
        mime_type="application/json",
        icons=[Icons.BOX],
        cache_ttl=5,
        cache_scope="private",
    )
    registry.resource(
        "docker://containers/{name}/logs",
        templates.logs,
        name="container-logs",
        icons=[Icons.FILE_LINES],
    )
    registry.resource(
        templates.FILE_URI,
        templates.file_unprivileged if unprivileged else templates.file,
        name="container-file",
        description=(
            "Read a complete file, including from a stopped container. "
            "Append the absolute path as it appears inside the container."
        ),
        icons=[Icons.FILE],
    )
    registry.resource(
        "docker://images", resources.images, mime_type="application/json", icons=[Icons.LAYER_GROUP]
    )

    registry.prompt(prompts.diagnose, title="Diagnose a container", icons=[Icons.MAGNIFYING_GLASS])
    registry.prompt(prompts.reclaim, title="Find space to reclaim", icons=[Icons.BROOM])

    registry.completions(prompts.complete)
    return registry


__all__ = ["INSTRUCTIONS", "build"]
