"""Receive files for named volumes through short HTTP links.

`upload_start` records the volume, the path, the size and the digest, and
gives a link. The client sends the bytes of the file in one POST request to
the link. The server keeps the bytes in a temporary file, checks them, and
then writes the file into the volume through a container that mounts it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import posixpath
import tarfile
import tempfile
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import IO, Any
from uuid import uuid4

from aiodocker import Docker
from aiodocker.exceptions import DockerError
from aiohttp import web
from aiohttp_tiny_mcp.storage.sqlite import NOW, SqliteStorage

from .errors import Conflict, NotFound, Trouble, clear
from .shares import origin

log = logging.getLogger(__name__)


def target(path: str) -> str:
    """Give the path of a file from the root of the volume, without `.` and `..` parts."""
    relative = posixpath.normpath("/" + path.lstrip("/"))
    if relative == "/" or path.endswith("/"):
        raise Conflict("Name a file inside the volume.")
    return relative.lstrip("/")


@dataclass(frozen=True)
class Upload:
    upload_id: str
    token: str
    volume: str
    path: str
    size_bytes: int
    #: The digest that the caller expects, or None.
    expected: str | None
    state: str
    error: str | None
    #: The digest of the received bytes. Only a ready upload has it.
    digest: str | None
    url_expires_at: int
    expires_at: int

    @property
    def shown_state(self) -> str:
        """Give the state for a caller. A link that nobody used in time is expired."""
        if self.state == Uploads.PENDING and self.url_expires_at <= time.time():
            return Uploads.EXPIRED
        return self.state

    def report(self) -> dict[str, Any]:
        """Give the fields that the POST response and `upload_status` share."""
        return {
            "upload_id": self.upload_id,
            "state": self.shown_state,
            "volume": self.volume,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "sha256": self.digest or self.expected,
            "error": self.error,
        }


class Uploads:
    """Upload records in the state database. Without a database, no upload exists."""

    #: Seconds that a link accepts its request.
    URL_TTL = 15 * 60
    #: Seconds that a record stays after its link stops.
    STATUS_TTL = 60 * 60

    PENDING = "pending"
    RECEIVING = "receiving"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"

    COLUMNS = (
        "upload_id, token, volume, path, size_bytes, expected, state, error, digest, "
        "url_expires_at, expires_at"
    )
    SCHEMA = (
        """
        CREATE TABLE IF NOT EXISTS docker_uploads (
            upload_id      TEXT PRIMARY KEY,
            token          TEXT NOT NULL UNIQUE,
            volume         TEXT NOT NULL,
            path           TEXT NOT NULL,
            size_bytes     INTEGER NOT NULL,
            expected       TEXT,
            state          TEXT NOT NULL,
            error          TEXT,
            digest         TEXT,
            url_expires_at INTEGER NOT NULL,
            expires_at     INTEGER NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS docker_uploads_expiry ON docker_uploads (expires_at)",
    )

    def __init__(self, storage: SqliteStorage | None = None) -> None:
        self.storage = storage
        self.ready = False

    async def prepared(self) -> SqliteStorage:
        if self.storage is None:
            raise Conflict("this server does not accept uploads")
        if not self.ready:
            for statement in self.SCHEMA:
                async with self.storage.execute(statement):
                    pass
            self.ready = True
        return self.storage

    async def add(self, volume: str, path: str, size_bytes: int, expected: str | None) -> Upload:
        storage = await self.prepared()
        now = int(time.time())
        made = Upload(
            upload_id=str(uuid4()),
            # The token is the only credential of the link: 122 random bits.
            token=str(uuid4()),
            volume=volume,
            path=path,
            size_bytes=size_bytes,
            expected=expected,
            state=self.PENDING,
            error=None,
            digest=None,
            url_expires_at=now + self.URL_TTL,
            expires_at=now + self.URL_TTL + self.STATUS_TTL,
        )
        async with storage.execute(
            f"INSERT INTO docker_uploads ({self.COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                made.upload_id,
                made.token,
                made.volume,
                made.path,
                made.size_bytes,
                made.expected,
                made.state,
                made.error,
                made.digest,
                made.url_expires_at,
                made.expires_at,
            ),
        ):
            pass
        return made

    async def find(self, column: str, value: str) -> Upload | None:
        storage = await self.prepared()
        async with storage.execute(
            f"SELECT {self.COLUMNS} FROM docker_uploads WHERE {column} = ? AND expires_at > {NOW}",
            (value,),
        ) as cursor:
            row = await cursor.fetchone()
        return Upload(*row) if row else None

    async def get(self, upload_id: str) -> Upload | None:
        """Find an upload that the server still keeps."""
        return await self.find("upload_id", upload_id)

    async def by_token(self, token: str) -> Upload | None:
        return await self.find("token", token)

    async def claim(self, token: str) -> Upload | None:
        """Give the link to one request. Each later request for the link gets None."""
        storage = await self.prepared()
        async with storage.execute(
            f"""
            UPDATE docker_uploads SET state = ?
                WHERE token = ? AND state = ? AND url_expires_at > {NOW}
            """,
            (self.RECEIVING, token, self.PENDING),
        ) as cursor:
            claimed = cursor.rowcount == 1
        return await self.by_token(token) if claimed else None

    async def settle(
        self, upload: Upload, state: str, *, error: str | None = None, digest: str | None = None
    ) -> Upload:
        """Record the result of the request and give the changed upload."""
        storage = await self.prepared()
        async with storage.execute(
            "UPDATE docker_uploads SET state = ?, error = ?, digest = ? WHERE upload_id = ?",
            (state, error, digest, upload.upload_id),
        ):
            pass
        return await self.get(upload.upload_id) or upload

    async def sweep(self) -> None:
        storage = await self.prepared()
        async with storage.execute(f"DELETE FROM docker_uploads WHERE expires_at <= {NOW}"):
            pass

    async def sweeping(self, *, every: float = 60.0) -> None:
        """Remove old uploads until cancelled. A failed sweep is logged and tried again."""
        while True:
            await asyncio.sleep(every)
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 -- a sweep must not end the loop
                log.exception("sweeping uploads failed; trying again in %ss", every)


class Rejected(Exception):
    """The request cannot give the file. `status` is the HTTP status of the answer."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class Uploading:
    """The parts of the upload feature. It exists only on the HTTP transport."""

    uploads: Uploads
    client: Docker
    #: Image of the container through which the server writes into a volume.
    image: str
    #: The largest file that `upload_start` accepts, in bytes.
    max_bytes: int = 1024**3
    #: Directory of the temporary files. None is the directory of the system.
    directory: str | None = None

    PATH = "/f"
    CHUNK = 64 * 1024
    MOUNT = "/volume"
    HOLDER = "docker-tiny-mcp-upload-"
    GONE = "This link does not exist or has expired."

    def link(self, request: web.Request, upload: Upload) -> str:
        """Build the public link from the URL at which the client reached this server."""
        return str(origin(request).with_path(f"{self.PATH}/{upload.token}"))

    def setup(self, app: web.Application) -> None:
        app.router.add_post(self.PATH + "/{token}", self.receive)

    async def check_volume(self, volume: str) -> None:
        """Check that the volume exists.

        Docker makes a missing volume when a container mounts it.
        """
        async with clear("checking the volume", subject=f"volume {volume}"):
            found = await self.client.volumes.get(volume)
            await found.show()

    async def take(self, request: web.Request, upload: Upload, held: IO[bytes]) -> str:
        """Copy the body of the request into the temporary file. Return its SHA-256 digest."""
        declared = request.content_length
        if declared is not None and declared != upload.size_bytes:
            raise Rejected(
                400, f"Content-Length is {declared}, but the upload has {upload.size_bytes} bytes"
            )
        digest = hashlib.sha256()
        received = 0
        async for chunk in request.content.iter_chunked(self.CHUNK):
            received += len(chunk)
            if received > upload.size_bytes:
                raise Rejected(413, f"the body is longer than {upload.size_bytes} bytes")
            digest.update(chunk)
            await asyncio.to_thread(held.write, chunk)
        if received != upload.size_bytes:
            raise Rejected(400, f"the body has {received} of {upload.size_bytes} bytes")
        found = digest.hexdigest()
        if upload.expected and found != upload.expected:
            raise Rejected(422, f"the SHA-256 digest of the body is {found}, not {upload.expected}")
        return found

    async def archive(self, upload: Upload, held: IO[bytes]) -> AsyncGenerator[bytes, None]:
        """Give the temporary file as a tar archive of one member."""
        entry = tarfile.TarInfo(upload.path)
        entry.size = upload.size_bytes
        entry.mode = 0o644
        entry.mtime = int(time.time())
        yield entry.tobuf(tarfile.PAX_FORMAT)
        await asyncio.to_thread(held.seek, 0)
        while chunk := await asyncio.to_thread(held.read, self.CHUNK):
            yield chunk
        # Fill the last block, then end the archive with two empty blocks.
        yield b"\0" * (-upload.size_bytes % tarfile.BLOCKSIZE + 2 * tarfile.BLOCKSIZE)

    async def publish(self, upload: Upload, held: IO[bytes]) -> None:
        """Write the checked file into the volume.

        Docker extracts an archive into a container that never ran. The
        container mounts only this volume, so a link in the volume cannot name
        a file of another volume.
        """
        await self.check_volume(upload.volume)
        subject = f"{upload.path} in volume {upload.volume}"
        async with clear("writing the file", subject=subject):
            try:
                await self.client.images.inspect(self.image)
            except DockerError as error:
                if error.status != 404:
                    raise
                log.info("pulling %s for the upload container", self.image)
                await self.client.images.pull(self.image)
            holder = await self.client.containers.create(
                {
                    "Image": self.image,
                    "Labels": {
                        "description": "Receives one file of the docker-tiny-mcp upload tool."
                    },
                    "HostConfig": {
                        "NetworkMode": "none",
                        "Mounts": [
                            {"Type": "volume", "Source": upload.volume, "Target": self.MOUNT}
                        ],
                    },
                },
                name=self.HOLDER + upload.upload_id,
            )
            try:
                await holder.put_archive(self.MOUNT, self.archive(upload, held))
            finally:
                try:
                    await holder.delete(force=True)
                except (DockerError, OSError) as error:
                    log.warning("removing the upload container failed: %s", error)

    async def receive(self, request: web.Request) -> web.Response:
        """Take the file of one upload. The token is the only credential.

        The first request ends the link, also when the request fails.
        """
        token = request.match_info["token"]
        upload = await self.uploads.claim(token)
        if upload is None:
            used = await self.uploads.by_token(token)
            if used is None or used.shown_state == Uploads.EXPIRED:
                raise web.HTTPNotFound(text=self.GONE)
            return web.json_response(
                used.report() | {"error": used.error or "This link was already used."}, status=409
            )
        status, state, error, digest = 500, Uploads.FAILED, "the transfer stopped", None
        try:
            with tempfile.TemporaryFile(dir=self.directory) as held:
                digest = await self.take(request, upload, held)
                await self.publish(upload, held)
            status, state, error = 200, Uploads.READY, None
        except Rejected as refused:
            status, error, digest = refused.status, refused.reason, None
        except NotFound as missing:
            status, error, digest = 404, str(missing), None
        except Trouble as trouble:
            status, error, digest = 409, str(trouble), None
        except OSError as failure:
            # The client closed the connection, or the temporary file cannot hold the body.
            status, error, digest = 400, f"the transfer failed: {failure}", None
        finally:
            # A cancelled request also ends the upload.
            upload = await asyncio.shield(
                self.uploads.settle(upload, state, error=error, digest=digest)
            )
        if state != Uploads.READY:
            log.info("upload %s failed: %s", upload.upload_id, error)
        return web.json_response(upload.report(), status=status)


__all__ = [
    "Rejected",
    "Upload",
    "Uploading",
    "Uploads",
    "target",
]
