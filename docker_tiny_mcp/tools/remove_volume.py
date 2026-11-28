"""Remove one named Docker volume."""

from __future__ import annotations

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp.consent import Policy, confirm, refusal
from docker_tiny_mcp.errors import clear
from docker_tiny_mcp.models import VolumeRef


async def remove_volume(args: VolumeRef, client: Docker, ex: Exchange, policy: Policy) -> str:
    """Remove a named volume and its data. Docker refuses if any container uses it."""
    if not await confirm(
        ex, policy, "remove_volume", args.name, f"Remove volume {args.name} and all its data?"
    ):
        return f"not removed: {refusal(ex)}"
    async with clear("removing the volume", subject=args.name):
        volume = await client.volumes.get(args.name)
        await volume.delete()
    return f"removed {args.name}"
