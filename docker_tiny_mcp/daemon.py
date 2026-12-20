"""Shared Docker lookups over an application-owned aiodocker client."""

from __future__ import annotations

from asyncio import CancelledError, TimeoutError
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from time import monotonic
from typing import Any

from aiodocker import Docker
from aiodocker.containers import DockerContainer
from aiodocker.exceptions import DockerError
from aiohttp_tiny_mcp.storage.sessions import SessionStore

from docker_tiny_mcp.errors import Conflict, NotFound, Unreachable, clear
from docker_tiny_mcp.models import short

# shortcut: Reservations expire after one hour. Renew them for longer operations.
RESERVATION_TTL_SECONDS = 3600


def name_of(raw: Any) -> str:
    names = raw.get("Names") or []
    if names:
        return str(names[0]).lstrip("/")
    return short(str(raw.get("Id", "")))


def when(value: Any) -> str | None:
    """Normalize ISO timestamps and epoch seconds to ISO-8601."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    text = str(value or "")
    if not text or text.startswith("0001-01-01"):
        return None
    return text


async def containers(client: Docker, *, all: bool = False) -> list[dict[str, Any]]:
    """Extract list response dictionaries from aiodocker container objects."""
    async with clear("listing containers"):
        found = await client.containers.list(all=all)
    return [dict(item._container) for item in found]


async def find(client: Docker, reference: str) -> DockerContainer:
    """Resolve container names or id prefixes, with partial-name fallback. Reject ambiguous
    matches.
    """
    try:
        return await client.containers.get(reference)
    except DockerError:
        pass
    wanted = reference.lstrip("/").lower()
    matches = []
    for raw in await containers(client, all=True):
        identity = str(raw.get("Id", "")).lower()
        names = [str(name).lstrip("/").lower() for name in raw.get("Names") or []]
        if identity.startswith(wanted) or any(wanted in name for name in names):
            matches.append(raw)
    if not matches:
        raise NotFound(f"no container matches {reference!r}")
    if len(matches) > 1:
        named = ", ".join(name_of(raw) for raw in matches[:5])
        raise NotFound(f"{reference!r} matches several containers: {named}")
    return client.containers.container(str(matches[0]["Id"]))


async def state_of(container: DockerContainer) -> dict[str, Any]:
    async with clear("reading the container"):
        raw = await container.show()
    return dict(raw.get("State") or {})


async def images(client: Docker) -> list[dict[str, Any]]:
    async with clear("listing images"):
        return [dict(item) for item in await client.images.list()]


@asynccontextmanager
async def reserve(store: SessionStore, kind: str, name: str) -> AsyncGenerator[None, None]:
    """Exclude concurrent writes across workers that share a session store."""
    # A line break keeps this key out of MCP session headers.
    key = f"docker-tiny-mcp\n{kind}:{name}"
    expires = monotonic() + RESERVATION_TTL_SECONDS
    if not await store.create(key, {}, ttl_seconds=RESERVATION_TTL_SECONDS):
        raise Conflict(f"another operation is in progress for {kind} {name}")
    release = True
    try:
        yield
    except (CancelledError, TimeoutError, Unreachable):
        # Keep the reservation if the daemon can still finish the operation.
        release = False
        raise
    finally:
        if release and monotonic() < expires:
            await store.delete(key)


@asynccontextmanager
async def image_tag(
    client: Docker, store: SessionStore, name: str
) -> AsyncGenerator[dict[str, Any] | None, None]:
    """Reserve the tag and the image that can lose that tag."""
    async with reserve(store, "image tag", name), clear("checking the image tag", subject=name):
        try:
            image = await client.images.inspect(name)
        except DockerError as error:
            if error.status != 404:
                raise
            image = None
        if image is None:
            yield None
            return
        async with reserve(store, "image", image["Id"]):
            yield await client.images.inspect(name)
