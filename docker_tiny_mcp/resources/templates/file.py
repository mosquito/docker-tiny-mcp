"""Read a file from a container through Docker's archive endpoint."""

from __future__ import annotations

from base64 import b64encode
from urllib.parse import quote

from aiodocker import Docker
from aiodocker.containers import DockerContainer
from aiohttp_tiny_mcp import BlobResourceContents

from docker_tiny_mcp import daemon
from docker_tiny_mcp.errors import Conflict, clear
from docker_tiny_mcp.models import ContainerFile
from docker_tiny_mcp.safety import checked_container

FILE_URI = "docker://containers/{name}/files{+path}"

FILE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF-", "application/pdf"),
    (b"PK\x03\x04", "application/zip"),
    (b"PK\x05\x06", "application/zip"),
    (b"\x1f\x8b", "application/gzip"),
)


def file_blob(args: ContainerFile, content: bytes, mime_type: str) -> BlobResourceContents:
    return BlobResourceContents(
        uri=f"docker://containers/{args.name}/files{quote(args.path)}",
        blob=b64encode(content).decode("ascii"),
        mime_type=mime_type,
    )


async def file_contents(
    args: ContainerFile, container: DockerContainer
) -> str | bytes | BlobResourceContents:
    path = args.path
    if not path.startswith("/") or "\0" in path:
        raise Conflict("Use an absolute file path inside the container.")

    async with clear("reading the file", subject=path):
        archive = await container.get_archive(path)
    with archive:
        members = archive.getmembers()
        if len(members) != 1 or not members[0].isfile():
            raise Conflict(f"{path} is a directory. Name a file inside it.")
        handle = archive.extractfile(members[0])
        assert handle is not None
        with handle:
            content = handle.read()

    mime_type = next((mime for prefix, mime in FILE_SIGNATURES if content.startswith(prefix)), None)
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        mime_type = "image/webp"
    if mime_type is not None:
        return file_blob(args, content, mime_type)
    if b"\0" not in content:
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return content


async def file(args: ContainerFile, client: Docker) -> str | bytes | BlobResourceContents:
    """Read a file by container name or ID."""
    found = await daemon.find(client, args.name)
    return await file_contents(args, found)


async def file_unprivileged(
    args: ContainerFile, client: Docker
) -> str | bytes | BlobResourceContents:
    """Read a file after checking container isolation."""
    identity = await checked_container(client, args.name)
    return await file_contents(args, client.containers.container(identity))
