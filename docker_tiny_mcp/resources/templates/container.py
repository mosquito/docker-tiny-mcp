"""`docker://containers/{name}` -- one container in full."""

from __future__ import annotations

from aiodocker import Docker

from docker_tiny_mcp import tools
from docker_tiny_mcp.models import ContainerDetail, ContainerName, ContainerRef


async def container(args: ContainerName, client: Docker) -> ContainerDetail:
    """One container in full."""
    return await tools.container(ContainerRef(container=args.name), client)
