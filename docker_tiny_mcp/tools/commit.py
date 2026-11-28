"""Store a stopped container as a local image."""

from __future__ import annotations

from typing import Any

from aiodocker import Docker
from aiodocker.containers import DockerContainer
from aiodocker.exceptions import DockerError
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp import daemon
from docker_tiny_mcp.consent import Policy, confirm, refusal
from docker_tiny_mcp.errors import Conflict, clear
from docker_tiny_mcp.events import publish
from docker_tiny_mcp.models import CommitRequest, Committed


async def stopped_config(container: DockerContainer, name: str) -> dict[str, Any]:
    async with clear("checking the container", subject=name):
        raw = await container.show()
    state = raw.get("State") or {}
    if (
        state.get("Status") not in ("created", "exited")
        or state.get("Running")
        or state.get("Paused")
    ):
        raise Conflict(f"container {name} must be stopped. Run stop before commit.")
    return dict(raw.get("Config") or {})


async def commit(args: CommitRequest, client: Docker, ex: Exchange, policy: Policy) -> Committed:
    """Save a stopped container as a `localhost/` image with a description.

    Write `/AGENTS.md` in the container and stop it before committing. The image
    keeps the container's environment values and files, including any credentials.
    Mounted volume data is excluded. An existing tag requires `overwrite=true`.
    """
    image = f"localhost/{args.image}"
    repository, tag = image.rsplit(":", 1)
    found = await daemon.find(client, args.container)
    action = "overwrite_image" if args.overwrite else "commit"
    prompt = f"Save {args.container} as {image}? The image can contain secrets."
    if args.overwrite:
        prompt += " This can replace the existing tag."

    store = ex.registry.session_store
    async with (
        daemon.reserve(store, "image tag", image),
        daemon.reserve(store, "container", found.id),
    ):
        config = await stopped_config(found, args.container)
        if policy.asks(action):
            if not await confirm(ex, policy, action, image, prompt):
                raise Conflict(f"image not committed: {refusal(ex)}")
            config = await stopped_config(found, args.container)

        if not args.overwrite:
            async with clear("checking the image tag", subject=image):
                try:
                    await client.images.inspect(image)
                except DockerError as error:
                    if error.status != 404:
                        raise
                else:
                    raise Conflict(
                        f"image {image} already exists. Set overwrite=true to replace it."
                    )
        async with clear("committing the container", subject=args.container):
            config["Labels"] = {**(config.get("Labels") or {}), "description": args.description}
            result = await found.commit(repository=repository, tag=tag, config=config, pause=False)

    await publish(ex.registry, "docker://images")
    return Committed(
        id=result["Id"], image=image, note="Mounted volume data is excluded from the image."
    )
