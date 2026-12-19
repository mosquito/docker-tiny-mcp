"""Remove one named Docker volume."""

from __future__ import annotations

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp.consent import Policy, refusal
from docker_tiny_mcp.errors import clear
from docker_tiny_mcp.models import VolumeRef
from docker_tiny_mcp.shares import Shares


async def remove_volume(
    args: VolumeRef, client: Docker, ex: Exchange, policy: Policy, shares: Shares
) -> str:
    """Remove a named volume, its data and its share links.

    Docker refuses if any container uses it.
    """
    if reason := await refusal(
        ex, policy, "remove_volume", f"Remove volume {args.name} and all its data?"
    ):
        return f"not removed: {reason}"
    async with clear("removing the volume", subject=args.name):
        volume = await client.volumes.get(args.name)
        await volume.delete()
    await shares.forget_volumes([args.name])
    return f"removed {args.name}"
