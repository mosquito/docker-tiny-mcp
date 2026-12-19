"""Share one file of a named volume with the user."""

from __future__ import annotations

import mimetypes

from aiohttp import web
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp import daemon
from docker_tiny_mcp.errors import Conflict
from docker_tiny_mcp.models import Shared, ShareRequest
from docker_tiny_mcp.shares import Sharing


async def share(args: ShareRequest, ex: Exchange, sharing: Sharing) -> Shared:
    """Share a file from a named volume with the user. Returns a short HTTP link.

    Use this to give the user an artifact that you made: a report, an image,
    an archive or a web page. Write the file to a volume, then give the user
    the link. A browser shows the file with the given content type.

    The link needs no authentication: anyone who has it can read the file
    until the link expires. Share only what the user may show to others. The
    link gives the current content of the file, and it stops when the volume
    is removed.
    """
    request = ex.request
    if not isinstance(request, web.Request):
        raise Conflict("share needs the HTTP transport")
    size = await sharing.reader.size(args.volume, args.path)
    mime_type = args.mime_type or mimetypes.guess_type(args.path)[0] or "application/octet-stream"
    made = await sharing.shares.add(args.volume, args.path, mime_type, args.ttl_seconds)
    return Shared(
        url=sharing.link(request, made),
        volume=args.volume,
        path=args.path,
        mime_type=mime_type,
        size_bytes=size,
        expires=str(daemon.when(made.expires_at)),
    )
