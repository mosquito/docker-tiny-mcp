"""Read a complete file as tool content."""

from __future__ import annotations

from aiodocker import Docker
from aiohttp_tiny_mcp import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
)

from docker_tiny_mcp.models import ContainerFile, ReadRequest
from docker_tiny_mcp.resources.templates.file import file, file_blob, file_unprivileged


def file_result(args: ContainerFile, content: str | bytes | BlobResourceContents) -> CallToolResult:
    if isinstance(content, str):
        return CallToolResult(content=[TextContent(text=content)])
    if isinstance(content, bytes):
        content = file_blob(args, content, "application/octet-stream")
    mime_type = content.mime_type
    if mime_type and mime_type.startswith("image/"):
        return CallToolResult(content=[ImageContent(data=content.blob, mime_type=mime_type)])
    return CallToolResult(content=[EmbeddedResource(resource=content)])


async def read(args: ReadRequest, client: Docker) -> CallToolResult:
    """Read a complete file from a running or stopped container. Returns text or binary data."""
    target = ContainerFile(name=args.container.lstrip("/"), path=args.path)
    return file_result(target, await file(target, client))


async def read_unprivileged(args: ReadRequest, client: Docker) -> CallToolResult:
    """Read a complete file from an isolated container. Returns text or binary data."""
    target = ContainerFile(name=args.container.lstrip("/"), path=args.path)
    return file_result(target, await file_unprivileged(target, client))
