"""Share links for volume files, served through the nginx share container."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
from collections.abc import AsyncIterator, Mapping

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from aiohttp_tiny_mcp import Client, Endpoint, Registry, elicit_accept, elicit_decline
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore

from docker_tiny_mcp.__main__ import Parser
from docker_tiny_mcp.consent import Policy
from docker_tiny_mcp.errors import Conflict
from docker_tiny_mcp.events import relay
from docker_tiny_mcp.server import build
from docker_tiny_mcp.shares import (
    Shares,
    Sharing,
    VolumeReader,
    binding,
    inside,
)

pytestmark = pytest.mark.asyncio

MODERN = AdapterSet.default().by_version["2026-07-28"]
PAGE = b"<h1>report</h1>\n"


def fake_nginx(fake) -> web.Application:
    """Serve the volume files of the fake daemon as the nginx container does."""

    async def serve(request: web.Request) -> web.StreamResponse:
        made = fake.created[-1]["config"]
        key = dict(item.split("=", 1) for item in made["Env"])["SHARE_KEY"]
        if fake.containers[fake.find(VolumeReader.NAME)]["State"] != "running":
            # A stopped container accepts no connection.
            assert request.transport is not None
            request.transport.close()
            return web.Response()
        if request.headers.get(VolumeReader.KEY_HEADER) != key:
            raise web.HTTPUnauthorized()
        files = fake.volume_files.get(request.match_info["volume"], {})
        path = "/" + request.match_info["path"]
        if any(name.startswith(path + "/") for name in files):
            raise web.HTTPMovedPermanently(request.path + "/")
        if path not in files:
            raise web.HTTPNotFound()
        content = files[path]
        headers = {
            "ETag": f'"{hashlib.md5(content).hexdigest()}"',
            "Last-Modified": "Sat, 19 Dec 2026 18:40:23 GMT",
            "Accept-Ranges": "bytes",
        }
        if request.headers.get("If-None-Match") == headers["ETag"]:
            return web.Response(status=304, headers=headers)
        text = path.endswith(".html") and len(content) >= 1024
        if text and "gzip" in request.headers.get("Accept-Encoding", ""):
            headers |= {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
            return web.Response(body=gzip.compress(content), headers=headers)
        if wanted := request.headers.get("Range"):
            first, last = (int(part) for part in wanted.removeprefix("bytes=").split("-"))
            headers["Content-Range"] = f"bytes {first}-{last}/{len(content)}"
            return web.Response(status=206, body=content[first : last + 1], headers=headers)
        return web.Response(body=content, headers=headers)

    app = web.Application()
    app.router.add_get("/{volume}/_data/{path:.*}", serve)
    return app


@pytest.fixture
async def sharing(storage, client, fake) -> AsyncIterator[Sharing]:
    """The share feature, with a local server in the place of the published nginx port."""
    runner = web.AppRunner(fake_nginx(fake))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.published_port = runner.addresses[0][1]
    sharing = Sharing(Shares(storage), VolumeReader(client, "nginx:alpine"))
    try:
        yield sharing
    finally:
        await sharing.close()
        await runner.cleanup()


@pytest.fixture
async def base(sharing, storage, client, fake) -> AsyncIterator[str]:
    """Address of a server that has the MCP endpoint and the share route."""
    fake.volume_files["orphan-data"] = {"/report/index.html": PAGE, "/data.bin": b"\0\1\2"}
    registry = build(
        Registry(
            "docker",
            "0.1.0",
            hub=SqliteHub(storage, look_again=0.01),
            session_store=SqliteSessionStore(storage),
        ),
        client,
        Policy("never"),
        sharing=sharing,
    )
    app = Endpoint(registry).app("/mcp")
    sharing.setup(app)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    try:
        yield f"http://{host}:{port}"
    finally:
        await runner.cleanup()


async def call(base: str, tool: str, arguments: dict, **headers: str):
    async with Client(f"{base}/mcp", MODERN, headers=headers or None) as client:
        await client.initialize()
        return await client.call_tool(tool, arguments)


async def fetch(
    url: str, method: str = "GET", **headers: str
) -> tuple[int, Mapping[str, str], bytes]:
    async with ClientSession() as session:
        async with session.request(method, url, headers=headers) as response:
            return response.status, response.headers, await response.read()


async def test_a_shared_file_is_served_without_authentication(base, fake):
    shared = await call(base, "share", {"volume": "orphan-data", "path": "report/index.html"})

    found = shared.structured_content
    assert found["url"].startswith(f"{base}/s/")
    assert found["mime_type"] == "text/html"
    assert found["size_bytes"] == len(PAGE)
    status, headers, body = await fetch(found["url"])
    assert (status, body) == (200, PAGE)
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Content-Disposition"] == 'inline; filename="index.html"'
    assert headers["Content-Security-Policy"] == "sandbox allow-scripts"
    assert headers["X-Content-Type-Options"] == "nosniff"
    status, headers, body = await fetch(found["url"], "HEAD")
    assert (status, headers["Content-Length"], body) == (200, str(len(PAGE)), b"")


async def test_ranges_and_validators_come_from_nginx(base):
    shared = await call(base, "share", {"volume": "orphan-data", "path": "report/index.html"})
    url = shared.structured_content["url"]

    status, headers, body = await fetch(url, Range="bytes=1-3")
    assert (status, body, headers["Content-Range"]) == (206, PAGE[1:4], f"bytes 1-3/{len(PAGE)}")
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    status, headers, body = await fetch(url)
    assert headers["Accept-Ranges"] == "bytes" and headers["Last-Modified"]
    status, headers, body = await fetch(url, **{"If-None-Match": headers["ETag"]})
    assert (status, body) == (304, b"")


async def test_nginx_compresses_and_the_server_sends_the_data_unchanged(base, fake):
    page = PAGE * 100
    fake.volume_files["orphan-data"]["/long.html"] = page
    shared = await call(base, "share", {"volume": "orphan-data", "path": "long.html"})
    assert shared.structured_content["size_bytes"] == len(page)
    url = shared.structured_content["url"]

    async with ClientSession(auto_decompress=False) as session:
        async with session.get(url, headers={"Accept-Encoding": "gzip"}) as response:
            packed = await response.read()
            assert response.headers["Content-Encoding"] == "gzip"
            assert response.headers["Vary"] == "Accept-Encoding"
        async with session.get(url, headers={"Accept-Encoding": "identity"}) as response:
            assert "Content-Encoding" not in response.headers
            assert await response.read() == page

    assert gzip.decompress(packed) == page


async def test_the_share_container_publishes_nginx_on_the_loopback_address(base, fake):
    await call(base, "share", {"volume": "orphan-data", "path": "data.bin"})
    await call(base, "share", {"volume": "orphan-data", "path": "data.bin"})

    assert fake.pulled == ["nginx:alpine"]
    assert [network["Name"] for network in fake.created_networks] == [VolumeReader.NAME]
    [made] = fake.created
    assert made["name"] == VolumeReader.NAME
    assert "nginx" in made["config"]["Entrypoint"][-1]
    host = made["config"]["HostConfig"]
    assert host["Binds"] == ["/var/lib/docker/volumes:/volumes:ro"]
    assert host["PortBindings"] == {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]}
    assert host["Init"] and host["ReadonlyRootfs"] and host["NetworkMode"] == VolumeReader.NAME
    assert (host["CapDrop"], host["CapAdd"]) == (["ALL"], ["DAC_READ_SEARCH"])
    assert len(fake.started) == 1


async def test_a_stopped_share_container_is_started_again(base, fake):
    shared = await call(base, "share", {"volume": "orphan-data", "path": "data.bin"})
    fake.containers[fake.find(VolumeReader.NAME)]["State"] = "exited"

    status, _, body = await fetch(shared.structured_content["url"])

    assert (status, body) == (200, b"\0\1\2")
    assert len(fake.started) == 2


async def test_a_share_container_of_another_version_is_replaced(base, fake, client, sharing):
    await call(base, "share", {"volume": "orphan-data", "path": "data.bin"})
    other = VolumeReader(client, "nginx:mainline-alpine")
    try:
        assert await other.size("orphan-data", "data.bin") == 3
    finally:
        await other.close()

    assert [made["config"]["Image"] for made in fake.created] == [
        "nginx:alpine",
        "nginx:mainline-alpine",
    ]
    assert len(fake.removed) == 1


async def test_the_given_content_type_replaces_the_guess(base):
    shared = await call(
        base, "share", {"volume": "orphan-data", "path": "data.bin", "mime_type": "image/png"}
    )

    assert shared.structured_content["mime_type"] == "image/png"
    _, headers, _ = await fetch(shared.structured_content["url"])
    assert headers["Content-Type"] == "image/png"


async def test_an_unknown_file_name_is_served_as_bytes(base, fake):
    fake.volume_files["orphan-data"]["/blob"] = b"x"

    shared = await call(base, "share", {"volume": "orphan-data", "path": "/blob"})

    assert shared.structured_content["mime_type"] == "application/octet-stream"


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"volume": "orphan-data", "path": "missing.txt"}, "was not found"),
        ({"volume": "orphan-data", "path": "report"}, "not a regular file"),
        ({"volume": "no-such-volume", "path": "a.txt"}, "volume no-such-volume was not found"),
        ({"volume": "orphan-data", "path": "../cache-data/_data/a"}, "was not found"),
    ],
)
async def test_share_refuses_what_is_not_a_file_of_the_volume(base, fake, arguments, said):
    refused = await call(base, "share", arguments)

    assert refused.is_error and said in refused.content[0].text


async def test_a_path_cannot_leave_the_volume():
    assert inside("data", "../../etc/passwd") == "/data/_data/etc/passwd"
    assert inside("data", "/a/./b/../c") == "/data/_data/a/c"
    with pytest.raises(Conflict):
        inside("data", "..")


async def test_the_link_follows_the_public_scheme_of_a_proxy(base):
    shared = await call(
        base,
        "share",
        {"volume": "orphan-data", "path": "data.bin"},
        **{"X-Forwarded-Proto": "https"},
    )

    assert shared.structured_content["url"].startswith("https://127.0.0.1:")


async def test_an_unknown_or_expired_link_is_not_found(base, sharing):
    expired = await sharing.shares.add("orphan-data", "data.bin", "text/plain", -1)

    assert (await fetch(f"{base}/s/{expired.token}"))[0] == 404
    assert (await fetch(f"{base}/s/unknown"))[0] == 404
    await sharing.shares.sweep()
    async with sharing.shares.storage.execute("SELECT count(*) FROM docker_shares") as cursor:
        assert await cursor.fetchone() == (0,)


async def test_remove_volume_removes_its_links(base, fake):
    shared = await call(base, "share", {"volume": "orphan-data", "path": "data.bin"})
    other = await call(base, "share", {"volume": "cache-data", "path": "x"})
    assert other.is_error

    removed = await call(base, "remove_volume", {"name": "orphan-data"})

    assert not removed.is_error
    assert (await fetch(shared.structured_content["url"]))[0] == 404


async def test_prune_removes_the_links_of_removed_volumes(base, sharing):
    shared = await call(base, "share", {"volume": "orphan-data", "path": "data.bin"})

    await call(base, "prune", {"what": "volumes"})

    assert await sharing.shares.get(shared.structured_content["url"].rsplit("/", 1)[-1]) is None


async def test_a_volume_removed_outside_the_server_removes_its_links(base, sharing, fake, client):
    kept = await sharing.shares.add("cache-data", "a", "text/plain", 60)
    gone = await sharing.shares.add("orphan-data", "data.bin", "text/plain", 60)
    registry = Registry("docker", "0.1.0", hub=SqliteHub(sharing.shares.storage))

    watching = asyncio.ensure_future(relay(registry, client, sharing.shares))
    try:
        while await sharing.shares.get(gone.token):
            fake.live.put_nowait(
                {"Type": "volume", "Action": "destroy", "Actor": {"ID": "orphan-data"}}
            )
            await asyncio.sleep(0.05)
    finally:
        watching.cancel()
        await asyncio.gather(watching, return_exceptions=True)

    assert await sharing.shares.get(kept.token)


async def test_a_link_to_a_missing_volume_removes_itself(base, sharing, fake):
    shared = await call(base, "share", {"volume": "orphan-data", "path": "data.bin"})
    fake.volumes = [volume for volume in fake.volumes if volume["Name"] != "orphan-data"]
    del fake.volume_files["orphan-data"]

    assert (await fetch(shared.structured_content["url"]))[0] == 404
    assert await sharing.shares.get(shared.structured_content["url"].rsplit("/", 1)[-1]) is None


async def test_without_sharing_there_is_no_share_tool(registry):
    assert "share" not in registry.tools
    assert "remove_volume" in registry.tools


async def test_a_large_file_is_served_after_its_size_was_read(base, fake):
    """Each read closes its connection, so that a later read is not held."""
    large = bytes(range(256)) * 16384
    fake.volume_files["orphan-data"]["/large.bin"] = large

    shared = await call(base, "share", {"volume": "orphan-data", "path": "large.bin"})

    for _ in range(3):
        status, headers, body = await asyncio.wait_for(fetch(shared.structured_content["url"]), 10)
        assert (status, headers["Content-Length"], body == large) == (200, str(len(large)), True)


@pytest.mark.parametrize("revision", ["2026-07-28", "2025-03-26"])
async def test_the_configured_confirmation_asks_before_share(
    sharing, storage, client, fake, tmp_path, revision
):
    """`share = ask` in `[confirm]` asks through the standard confirmation of each revision."""
    fake.volume_files["orphan-data"] = {"/report/index.html": PAGE}
    config = tmp_path / "mcp.ini"
    config.write_text("[confirm]\nmode = never\nshare = ask\n")
    parser = Parser(config_files=[config])
    parser.parse_args([])
    registry = build(
        Registry(
            "docker",
            "0.1.0",
            hub=SqliteHub(storage, look_again=0.01),
            session_store=SqliteSessionStore(storage),
        ),
        client,
        parser.confirm.policy(),
        sharing=sharing,
    )
    app = Endpoint(registry).app("/mcp")
    sharing.setup(app)
    asked: list[str] = []
    replies = iter([elicit_decline(), elicit_accept({"confirmed": True})])

    async def answer(request):
        asked.append(request["params"]["message"])
        return next(replies)

    arguments = {"volume": "orphan-data", "path": "report/index.html"}
    adapter = AdapterSet.default().by_version[revision]
    async with TestServer(app) as server:
        async with Client(str(server.make_url("/mcp")), adapter, on_ask=answer) as caller:
            await caller.initialize()
            declined = await caller.call_tool("share", arguments)
            assert declined.is_error and "not run: decline" in declined.content[0].text
            assert fake.created == []
            shared = await caller.call_tool("share", arguments)
            assert not shared.is_error
        # The older revision has no structured result: the text holds the same JSON.
        found = shared.structured_content or json.loads(shared.content[0].text)
        status, _, body = await fetch(found["url"])

    assert asked == ["Run share for report/index.html?"] * 2
    assert (status, body) == (200, PAGE)


@pytest.mark.parametrize(
    ("publish", "expected"),
    [
        ("127.0.0.1", {"HostIp": "127.0.0.1", "HostPort": ""}),
        ("10.0.0.5:8081", {"HostIp": "10.0.0.5", "HostPort": "8081"}),
        ("::1", {"HostIp": "::1", "HostPort": ""}),
        ("[fd00::5]:8081", {"HostIp": "fd00::5", "HostPort": "8081"}),
    ],
)
async def test_the_publish_setting_is_a_docker_port_binding(publish, expected):
    assert binding(publish) == expected


@pytest.mark.parametrize("publish", ["", ":8081", "10.0.0.5:http", "10.0.0.5:0", "[::1]:99999"])
async def test_a_wrong_publish_setting_is_refused(publish):
    with pytest.raises(ValueError, match="ADDRESS"):
        binding(publish)


async def test_the_upstream_setting_replaces_the_published_address(sharing, client, fake):
    """A remote Docker host publishes on its own address; the server uses the upstream URL."""
    fake.volume_files["orphan-data"] = {"/data.bin": b"\0\1\2"}
    reachable = fake.published_port
    fake.published_port = 1
    reader = VolumeReader(
        client, "nginx:alpine", publish="10.0.0.5:8081", upstream=f"http://127.0.0.1:{reachable}"
    )
    try:
        assert await reader.size("orphan-data", "data.bin") == 3
    finally:
        await reader.close()

    [made] = fake.created
    assert made["config"]["HostConfig"]["PortBindings"] == {
        "8080/tcp": [{"HostIp": "10.0.0.5", "HostPort": "8081"}]
    }


async def test_a_start_reports_nginx_that_does_not_answer(sharing, fake, caplog):
    fake.published_port = 1
    sharing.reader.retry_delay = 0

    await sharing.start()

    assert "share is not ready" in caplog.text
    assert "--share-publish and --share-upstream" in caplog.text


async def test_a_start_is_silent_when_nginx_answers(sharing, caplog):
    await sharing.start()

    assert "share is not ready" not in caplog.text
