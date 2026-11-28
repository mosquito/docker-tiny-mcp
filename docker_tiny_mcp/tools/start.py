"""Starting a container, and reporting what became of it.

Docker answers before the process inside is up, so the state is read a moment
later. A container that starts and dies at once is reported as dead, with its
exit code, instead of being reported as started.
"""

from __future__ import annotations

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp import daemon
from docker_tiny_mcp.events import publish
from docker_tiny_mcp.models import ContainerRef, Done
from docker_tiny_mcp.safety import checked_container

from .results import outcome, settled


async def start(args: ContainerRef, client: Docker, ex: Exchange) -> Done:
    """Start a stopped container. Starting a running one changes nothing.

    Reports the state a moment later, so a container that starts and dies at
    once is reported as dead rather than as started.
    """
    found = await daemon.find(client, args.container)
    async with daemon.reserve(ex.registry.session_store, "container", found.id):
        await found.start()
    await publish(ex.registry, "docker://containers")
    return outcome(args.container, "start", await settled(found), "running")


async def start_unprivileged(args: ContainerRef, client: Docker, ex: Exchange) -> Done:
    """Start a container after checking that it has no host access."""
    identity = await checked_container(client, args.container)
    return await start(args.model_copy(update={"container": identity}), client, ex)
