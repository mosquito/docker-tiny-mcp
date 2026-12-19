"""Docker events relayed through the hub to subscribed MCP clients."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp_tiny_mcp import Client
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.storage.hub import NOTIFICATIONS, topic
from fake_exchange import FakeExchange

from docker_tiny_mcp.consent import Policy
from docker_tiny_mcp.events import announce_tools, relay
from docker_tiny_mcp.models import RemoveRequest
from docker_tiny_mcp.tools import remove

pytestmark = pytest.mark.asyncio

EVERY_REVISION = AdapterSet.default().adapters


async def first_change(stream):
    async for change in stream:
        return change
    return None


async def nudge_until(fake, heard) -> None:
    """Keep the daemon emitting; the subscriber may not be open for the first one."""
    while not heard.done():
        fake.live.put_nowait({"Type": "container", "Action": "start", "Actor": {"ID": "cafe"}})
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("adapter", EVERY_REVISION, ids=lambda a: a.version)
async def test_a_daemon_event_reaches_a_subscriber(url, registry, client, fake, adapter):
    """Let the relay publish the daemon event through the production notification path."""
    async with Client(url, adapter) as subscriber:
        await subscriber.initialize()
        stream = subscriber.listen(resources=["docker://containers"])
        heard = asyncio.ensure_future(first_change(stream))

        watching = asyncio.ensure_future(relay(registry, client))
        nudging = asyncio.ensure_future(nudge_until(fake, heard))
        try:
            change = await asyncio.wait_for(asyncio.shield(heard), 5)
        finally:
            for task in (watching, nudging):
                task.cancel()
            await asyncio.gather(watching, nudging, return_exceptions=True)
            await stream.aclose()

    assert change["method"] == "notifications/resources/updated"
    assert change["params"]["uri"] == "docker://containers"


async def test_a_start_tells_a_subscriber_to_read_the_tools_again(url, registry):
    async def announce_until(heard) -> None:
        # The subscriber may not be open for the first notification.
        while not heard.done():
            await announce_tools(registry)
            await asyncio.sleep(0.05)

    async with Client(url, EVERY_REVISION[-1]) as subscriber:
        await subscriber.initialize()
        stream = subscriber.listen(tools_changed=True)
        heard = asyncio.ensure_future(first_change(stream))
        announcing = asyncio.ensure_future(announce_until(heard))
        try:
            change = await asyncio.wait_for(asyncio.shield(heard), 5)
        finally:
            announcing.cancel()
            await asyncio.gather(announcing, return_exceptions=True)
            await stream.aclose()

    assert change["method"] == "notifications/tools/list_changed"


async def test_the_relay_names_the_container_that_changed(registry, client):
    where = topic(NOTIFICATIONS)
    changes = await registry.hub.subscribe(where)

    async def collect_uris() -> set[str]:
        # The relay publishes each URI separately; one poll may return only one.
        uris: set[str] = set()
        while len(uris) < 2:
            uris.update(event.message["params"]["uri"] for event in await changes.poll())
        return uris

    watching = asyncio.ensure_future(relay(registry, client))
    try:
        uris = await asyncio.wait_for(collect_uris(), 5)
    finally:
        watching.cancel()
        await asyncio.gather(watching, return_exceptions=True)

    assert "docker://containers" in uris
    assert "docker://containers/333333333333" in uris


async def test_a_change_this_server_made_is_announced_too(client):
    ex = FakeExchange(answers={"confirm": {"confirmed": True}})
    await remove(RemoveRequest(container="worker"), client, ex, Policy())

    published = [message["params"]["uri"] for _, message in ex.registry.hub.published]
    assert published == ["docker://containers"]
