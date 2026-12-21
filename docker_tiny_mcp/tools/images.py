"""Images, and the only question worth asking about one on a full disk.

`used_by` is that question. It is filled from the containers, not from the
image, because the daemon does not say it: an image reports its size and its
age and leaves the caller to work out whether removing it breaks anything.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any

from aiodocker import Docker
from aiohttp_tiny_mcp import Page

from docker_tiny_mcp import daemon, paging
from docker_tiny_mcp.models import Image, ImageFilter, short


def holders(containers: Sequence[dict[str, Any]]) -> dict[str, list[str]]:
    """Which containers hold which image, by every name the image goes under.

    A container names its image as a tag, and the daemon also reports the
    digest it resolved to. Both are keys here, because a list of images is
    matched against whichever one it happens to carry.
    """
    found: dict[str, list[str]] = {}
    for raw in containers:
        name = daemon.name_of(raw)
        for key in (str(raw.get("Image", "")), str(raw.get("ImageID", ""))):
            if key:
                found.setdefault(key, []).append(name)
    return found


def image_of(raw: dict[str, Any], users: Mapping[str, list[str]] | None = None) -> Image:
    """One image, and what still holds it.

    `used_by` is the answer to the only question worth asking about an image
    on a full disk. It is empty exactly where the image can be removed.
    """
    identity = str(raw.get("Id", ""))
    tags = [tag for tag in raw.get("RepoTags") or [] if tag != "<none>:<none>"]
    holders = users or {}
    return Image(
        id=short(identity.removeprefix("sha256:")),
        tags=tags,
        size_mb=round(float(raw.get("Size", 0) or 0) / 1_000_000, 1),
        created=daemon.when(raw.get("Created")) or "",
        description=str((raw.get("Labels") or {}).get("description") or ""),
        used_by=sorted({name for key in [identity, *tags] for name in holders.get(key, [])}),
    )


def newest_first(row: tuple[dict[str, Any], Image]) -> list[Any]:
    """Order images by build time, newest first. The id makes the key unique."""
    raw = row[0]
    return [-int(raw.get("Created") or 0), str(raw.get("Id", ""))]


async def matching(
    client: Docker, *, reference: str | None = None, unused: bool = False
) -> list[tuple[dict[str, Any], Image]]:
    """Read the images that a filter selects. Each row has the daemon data and the image."""
    found = await daemon.images(client)
    users = holders(await daemon.containers(client, all=True))
    listed = [(raw, image_of(raw, users)) for raw in found]
    if reference:
        pattern = reference.lower()
        if "*" not in pattern:
            pattern = f"*{pattern}*"
        listed = [
            row for row in listed if any(fnmatchcase(tag.lower(), pattern) for tag in row[1].tags)
        ]
    if unused:
        listed = [row for row in listed if not row[1].used_by]
    return listed


async def images(args: ImageFilter, client: Docker) -> Page[Image]:
    """List local images, newest first, with their sizes, descriptions and users.

    `used_by` is empty exactly where an image can be removed, so ask with
    `unused` when looking for space. Check here before pulling, too.
    """
    found = await matching(client, reference=args.reference, unused=args.unused)
    rows, token = paging.after(found, newest_first, args.cursor, args.limit)
    return Page(items=[image for _, image in rows], next_cursor=token)
