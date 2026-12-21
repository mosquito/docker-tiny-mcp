"""Where every other tool starts, so the row is short on purpose.

Name, image, state and ports answer "which one", which is all this is for.
Everything else is one more call away, and putting it here would make the
common case pay for the rare one.
"""

from __future__ import annotations

from typing import Any

from aiodocker import Docker
from aiohttp_tiny_mcp import Page

from docker_tiny_mcp import daemon, paging
from docker_tiny_mcp.models import Container, ContainerFilter, port_list, short


def summary(raw: dict[str, Any]) -> Container:
    return Container(
        id=short(str(raw.get("Id", ""))),
        name=daemon.name_of(raw),
        image=str(raw.get("Image", "")),
        state=str(raw.get("State", "unknown")),
        status=str(raw.get("Status", "")),
        ports=port_list(raw.get("Ports")),
    )


def newest_first(raw: dict[str, Any]) -> list[Any]:
    """Order containers as the daemon lists them. The id makes the key unique."""
    return [-int(raw.get("Created") or 0), str(raw.get("Id", ""))]


async def matching(client: Docker, *, all: bool, name: str | None = None) -> list[dict[str, Any]]:
    """Read the containers that a filter selects, as the daemon reports them."""
    found = await daemon.containers(client, all=all)
    if not name:
        return found
    wanted = name.lower()
    return [
        raw for raw in found if any(wanted in str(held).lower() for held in raw.get("Names") or [])
    ]


async def containers(args: ContainerFilter, client: Docker) -> Page[Container]:
    """List containers, newest first. Use this first to find what to act on.

    Reports name, image, state and published ports. Running only unless `all`
    is true. Read `docker://containers/{name}` for details about one container.
    """
    found = await matching(client, all=args.all, name=args.name)
    rows, token = paging.after(found, newest_first, args.cursor, args.limit)
    return Page(items=[summary(raw) for raw in rows], next_cursor=token)
