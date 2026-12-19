"""Share files of named volumes through short HTTP links.

One running nginx container mounts the volume directory of the daemon
read-only and publishes a port on the loopback address of the Docker host.
The server finds the share of a link and passes the request to nginx, which
gives ranges, validators and conditional requests.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import posixpath
import secrets
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from aiodocker import Docker
from aiodocker.containers import DockerContainer
from aiodocker.exceptions import DockerError
from aiohttp import ClientConnectionError, ClientResponse, ClientSession, ClientTimeout, web
from aiohttp.helpers import content_disposition_header
from aiohttp_tiny_mcp.storage.sqlite import NOW, SqliteStorage
from yarl import URL

from .errors import Conflict, NotFound, Trouble, Unreachable, clear

log = logging.getLogger(__name__)

SHARE_PATH = "/s"
READER_NAME = "docker-tiny-mcp-share"
READER_PORT = "8080/tcp"
KEY_HEADER = "X-Share-Key"
CONFIG_LABEL = "docker-tiny-mcp.share-config"
CHUNK = 64 * 1024
# A large file has no total time limit. A silent container still fails.
READ_TIMEOUT = ClientTimeout(total=None, sock_connect=5, sock_read=60)
# nginx answers these for a file. Each other status means that there is no file to send.
FILE_STATUSES = (200, 206, 304, 416)
REQUEST_HEADERS = ("Range", "If-Range", "If-None-Match", "If-Modified-Since", "Accept-Encoding")
RESPONSE_HEADERS = (
    "Content-Length",
    "Content-Range",
    "Content-Encoding",
    "ETag",
    "Last-Modified",
    "Accept-Ranges",
    "Vary",
)

# `disable_symlinks` refuses each path that has a symbolic link, so a link in
# a volume cannot name a file of another volume. The workers run as root with
# only CAP_DAC_READ_SEARCH, because volume files can belong to each user.
# A request without the key gets 401: the published port is open to each
# process on the Docker host.
# nginx compresses text files, so the server sends its data unchanged. nginx
# selects the files by the type that it derives from the file name.
NGINX_CONF = """
user root;
worker_processes 1;
pid /tmp/nginx.pid;
error_log stderr warn;
events { worker_connections 256; }
http {
    access_log off;
    server_tokens off;
    sendfile on;
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    gzip on;
    gzip_vary on;
    gzip_min_length 1024;
    gzip_comp_level 5;
    gzip_types text/plain text/css text/csv text/xml text/markdown text/javascript
        application/javascript application/json application/xml application/wasm
        application/xhtml+xml image/svg+xml;
    client_body_temp_path /tmp/body;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    server {
        listen 8080;
        root /volumes;
        disable_symlinks on;
        if ($http_x_share_key != "%s") { return 401; }
    }
}
"""
START = (
    'printf "%s" "$NGINX_CONF" > /tmp/nginx.conf && exec nginx -c /tmp/nginx.conf -g "daemon off;"'
)

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS docker_shares (
        token      TEXT PRIMARY KEY,
        volume     TEXT NOT NULL,
        path       TEXT NOT NULL,
        mime_type  TEXT NOT NULL,
        expires_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS docker_shares_volume ON docker_shares (volume)",
    "CREATE INDEX IF NOT EXISTS docker_shares_expiry ON docker_shares (expires_at)",
)


class VolumeMissing(NotFound):
    """The volume of a share does not exist."""


@dataclass(frozen=True)
class Share:
    token: str
    volume: str
    path: str
    mime_type: str
    expires_at: int


class Shares:
    """Share records in the state database. Without a database, no share exists."""

    def __init__(self, storage: SqliteStorage | None = None) -> None:
        self.storage = storage
        self.ready = False

    async def prepared(self) -> SqliteStorage:
        if self.storage is None:
            raise Conflict("this server does not share files")
        if not self.ready:
            for statement in SCHEMA:
                async with self.storage.execute(statement):
                    pass
            self.ready = True
        return self.storage

    async def add(self, volume: str, path: str, mime_type: str, ttl_seconds: int) -> Share:
        storage = await self.prepared()
        # The token is the only credential of the link: 128 random bits.
        token = secrets.token_urlsafe(16)
        made = Share(token, volume, path, mime_type, int(time.time()) + ttl_seconds)
        async with storage.execute(
            """
            INSERT INTO docker_shares (token, volume, path, mime_type, expires_at)
                VALUES (?, ?, ?, ?, ?)
            """,
            (made.token, made.volume, made.path, made.mime_type, made.expires_at),
        ):
            pass
        return made

    async def get(self, token: str) -> Share | None:
        """Find a share that has not expired."""
        storage = await self.prepared()
        async with storage.execute(
            f"""
            SELECT token, volume, path, mime_type, expires_at FROM docker_shares
                WHERE token = ? AND expires_at > {NOW}
            """,
            (token,),
        ) as cursor:
            row = await cursor.fetchone()
        return Share(*row) if row else None

    async def forget_volumes(self, names: Iterable[str]) -> None:
        """Remove the shares of volumes that no longer exist."""
        if self.storage is None:
            return
        storage = await self.prepared()
        for name in names:
            async with storage.execute("DELETE FROM docker_shares WHERE volume = ?", (name,)):
                pass

    async def sweep(self) -> None:
        storage = await self.prepared()
        async with storage.execute(f"DELETE FROM docker_shares WHERE expires_at <= {NOW}"):
            pass

    async def sweeping(self, *, every: float = 60.0) -> None:
        """Remove expired shares until cancelled. A failed sweep is logged and tried again."""
        while True:
            await asyncio.sleep(every)
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 -- a sweep must not end the loop
                log.exception("sweeping shares failed; trying again in %ss", every)


def inside(volume: str, path: str) -> str:
    """Give the URL path of a volume file in the share container.

    Normalize the path first, so that `..` cannot leave the volume.
    """
    relative = posixpath.normpath("/" + path.lstrip("/"))
    if relative == "/":
        raise Conflict("Name a file inside the volume.")
    return f"/{volume}/_data{relative}"


def located(raw: Mapping[str, Any]) -> tuple[URL, str]:
    """Read the published address and the key from the details of the running container."""
    try:
        published = raw["NetworkSettings"]["Ports"][READER_PORT][0]["HostPort"]
        env = dict(item.split("=", 1) for item in raw["Config"]["Env"])
        return URL.build(scheme="http", host="127.0.0.1", port=int(published)), env["SHARE_KEY"]
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise Trouble("the share container has no published port or no key") from error


class VolumeReader:
    """Read volume files through the nginx container."""

    def __init__(self, client: Docker, image: str) -> None:
        self.client = client
        self.image = image
        # A change of the image or of the configuration replaces the container.
        self.version = hashlib.sha256(f"{image}\n{NGINX_CONF}\n{START}".encode()).hexdigest()[:16]
        self.starting = asyncio.Lock()
        self.cached: tuple[URL, str] | None = None
        self.session: ClientSession | None = None

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def create(self) -> DockerContainer:
        info = await self.client.system.info()
        root = str(info.get("DockerRootDir") or "")
        if not root:
            raise Conflict("the daemon does not report its data directory")
        try:
            await self.client.images.inspect(self.image)
        except DockerError as error:
            if error.status != 404:
                raise
            log.info("pulling %s for the share container", self.image)
            await self.client.images.pull(self.image)
        try:
            # A network of its own: no other container can connect to nginx.
            await self.client.networks.create({"Name": READER_NAME, "Driver": "bridge"})
        except DockerError as error:
            if error.status != 409:
                raise
        key = secrets.token_urlsafe(32)
        config: dict[str, Any] = {
            "Image": self.image,
            "Entrypoint": ["sh", "-c", START],
            "Cmd": [],
            "Env": [f"NGINX_CONF={NGINX_CONF % key}", f"SHARE_KEY={key}"],
            "ExposedPorts": {READER_PORT: {}},
            "Labels": {
                "description": "Serves the files that the docker-tiny-mcp share tool publishes.",
                CONFIG_LABEL: self.version,
            },
            "HostConfig": {
                "Init": True,
                "ReadonlyRootfs": True,
                "NetworkMode": READER_NAME,
                "CapDrop": ["ALL"],
                "CapAdd": ["DAC_READ_SEARCH"],
                "Tmpfs": {"/tmp": "rw,nosuid,size=16m"},
                "Binds": [f"{root}/volumes:/volumes:ro"],
                # Docker selects a free port. Only the Docker host can connect to it.
                "PortBindings": {READER_PORT: [{"HostIp": "127.0.0.1", "HostPort": ""}]},
                "RestartPolicy": {"Name": "unless-stopped"},
            },
        }
        try:
            return await self.client.containers.create(config, name=READER_NAME)
        except DockerError as error:
            # Another worker made the container between the check and this call.
            if error.status != 409:
                raise
            return self.client.containers.container(READER_NAME)

    async def address(self) -> tuple[URL, str]:
        """Give the address and the key of nginx. Create or start the container if necessary."""
        if self.cached is not None:
            return self.cached
        async with self.starting, clear("preparing the share container"):
            container = self.client.containers.container(READER_NAME)
            try:
                raw: dict[str, Any] | None = await container.show()
            except DockerError as error:
                if error.status != 404:
                    raise
                raw = None
            if (
                raw
                and ((raw.get("Config") or {}).get("Labels") or {}).get(CONFIG_LABEL)
                != self.version
            ):
                await container.delete(force=True)
                raw = None
            if raw is None:
                container = await self.create()
            if raw is None or (raw.get("State") or {}).get("Status") != "running":
                await container.start()
                # Docker publishes the port when the container starts.
                raw = await container.show()
            self.cached = located(raw)
            return self.cached

    async def check_volume(self, volume: str) -> None:
        try:
            found = await self.client.volumes.get(volume)
            raw = await found.show()
        except DockerError as error:
            if error.status == 404:
                raise VolumeMissing(f"volume {volume} was not found") from error
            raise Trouble(f"checking the volume {volume} failed: {error.message}") from error
        except OSError as error:
            raise Trouble(f"cannot reach the Docker daemon: {error}") from error
        # The files of such a volume are in its directory only while a container mounts it.
        if raw.get("Driver") != "local" or raw.get("Options"):
            raise Conflict(f"volume {volume} has a driver or mount options that share cannot read")

    @asynccontextmanager
    async def request(
        self, method: str, volume: str, path: str, headers: Mapping[str, str] | None = None
    ) -> AsyncIterator[ClientResponse]:
        """Send one request for a volume file to nginx.

        Try again while nginx starts, and after another worker replaced the
        container, which changes the port and the key.
        """
        target = inside(volume, path)
        if self.session is None:
            self.session = ClientSession(timeout=READ_TIMEOUT, auto_decompress=False)
        response = None
        for attempt in range(6):
            base, key = await self.address()
            try:
                response = await self.session.request(
                    method,
                    base.with_path(target),
                    # Without this default, the HTTP client asks for compressed data.
                    headers={"Accept-Encoding": "identity", **(headers or {}), KEY_HEADER: key},
                    allow_redirects=False,
                )
            except ClientConnectionError:
                self.cached = None
                await asyncio.sleep(0.2 * attempt)
                continue
            if response.status != 401:
                break
            response.release()
            response = None
            self.cached = None
        if response is None:
            raise Unreachable(
                "the share container does not answer on the loopback address. "
                "The server must run on the Docker host."
            )
        try:
            yield response
        finally:
            # Close the connection: the caller can stop before the end of the file.
            response.close()

    async def size(self, volume: str, path: str) -> int:
        """Check that the path is a regular file in the volume and return its size."""
        subject = f"{path} in volume {volume}"
        await self.check_volume(volume)
        async with self.request("HEAD", volume, path) as response:
            if response.status == 404:
                raise NotFound(f"{subject} was not found")
            if response.status != 200:
                # nginx redirects a directory and refuses a symbolic link.
                raise Conflict(f"{subject} is not a regular file")
            return int(response.headers.get("Content-Length", 0))


@dataclass(frozen=True)
class Sharing:
    """The parts of the share feature. It exists only on the HTTP transport."""

    shares: Shares
    reader: VolumeReader

    def link(self, request: web.Request, share: Share) -> str:
        """Build the public link from the URL at which the client reached this server."""
        url = request.url.origin()
        # A TLS proxy sends the request as http and names the public scheme here.
        forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if forwarded in ("http", "https"):
            url = url.with_scheme(forwarded)
        return str(url.with_path(f"{SHARE_PATH}/{share.token}"))

    def setup(self, app: web.Application) -> None:
        app.router.add_get(SHARE_PATH + "/{token}", self.download)

    async def download(self, request: web.Request) -> web.StreamResponse:
        """Pass a request for a shared file to nginx. The token is the only credential."""
        gone = "This link does not exist or has expired."
        share = await self.shares.get(request.match_info["token"])
        if share is None:
            raise web.HTTPNotFound(text=gone)
        mime_type = share.mime_type
        if mime_type.startswith("text/") and "charset=" not in mime_type:
            mime_type += "; charset=utf-8"
        headers = {
            "Content-Disposition": content_disposition_header(
                "inline", filename=posixpath.basename(share.path)
            ),
            # The file is content of the agent. The sandbox gives a page its own
            # origin, so its scripts cannot reach the console of this server.
            "Content-Security-Policy": "sandbox allow-scripts",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            # The file can change, so a browser must check its copy each time.
            "Cache-Control": "private, no-cache",
        }
        wanted = {
            name: request.headers[name] for name in REQUEST_HEADERS if name in request.headers
        }
        response: web.StreamResponse | None = None
        try:
            async with self.reader.request(
                request.method, share.volume, share.path, wanted
            ) as found:
                if found.status not in FILE_STATUSES:
                    if found.status == 404:
                        await self.reader.check_volume(share.volume)
                    raise NotFound(f"nginx answered {found.status}")
                headers.update(
                    {
                        name: found.headers[name]
                        for name in RESPONSE_HEADERS
                        if name in found.headers
                    }
                )
                if found.status in (200, 206):
                    headers["Content-Type"] = mime_type
                response = web.StreamResponse(status=found.status, headers=headers)
                await response.prepare(request)
                if request.method != "HEAD":
                    async for chunk in found.content.iter_chunked(CHUNK):
                        await response.write(chunk)
        except VolumeMissing:
            await self.shares.forget_volumes([share.volume])
            raise web.HTTPNotFound(text=gone) from None
        except Trouble as error:
            if response is not None:
                raise
            log.info("share %s of volume %s failed: %s", share.path, share.volume, error)
            raise web.HTTPNotFound(text=gone) from None
        await response.write_eof()
        return response

    async def start(self) -> None:
        """Start the share container. A failure is logged; each use tries again."""
        try:
            await self.reader.address()
        except (Trouble, DockerError, OSError) as error:
            log.warning("the share container did not start: %s", error)

    async def close(self) -> None:
        await self.reader.close()


__all__ = [
    "READER_NAME",
    "SHARE_PATH",
    "Share",
    "Shares",
    "Sharing",
    "VolumeMissing",
    "VolumeReader",
]
