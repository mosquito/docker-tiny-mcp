"""Removing one image.

The daemon refuses where a container still holds it, which is the check worth
having; `force` overrides that and leaves the container unable to start again,
which is why the tool says so rather than offering it quietly.
"""

from __future__ import annotations

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp import daemon
from docker_tiny_mcp.consent import Policy, refusal
from docker_tiny_mcp.errors import clear
from docker_tiny_mcp.events import publish
from docker_tiny_mcp.models import ImageRef


async def remove_image(args: ImageRef, client: Docker, ex: Exchange, policy: Policy) -> str:
    """Remove an image, reclaiming its space. Asks before it does.

    Check `images` first: an image another container holds is refused unless
    `force` is set, and forcing it leaves that container unable to start
    again.
    """
    if reason := await refusal(
        ex,
        policy,
        "remove_image",
        f"Remove image {args.image}? This cannot be undone.",
    ):
        return f"not removed: {reason}"
    async with (
        daemon.image_tag(client, ex.registry.session_store, args.image),
        clear("removing the image", subject=args.image),
    ):
        removed = await client.images.delete(args.image, force=args.force)
    await publish(ex.registry, "docker://images")
    return f"removed {args.image} ({len(removed)} layers untagged or deleted)"
