"""Register Docker handlers, descriptions, and annotations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiodocker import Docker
from aiohttp_tiny_mcp import Hint, Icons, Registry
from aiohttp_tiny_mcp.extensions.skills import SKILLS_EXTENSION, Skills
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks

from . import prompts, resources, tools
from .consent import Policy
from .models import DEFAULT_CREATE_LIMITS, CreateLimits
from .resources import templates
from .runs import Runs
from .shares import Shares, Sharing
from .tools.create import fixed_network_create, unprivileged_create
from .tools.prune import prune_fixed_network
from .tools.pull import pull_task
from .tools.read import read, read_unprivileged
from .tools.run import fixed_network_run, run, unprivileged_run
from .uploads import Uploading

INSTRUCTIONS = (
    "Inspect and control Docker. For an existing container, use `containers` to find it. "
    "Read `docker://containers/{name}` for details, and use `logs`, `stats` "
    "and `events` to investigate. Read `docker://info` to identify the daemon.\n\n"
    "The tools that list containers, images, volumes, events or log lines return "
    "one page. `logs` and `events` start at the newest entry. If `nextCursor` is set, "
    "pass it as `cursor` with the same arguments to read the next page.\n\n"
    "Use `read` with a container name and an absolute path to read a complete file. "
    "You can also read it through `docker://containers/{name}/files{+path}`.\n\n"
    "To change something: `create` makes and starts a container, `start`, "
    "`stop` and `restart` do the obvious, `wait` holds until a container is "
    "running or healthy, `exec` runs a command inside one, and `write` puts a "
    "file into one. `prune`, `remove` and `remove_image` reclaim space.\n\n"
    "For a command that is longer than `exec` permits, use `run`. It starts a new "
    "container and returns a task. Read the exit code from the task and the output "
    "with `logs`. Cancel the task to stop the container. The container stays after "
    "the task, so use `remove` when you have what you need.\n\n"
    "Use `create_volume` to make a named volume with a description. "
    "Check `volumes` for its description and the containers that mount it. "
    "Use `remove_volume` to delete one volume and its data.\n\n"
    "To save a prepared container as a `localhost/` image, write `/AGENTS.md` "
    "at its root, then use `stop`, then `commit`. Record its base image and what "
    "you installed, its purpose, and how to reproduce it. Include the working "
    "directory, commands, volume names and mount paths, and environment "
    "variable names. Keep secrets out of the file and the container. To use a "
    "saved image, find it in `images` and use `read` on `/AGENTS.md` in a container "
    "created from that image. Use `tag` to give the image another localhost name. "
    "Use `untag` to remove one of its tags.\n\n"
    "The default policy skips confirmation for reads and read-only commands such as "
    "`ls` and `cat`. It asks before `remove`, `remove_image`, `remove_volume`, `prune`, "
    "`untag`, replacing an image tag, or running a command that can change the container."
)

SHARE_INSTRUCTIONS = (
    "\n\nTo give the user an artifact, write the file to a named volume and use `share` "
    "with the volume name and the path from the volume root. Give the user the "
    "returned link. The link needs no authentication, so share only what the user "
    "may show to others."
)

UPLOAD_INSTRUCTIONS = (
    "\n\nTo bring a file from your environment into a named volume, use `upload_start` "
    "with the volume name, the path from the volume root and the size. Send the "
    "bytes of the file in one POST request to the returned link. Use `upload_status` "
    "if the request gives no response."
)

CODE_MODE_INSTRUCTIONS = (
    "\n\nTo combine several calls or to return only part of a large result, use "
    "`code_mode` with a Python program. Read `code-mode://guide` first. A tool that "
    "asks for confirmation also asks inside a program; the program continues after "
    "the answer."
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
    sharing: Sharing | None = None,
    uploading: Uploading | None = None,
    code_mode: bool = False,
    code_mode_timeout: float = 300.0,
    code_mode_turn_timeout: float = 1.0,
    code_mode_user_concurrency: int = 16,
    code_mode_max_calls: int | None = None,
    runs: Runs | None = None,
) -> Registry:
    """Register handlers and provide the Docker client and deployment settings.

    Give `sharing` on the HTTP transport only. Without it there is no `share` tool.
    Give `uploading` on the HTTP transport only. Without it there are no upload tools.
    Set `code_mode` to add the `code_mode` tool. It needs Monty and Python 3.11.
    `code_mode_timeout` is the time in seconds that one program can run.
    `code_mode_turn_timeout` is the time in seconds that one program can compute
    between two calls. `code_mode_user_concurrency` is the number of programs of
    one user that run at the same time.
    `code_mode_max_calls` is the number of calls that one program can make.
    Without a value, the limit of aiohttp-tiny-mcp applies.
    Give `runs` to share the watcher of the `run` tasks with the caller.
    """
    registry.instructions = INSTRUCTIONS
    registry.provide_instance(client)
    policy = policy or Policy()
    registry.provide_instance(policy)
    registry.provide_instance(create_limits)
    registry.provide_instance(sharing.shares if sharing else Shares())
    if TASKS_EXTENSION not in registry.extensions:
        registry.extension(Tasks())
    registry.provide_instance(runs or Runs(registry, client))
    if SKILLS_EXTENSION not in registry.extensions:
        registry.extension(Skills.from_directory(Path(__file__).with_name("skills")))
        registry.instructions += (
            "\n\nFor sandbox work, read `skill://sandbox/SKILL.md`. "
            "For container diagnosis, read `skill://debug/SKILL.md`. "
            "To build or reuse a CLI for future tasks, read `skill://toolbox/SKILL.md`."
        )

    if unprivileged:
        registry.instructions += (
            "\n\nUnprivileged mode: host mounts and privileged containers are forbidden. "
            "Use named local volumes for persistent data. The server selects the network."
        )
    if network:
        registry.instructions += (
            "\n\nThe network is fixed by the server; network management is disabled."
        )

    registry.tool(
        policy.confirmation_for("containers").wrap(tools.containers),
        annotations=READS,
        icons=[Icons.BOX],
    )
    registry.tool(
        policy.confirmation_for("images").wrap(tools.images),
        annotations=READS,
        icons=[Icons.LAYER_GROUP],
    )
    if not network:
        registry.tool(
            policy.confirmation_for("networks").wrap(tools.networks),
            annotations=READS,
            icons=[Icons.NETWORK_WIRED],
        )
    registry.tool(
        policy.confirmation_for("volumes").wrap(tools.volumes),
        annotations=READS,
        icons=[Icons.HARD_DRIVE],
    )
    registry.tool(
        policy.confirmation_for("logs").wrap(tools.logs),
        annotations=WATCHES,
        icons=[Icons.FILE_LINES],
    )
    registry.tool(
        policy.confirmation_for("stats").wrap(tools.stats),
        annotations=WATCHES,
        icons=[Icons.CHART_LINE],
    )
    registry.tool(
        policy.confirmation_for("events").wrap(tools.events),
        annotations=WATCHES,
        icons=[Icons.CLOCK_ROTATE_LEFT],
    )
    registry.tool(
        policy.confirmation_for("wait").wrap(tools.wait),
        annotations=WATCHES,
        icons=[Icons.HOURGLASS_HALF],
    )
    registry.tool(
        policy.confirmation_for("read").wrap(read_unprivileged if unprivileged else read),
        name="read",
        annotations=READS,
        icons=[Icons.FILE],
    )

    if unprivileged:
        registry.tool(
            unprivileged_create(network),
            name="create",
            annotations=Hint.OPEN_WORLD,
            icons=[Icons.PLUS],
        )
        registry.tool(
            unprivileged_run(network),
            name="run",
            annotations=Hint.OPEN_WORLD,
            icons=[Icons.PAPER_PLANE],
        )
        registry.tool(
            policy.confirmation_for("start").wrap(tools.start_unprivileged),
            name="start",
            annotations=Hint.IDEMPOTENT,
            icons=[Icons.PLAY],
        )
        registry.tool(
            policy.confirmation_for("restart").wrap(tools.restart_unprivileged),
            name="restart",
            icons=[Icons.ARROWS_ROTATE],
        )
        registry.tool(
            tools.write_unprivileged, name="write", annotations=Hint.DESTRUCTIVE, icons=[Icons.PEN]
        )
        registry.tool(
            tools.exec_unprivileged,
            name="exec",
            annotations=Hint.DESTRUCTIVE | Hint.OPEN_WORLD,
            icons=[Icons.TERMINAL],
        )
    else:
        if network:
            registry.tool(
                fixed_network_create(network),
                name="create",
                annotations=Hint.OPEN_WORLD,
                icons=[Icons.PLUS],
            )
            registry.tool(
                fixed_network_run(network),
                name="run",
                annotations=Hint.OPEN_WORLD,
                icons=[Icons.PAPER_PLANE],
            )
        else:
            registry.tool(tools.create, annotations=Hint.OPEN_WORLD, icons=[Icons.PLUS])
            registry.tool(run, annotations=Hint.OPEN_WORLD, icons=[Icons.PAPER_PLANE])
        registry.tool(
            policy.confirmation_for("start").wrap(tools.start),
            annotations=Hint.IDEMPOTENT,
            icons=[Icons.PLAY],
        )
        registry.tool(
            policy.confirmation_for("restart").wrap(tools.restart), icons=[Icons.ARROWS_ROTATE]
        )
        registry.tool(tools.write, annotations=Hint.DESTRUCTIVE, icons=[Icons.PEN])
        registry.tool(
            tools.exec, annotations=Hint.DESTRUCTIVE | Hint.OPEN_WORLD, icons=[Icons.TERMINAL]
        )

    registry.tool(
        policy.confirmation_for("stop").wrap(tools.stop),
        annotations=Hint.IDEMPOTENT,
        icons=[Icons.STOP],
    )
    registry.tool(tools.commit, annotations=Hint.DESTRUCTIVE, icons=[Icons.FLOPPY_DISK])
    registry.tool(tools.tag, annotations=Hint.DESTRUCTIVE, icons=[Icons.LAYER_GROUP])
    registry.tool(tools.untag, annotations=Hint.DESTRUCTIVE, icons=[Icons.TRASH_CAN])
    registry.tool(tools.create_volume, annotations=Hint.IDEMPOTENT, icons=[Icons.HARD_DRIVE])
    registry.tool(tools.remove, annotations=Hint.DESTRUCTIVE, icons=[Icons.TRASH_CAN])
    registry.tool(tools.remove_image, annotations=Hint.DESTRUCTIVE, icons=[Icons.TRASH_CAN])
    registry.tool(tools.remove_volume, annotations=Hint.DESTRUCTIVE, icons=[Icons.TRASH_CAN])
    if network:
        registry.tool(
            prune_fixed_network, name="prune", annotations=Hint.DESTRUCTIVE, icons=[Icons.BROOM]
        )
    else:
        registry.tool(tools.prune, annotations=Hint.DESTRUCTIVE, icons=[Icons.BROOM])
    if sharing:
        registry.provide_instance(sharing)
        registry.instructions += SHARE_INSTRUCTIONS
        registry.tool(
            policy.confirmation_for("share").wrap(tools.share),
            annotations=Hint.OPEN_WORLD,
            icons=[Icons.FILE],
        )
    if uploading:
        registry.provide_instance(uploading)
        registry.instructions += UPLOAD_INSTRUCTIONS
        registry.tool(
            policy.confirmation_for("upload_start").wrap(tools.upload_start),
            annotations=Hint.DESTRUCTIVE | Hint.OPEN_WORLD,
            icons=[Icons.UPLOAD],
        )
        registry.tool(
            policy.confirmation_for("upload_status").wrap(tools.upload_status),
            annotations=Hint.READ_ONLY,
            icons=[Icons.FILE],
        )
    registry.tool(
        policy.confirmation_for("pull").wrap(pull_task),
        name="pull",
        annotations=Hint.OPEN_WORLD,
        icons=[Icons.DOWNLOAD],
    )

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
    if code_mode:
        # Monty has no Python 3.10 release. Import it only when the tool is on.
        from aiohttp_tiny_mcp.monty import CodeMode

        limits: dict[str, Any] = {
            "timeout": code_mode_timeout,
            "turn_timeout": code_mode_turn_timeout,
            "user_concurrency": code_mode_user_concurrency,
        }
        if code_mode_max_calls is not None:
            limits["max_calls"] = code_mode_max_calls
        registry.extension(CodeMode(**limits))
        registry.instructions += CODE_MODE_INSTRUCTIONS
    return registry


__all__ = ["INSTRUCTIONS", "build"]
