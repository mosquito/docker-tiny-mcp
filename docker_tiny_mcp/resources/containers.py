"""All containers as context, including stopped containers."""

from __future__ import annotations

from aiodocker import Docker

from docker_tiny_mcp.models import Containers, Nothing
from docker_tiny_mcp.tools.containers import matching, newest_first, summary

MOST = 500


async def containers(args: Nothing, client: Docker) -> Containers:
    """Every container, running or not."""
    found = sorted(await matching(client, all=True), key=newest_first)
    shown = [summary(raw) for raw in found[:MOST]]
    return Containers(containers=shown, shown=len(shown), total=len(found))
