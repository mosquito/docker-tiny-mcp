"""Download an image and report progress."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from typing import Any, cast

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange, Registry, TaskHandle

from docker_tiny_mcp.errors import Conflict, clear
from docker_tiny_mcp.events import publish
from docker_tiny_mcp.models import PullRequest


async def download_image(
    image: str,
    client: Docker,
    registry: Registry,
    report: Callable[[int, int, str], Awaitable[None]],
) -> str:
    layers: dict[str, str] = {}
    stream = cast("AsyncGenerator[dict[str, Any], None]", client.images.pull(image, stream=True))
    async with clear("pulling the image", subject=image), aclosing(stream):
        async for line in stream:
            layer = str(line.get("id", ""))
            status = str(line.get("status", ""))
            if layer:
                layers[layer] = status
            done = sum(1 for value in layers.values() if "complete" in value.lower())
            await report(done, max(len(layers), 1), status or "working")
            if "error" in line:
                raise Conflict(str(line["error"]))
    await publish(registry, "docker://images")
    return f"pulled {image} ({len(layers)} layers)"


async def pull(args: PullRequest, client: Docker, ex: Exchange) -> str:
    """Download an image before the current operation continues."""
    await ex.log("info", f"pulling {args.image}", logger="pull")

    async def report(done: int, total: int, status: str) -> None:
        await ex.progress(done, total, message=status)

    result = await download_image(args.image, client, ex.registry, report)
    await ex.log("info", f"pulled {args.image}", logger="pull")
    return result


async def pull_task(args: PullRequest, client: Docker, ex: Exchange) -> TaskHandle[str]:
    """Start an image download. Use the task ID to check progress and get the result."""
    task = await ex.create_task_handle()
    registry = ex.registry
    previous = None

    async def report(done: int, total: int, _: str) -> None:
        nonlocal previous
        progress = (done, total)
        if progress != previous:
            await registry.tasks.set_status(
                task.task_id, f"Downloaded {done} of {total} known layers."
            )
            previous = progress

    registry.tasks.launch(task.task_id, download_image(args.image, client, registry, report))
    return task
