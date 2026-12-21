"""A plain-text log attachment, limited to the last 200 lines."""

from __future__ import annotations

from aiodocker import Docker

from docker_tiny_mcp import tools
from docker_tiny_mcp.models import ContainerName, LogRequest


async def logs(args: ContainerName, client: Docker) -> str:
    """The last two hundred lines one container wrote."""
    newest = await tools.logs(LogRequest(container=args.name, lines=200), client)
    return "\n".join(reversed(newest.items))
