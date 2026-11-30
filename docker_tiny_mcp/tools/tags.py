"""Manage tags for images in the localhost repository."""

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp import daemon
from docker_tiny_mcp.consent import Policy, refusal
from docker_tiny_mcp.errors import Conflict, NotFound, clear
from docker_tiny_mcp.events import publish
from docker_tiny_mcp.models import TagRequest, UntagRequest


async def tag(args: TagRequest, client: Docker, ex: Exchange, policy: Policy) -> str:
    """Give an existing localhost image another tag. Both tags refer to the same image ID."""
    source = f"localhost/{args.image}"
    target = f"localhost/{args.target}"
    action = "overwrite_tag" if args.overwrite else "tag"
    question = f"Set {target} to {source}?"
    if args.overwrite:
        question += " This can replace the current tag."
    if reason := await refusal(ex, policy, action, question):
        raise Conflict(f"tag not set: {reason}")
    async with daemon.image_tag(client, ex.registry.session_store, target) as previous:
        async with clear("reading the image", subject=source):
            image = await client.images.inspect(source)
        if previous and previous["Id"] == image["Id"]:
            return target
        if previous and not args.overwrite:
            raise Conflict(f"{target} exists. Set overwrite=true to replace it.")
        repository, label = target.rsplit(":", 1)
        async with clear("setting the tag", subject=target):
            await client.images.tag(image["Id"], repository, tag=label)
    await publish(ex.registry, "docker://images")
    return target


async def untag(args: UntagRequest, client: Docker, ex: Exchange, policy: Policy) -> str:
    """Remove one localhost tag. Keep at least one tag on the image so that it remains available."""
    name = f"localhost/{args.image}"
    if reason := await refusal(ex, policy, "untag", f"Remove tag {name}?"):
        raise Conflict(f"tag not removed: {reason}")
    async with daemon.image_tag(client, ex.registry.session_store, name) as image:
        if image is None:
            raise NotFound(f"{name} was not found")
        if not any(t != name and t != "<none>:<none>" for t in image.get("RepoTags") or []):
            raise Conflict(f"{name} is the last tag. Use remove_image to delete the image.")
        async with clear("removing the tag", subject=name):
            await client.images.delete(name, noprune=True)
    await publish(ex.registry, "docker://images")
    return f"removed tag {name}"
