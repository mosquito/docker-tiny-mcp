"""Uploads of files into volumes through short HTTP links."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator

import pytest
from aiohttp import ClientSession, web
from aiohttp_tiny_mcp import Client, Endpoint, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore

from docker_tiny_mcp.__main__ import Parser, assemble
from docker_tiny_mcp.consent import Policy
from docker_tiny_mcp.errors import Conflict
from docker_tiny_mcp.server import build
from docker_tiny_mcp.uploads import Uploading, Uploads, target

pytestmark = pytest.mark.asyncio

MODERN = AdapterSet.default().by_version["2026-07-28"]
VOLUME = "orphan-data"
PHOTO = bytes(range(256)) * 700


@pytest.fixture
def uploading(storage, client) -> Uploading:
    return Uploading(Uploads(storage), client, "nginx:alpine", max_bytes=1024**2)


@pytest.fixture
async def base(uploading, storage, client) -> AsyncIterator[str]:
    """Address of a server that has the MCP endpoint and the upload route."""
    registry = build(
        Registry(
            "docker",
            "0.1.0",
            hub=SqliteHub(storage, look_again=0.01),
            session_store=SqliteSessionStore(storage),
        ),
        client,
        Policy("never"),
        uploading=uploading,
    )
    app = Endpoint(registry).app("/mcp")
    uploading.setup(app)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    try:
        yield f"http://{host}:{port}"
    finally:
        await runner.cleanup()


async def call(base: str, tool: str, arguments: dict):
    async with Client(f"{base}/mcp", MODERN) as client:
        await client.initialize()
        return await client.call_tool(tool, arguments)


async def start(base: str, path: str = "input/photo.jpg", content: bytes = PHOTO, **more) -> dict:
    result = await call(
        base, "upload_start", {"volume": VOLUME, "path": path, "size_bytes": len(content)} | more
    )
    assert not result.is_error, result.content
    return result.structured_content


async def post(url: str, body, **headers: str) -> tuple[int, dict]:
    async with ClientSession() as session:
        async with session.post(url, data=body, headers=headers) as response:
            is_json = response.content_type == "application/json"
            return response.status, await response.json() if is_json else {}


async def status(base: str, upload_id: str) -> dict:
    result = await call(base, "upload_status", {"upload_id": upload_id})
    assert not result.is_error, result.content
    return result.structured_content


async def test_a_file_goes_into_the_volume_with_one_request(base, fake):
    digest = hashlib.sha256(PHOTO).hexdigest()
    started = await start(base, sha256=digest.upper())
    assert started["method"] == "POST"
    assert started["url"].startswith(f"{base}/f/")
    assert started["headers"] == {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(PHOTO)),
    }
    assert started["hint"] == (
        "curl --fail --data-binary @FILE -H 'Content-Type: application/octet-stream' "
        f"'{started['url']}'"
    )
    assert (await status(base, started["upload_id"]))["state"] == "pending"

    code, answer = await post(started["url"], PHOTO, **started["headers"])

    expected = {
        "upload_id": started["upload_id"],
        "state": "ready",
        "volume": VOLUME,
        "path": "input/photo.jpg",
        "size_bytes": len(PHOTO),
        "sha256": digest,
        "error": None,
    }
    assert (code, answer) == (200, expected)
    assert fake.volume_files[VOLUME]["/input/photo.jpg"] == PHOTO
    assert await status(base, started["upload_id"]) == expected
    # The server removes the container through which it wrote the file.
    made = fake.created[-1]
    assert made["name"] == f"docker-tiny-mcp-upload-{started['upload_id']}"
    assert made["config"]["HostConfig"] == {
        "NetworkMode": "none",
        "Mounts": [{"Type": "volume", "Source": VOLUME, "Target": "/volume"}],
    }
    assert fake.find(made["name"]) is None and not fake.started


async def test_an_upload_replaces_the_file_at_the_path(base, fake):
    fake.volume_files[VOLUME] = {"/notes.txt": b"old"}
    started = await start(base, "notes.txt", b"new text")
    code, answer = await post(started["url"], b"new text")
    assert (code, answer["state"]) == (200, "ready")
    assert fake.volume_files[VOLUME]["/notes.txt"] == b"new text"


async def test_a_link_takes_one_request(base, fake):
    started = await start(base)
    assert (await post(started["url"], PHOTO))[0] == 200
    fake.volume_files[VOLUME].clear()
    code, answer = await post(started["url"], PHOTO)
    assert (code, answer["state"], answer["error"]) == (409, "ready", "This link was already used.")
    assert fake.volume_files[VOLUME] == {}


async def chunks(content: bytes):
    """Send a body without a Content-Length header."""
    for first in range(0, len(content), 4096):
        yield content[first : first + 4096]


@pytest.mark.parametrize(
    ("body", "more", "code", "said"),
    [
        (PHOTO[:-1], {}, 400, "Content-Length is 179199"),
        (chunks(PHOTO[:-1]), {}, 400, "the body has 179199 of 179200 bytes"),
        (chunks(PHOTO + b"!"), {}, 413, "the body is longer than 179200 bytes"),
        (PHOTO, {"sha256": "0" * 64}, 422, "the SHA-256 digest of the body is"),
    ],
    ids=["declared-size", "short-body", "long-body", "digest"],
)
async def test_a_body_that_is_not_the_file_changes_nothing(base, fake, body, more, code, said):
    fake.volume_files[VOLUME] = {"/input/photo.jpg": b"old"}
    started = await start(base, **more)

    answered, answer = await post(started["url"], body)

    assert (answered, answer["state"]) == (code, "failed") and said in answer["error"]
    assert fake.volume_files[VOLUME] == {"/input/photo.jpg": b"old"}
    assert not fake.created
    found = await status(base, started["upload_id"])
    assert found["state"] == "failed" and said in found["error"]
    # The failed request ended the link.
    assert (await post(started["url"], PHOTO))[0] == 409
    assert fake.volume_files[VOLUME] == {"/input/photo.jpg": b"old"}


async def test_a_link_stops_after_its_time(base, fake, monkeypatch):
    monkeypatch.setattr(Uploads, "URL_TTL", -1)
    started = await start(base)
    assert (await post(started["url"], PHOTO))[0] == 404
    assert (await status(base, started["upload_id"]))["state"] == "expired"
    assert (await post(f"{base}/f/00000000-0000-4000-8000-000000000000", PHOTO))[0] == 404
    assert "/input/photo.jpg" not in fake.volume_files.get(VOLUME, {})


async def test_the_server_forgets_an_upload_after_its_time(base, uploading, monkeypatch):
    monkeypatch.setattr(Uploads, "STATUS_TTL", -1)
    monkeypatch.setattr(Uploads, "URL_TTL", 0)
    started = await start(base)
    result = await call(base, "upload_status", {"upload_id": started["upload_id"]})
    assert result.is_error and "was not found" in result.content[0].text
    await uploading.uploads.sweep()
    async with uploading.uploads.storage.execute("SELECT count(*) FROM docker_uploads") as cursor:
        assert await cursor.fetchone() == (0,)


async def test_a_volume_that_went_away_fails_the_upload(base, fake):
    started = await start(base)
    fake.volumes[:] = [volume for volume in fake.volumes if volume["Name"] != VOLUME]
    code, answer = await post(started["url"], PHOTO)
    assert (code, answer["state"]) == (404, "failed")
    assert answer["error"] == f"volume {VOLUME} was not found"
    assert not fake.created


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"volume": "no-such-volume"}, "volume no-such-volume was not found"),
        ({"size_bytes": 1024**2 + 1}, "this server accepts 1048576"),
        ({"path": "/"}, "Name a file inside the volume."),
        ({"path": "input/"}, "Name a file inside the volume."),
    ],
)
async def test_upload_start_refuses_what_it_cannot_take(base, arguments, said):
    wanted = {"volume": VOLUME, "path": "input/photo.jpg", "size_bytes": 10} | arguments
    result = await call(base, "upload_start", wanted)
    assert result.is_error and said in result.content[0].text


async def test_the_path_stays_inside_the_volume():
    assert target("/a/../../b/./c.txt") == "b/c.txt"
    assert target("report/index.html") == "report/index.html"
    with pytest.raises(Conflict):
        target("..")


async def test_without_uploading_there_are_no_upload_tools(registry):
    assert not {"upload_start", "upload_status"} & set(registry.tools)


async def test_the_settings_turn_the_upload_tools_off(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    for extra, offered in (([], True), (["--no-upload"], False), (["--stdio"], False)):
        registry, storage, docker, _ = assemble(Parser().parse_args(arguments + extra))
        try:
            assert ("upload_start" in registry.tools) is offered
            assert ("upload_status" in registry.tools) is offered
            if offered:
                uploading = registry.providers[Uploading].value
                assert (uploading.max_bytes, uploading.directory) == (1024**3, None)
        finally:
            await registry.aclose()
            await docker.close()
            await storage.close()
    with pytest.raises(SystemExit, match="--upload-max-bytes"):
        assemble(Parser().parse_args(arguments + ["--upload-max-bytes", "0"]))
