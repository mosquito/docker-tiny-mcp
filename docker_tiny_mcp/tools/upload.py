"""Receive one file for a named volume through an HTTP link."""

from __future__ import annotations

from aiohttp import web
from aiohttp_tiny_mcp import Exchange

from docker_tiny_mcp import daemon
from docker_tiny_mcp.errors import Conflict, NotFound
from docker_tiny_mcp.models import UploadRef, UploadRequest, UploadStarted, UploadStatus
from docker_tiny_mcp.uploads import Uploading, target


async def upload_start(args: UploadRequest, ex: Exchange, uploading: Uploading) -> UploadStarted:
    """Prepare the upload of one file into a named volume. Returns a short HTTP link.

    Use this to bring a file from your environment into a volume without
    passing its content through tool arguments. Send the bytes of the file as
    the body of one POST request to the link, from the environment that has
    the file. A successful response means that the file is in the volume.

    The file replaces a file that is at the path. The link needs no
    authentication and accepts one request. If the request fails or you get
    no response, read the result with `upload_status`, then start again.
    """
    request = ex.request
    if not isinstance(request, web.Request):
        raise Conflict("upload_start needs the HTTP transport")
    if args.size_bytes > uploading.max_bytes:
        raise Conflict(
            f"the file has {args.size_bytes} bytes; this server accepts {uploading.max_bytes}"
        )
    path = target(args.path)
    await uploading.check_volume(args.volume)
    made = await uploading.uploads.add(
        args.volume, path, args.size_bytes, args.sha256.lower() if args.sha256 else None
    )
    url = uploading.link(request, made)
    return UploadStarted(
        upload_id=made.upload_id,
        url=url,
        hint=f"curl --fail --data-binary @FILE -H 'Content-Type: application/octet-stream' '{url}'",
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Length": str(made.size_bytes),
        },
        expires_at=str(daemon.when(made.url_expires_at)),
    )


async def upload_status(args: UploadRef, uploading: Uploading) -> UploadStatus:
    """Read the state of an upload that `upload_start` prepared.

    Use this after a request that failed or gave no response. The server keeps
    the result for one hour after the link stops working.
    """
    found = await uploading.uploads.get(args.upload_id)
    if found is None:
        raise NotFound(f"upload {args.upload_id} was not found")
    return UploadStatus(**found.report())
