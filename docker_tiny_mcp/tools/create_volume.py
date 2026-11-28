"""Create a local named volume with a description."""

from __future__ import annotations

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp.consent import Policy, confirm, refusal
from docker_tiny_mcp.errors import Conflict, clear
from docker_tiny_mcp.models import CreatedVolume, CreateVolumeRequest


async def create_volume(
    args: CreateVolumeRequest, client: Docker, ex: Exchange, policy: Policy
) -> CreatedVolume:
    """Create a named volume with a description that appears in `volumes`.

    The volume uses the local driver without mount options. A volume with
    the same name can be reused if its description and settings match.
    """
    if not await confirm(ex, policy, "create_volume", args.name, f"Create volume {args.name}?"):
        raise Conflict(f"volume not created: {refusal(ex)}")

    labels = {"description": args.description}
    async with clear("creating the volume", subject=args.name):
        volume = await client.volumes.create(
            {"Name": args.name, "Driver": "local", "Labels": labels}
        )
        found = await volume.show()
    if found.get("Driver") != "local" or found.get("Options"):
        raise Conflict(f"volume {args.name} exists with a different driver or mount options")
    if (found.get("Labels") or {}).get("description") != args.description:
        raise Conflict(f"volume {args.name} exists with a different description")
    return CreatedVolume(name=args.name, description=args.description)
