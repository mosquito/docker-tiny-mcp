"""`docker://images` -- every image held locally."""

from __future__ import annotations

from aiodocker import Docker

from docker_tiny_mcp.models import Images, Nothing
from docker_tiny_mcp.tools.images import matching, newest_first


async def images(args: Nothing, client: Docker) -> Images:
    """Every image held locally."""
    listed = [image for _, image in sorted(await matching(client), key=newest_first)]
    return Images(
        images=listed,
        total=len(listed),
        reclaimable_mb=round(sum(item.size_mb for item in listed if not item.used_by), 1),
    )
