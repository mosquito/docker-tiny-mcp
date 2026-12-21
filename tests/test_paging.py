"""Paged tools: one page for each call, and a cursor that keeps no state on the server."""

from __future__ import annotations

import pytest
from aiohttp_tiny_mcp import AdapterSet, Client

from docker_tiny_mcp import paging, tools
from docker_tiny_mcp.models import (
    ContainerFilter,
    EventFilter,
    ImageFilter,
    LogRequest,
    NameFilter,
)
from docker_tiny_mcp.paging import BadCursor
from tests.fake_docker import CACHE, container, stamp

MODERN = AdapterSet.default().by_version["2026-07-28"]
PAGED = ["containers", "images", "networks", "volumes", "events", "logs"]


async def every(call, request, cursor=None):
    """Read all pages of a tool from a cursor. Return the pages."""
    pages = []
    while True:
        page = await call(request.model_copy(update={"cursor": cursor}))
        pages.append(page.items)
        assert page.next_cursor != cursor or cursor is None, "the cursor did not move"
        cursor = page.next_cursor
        if cursor is None:
            return pages


def lines_of(fake, count: int) -> list[str]:
    """Write a log of alternate stdout and stderr lines. Return the texts in order."""
    fake.logs[CACHE] = [
        (stamp(second), "stdout" if second % 2 else "stderr", f"line {second}")
        for second in range(1, count + 1)
    ]
    return [f"line {second}" for second in range(1, count + 1)]


def text(line: str) -> str:
    return line.split(" ", 2)[-1]


async def test_the_server_declares_the_paged_tools(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        found = {tool.name: tool for tool in await client.list_tools()}
    for name in PAGED:
        assert "nextCursor" in found[name].description, name
        assert "cursor" in found[name].input_schema["properties"], name
        assert {"items", "nextCursor"} <= found[name].output_schema["properties"].keys(), name
    assert "nextCursor" not in found["stats"].description


async def test_a_client_reads_all_pages_of_a_tool(url, fake):
    lines_of(fake, 7)
    async with Client(url, MODERN) as client:
        await client.initialize()
        first = await client.call_tool("logs", {"container": "cache", "lines": 3})
        assert len(first.structured_content["items"]) == 3
        assert first.structured_content["nextCursor"]
        read = [line async for line in client.iter_tool("logs", {"container": "cache", "lines": 3})]
    assert [text(line) for line in read] == [f"line {second}" for second in range(7, 0, -1)]


@pytest.mark.parametrize("limit", [1, 2, 3, 100])
async def test_containers_are_listed_page_by_page(client, fake, limit):
    for index in range(5):
        fake.containers[f"{index}" * 22] = container(f"{index}" * 22, f"extra-{index}")
    whole = (await tools.containers(ContainerFilter(all=True, limit=500), client)).items
    pages = await every(
        lambda request: tools.containers(request, client), ContainerFilter(all=True, limit=limit)
    )
    assert [item for page in pages for item in page] == whole
    assert len(whole) == 7
    assert all(len(page) <= limit for page in pages)


async def test_a_container_removed_between_pages_hides_no_other_container(client, fake):
    for index in range(4):
        fake.containers[f"{index}" * 22] = container(f"{index}" * 22, f"extra-{index}")
    request = ContainerFilter(all=True, limit=2)
    first = await tools.containers(request, client)
    gone = first.items[0].name
    del fake.containers[fake.find(gone)]
    rest = await every(
        lambda request: tools.containers(request, client), request, cursor=first.next_cursor
    )
    names = [item.name for item in first.items] + [item.name for page in rest for item in page]
    assert len(names) == len(set(names)) == 6


@pytest.mark.parametrize(
    "tool, request_",
    [(tools.images, ImageFilter(limit=1)), (tools.volumes, NameFilter(limit=1))],
)
async def test_lists_are_read_one_row_for_each_page(client, tool, request_):
    whole = (await tool(request_.model_copy(update={"limit": 100}), client)).items
    pages = await every(lambda request: tool(request, client), request_)
    assert [item for page in pages for item in page] == whole
    assert len(pages) == len(whole) == 2


async def test_networks_are_listed_by_name(client):
    pages = await every(lambda request: tools.networks(request, client), NameFilter(limit=1))
    assert [item.name for page in pages for item in page] == ["bridge", "shop_default"]


@pytest.mark.parametrize("lines", [1, 2, 3, 7, 50])
@pytest.mark.parametrize("reverse", [True, False])
async def test_a_log_is_read_page_by_page_in_each_direction(client, fake, lines, reverse):
    written = lines_of(fake, 7)
    request = LogRequest(container="cache", lines=lines, reverse=reverse)
    pages = await every(lambda request: tools.logs(request, client), request)
    assert [text(line) for page in pages for line in page] == written[:: -1 if reverse else 1]
    assert all(len(page) <= lines for page in pages)


@pytest.mark.parametrize("reverse", [True, False])
async def test_lines_with_the_same_time_are_not_repeated_or_lost(client, fake, reverse):
    fake.logs[CACHE] = [(stamp(1), "stdout", "before")]
    fake.logs[CACHE] += [(stamp(2), "stdout", f"same {index}") for index in range(5)]
    fake.logs[CACHE] += [(stamp(3), "stdout", "after")]
    expected = ["before", *(f"same {index}" for index in range(5)), "after"]
    request = LogRequest(container="cache", lines=2, reverse=reverse, stream="stdout")
    pages = await every(lambda request: tools.logs(request, client), request)
    assert [line.split(" ", 1)[1] for page in pages for line in page] == (
        expected[:: -1 if reverse else 1]
    )


@pytest.mark.parametrize("reverse", [True, False])
async def test_one_stream_is_read_page_by_page(client, fake, reverse):
    lines_of(fake, 9)
    expected = [f"line {second}" for second in (2, 4, 6, 8)]
    request = LogRequest(container="cache", lines=3, stream="stderr", reverse=reverse)
    pages = await every(lambda request: tools.logs(request, client), request)
    assert [line.split(" ", 1)[1] for page in pages for line in page] == (
        expected[:: -1 if reverse else 1]
    )


async def test_a_page_can_be_empty_and_have_a_continuation(client, fake, monkeypatch):
    lines_of(fake, 9)
    monkeypatch.setitem(tools.logs.__globals__, "MOST_SCANNED", 3)
    request = LogRequest(container="cache", contains="line 1")
    first = await tools.logs(request, client)
    assert first.items == [] and first.next_cursor, "the newest three lines hold no match"
    pages = await every(lambda request: tools.logs(request, client), request)
    assert [text(line) for page in pages for line in page] == ["line 1"]


@pytest.mark.parametrize("lines", [1, 2, 3, 5])
@pytest.mark.parametrize("reverse", [True, False])
async def test_a_line_stored_out_of_time_order_is_not_lost(client, fake, lines, reverse):
    """The daemon stores a stderr line after a stdout line that has a later time."""
    fake.logs[CACHE] = [
        (f"2026-09-13T10:00:00.{second:03d}000000Z", "out" if second % 2 else "stderr", "")
        for second in range(1, 10)
    ]
    fake.logs[CACHE] = [
        (at, "stdout" if stream == "out" else stream, f"line {index}")
        for index, (at, stream, _) in enumerate(fake.logs[CACHE], 1)
    ]
    held = fake.logs[CACHE]
    held[1], held[2] = held[2], held[1]
    request = LogRequest(container="cache", lines=lines, reverse=reverse)
    pages = await every(lambda request: tools.logs(request, client), request)
    expected = [f"line {second}" for second in range(1, 10)]
    assert [text(line) for page in pages for line in page] == expected[:: -1 if reverse else 1]


@pytest.mark.parametrize("reverse", [True, False])
async def test_since_bounds_each_page(client, fake, reverse):
    lines_of(fake, 8)
    request = LogRequest(container="cache", lines=2, since=stamp(4), reverse=reverse)
    pages = await every(lambda request: tools.logs(request, client), request)
    expected = [f"line {second}" for second in (5, 6, 7, 8)]
    assert [text(line) for page in pages for line in page] == expected[:: -1 if reverse else 1]


async def test_a_line_written_between_pages_does_not_move_the_older_pages(client, fake):
    lines_of(fake, 6)
    request = LogRequest(container="cache", lines=2)
    first = await tools.logs(request, client)
    fake.logs[CACHE].append((stamp(30), "stdout", "late"))
    rest = await every(
        lambda request: tools.logs(request, client), request, cursor=first.next_cursor
    )
    assert [text(line) for page in rest for line in page] == [
        f"line {second}" for second in (4, 3, 2, 1)
    ]


@pytest.mark.parametrize("reverse", [True, False])
async def test_events_are_read_page_by_page(client, fake, reverse):
    moment = fake.events[-1]["time"]
    for index in range(5):
        # Two events can have the same time.
        fake.events.append(
            {
                "Type": "container",
                "Action": f"exec_start: {index}",
                "time": moment + index // 2,
                "Actor": {"ID": CACHE, "Attributes": {"name": "cache"}},
            }
        )
    whole = (await tools.events(EventFilter(reverse=reverse), client)).items
    assert len(whole) == 7
    pages = await every(
        lambda request: tools.events(request, client), EventFilter(limit=2, reverse=reverse)
    )
    assert [item for page in pages for item in page] == whole
    assert (whole[0].action == "exec_start: 4") is reverse


@pytest.mark.parametrize("cursor", ["not a cursor", paging.encode({"a": 1}), paging.encode("x")])
async def test_a_wrong_cursor_is_refused(client, cursor):
    with pytest.raises(BadCursor):
        await tools.containers(ContainerFilter(all=True, cursor=cursor), client)
    with pytest.raises(BadCursor):
        await tools.logs(LogRequest(container="cache", cursor=cursor), client)
    with pytest.raises(BadCursor):
        await tools.events(EventFilter(cursor=cursor), client)


async def test_a_wrong_cursor_is_a_tool_error(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("volumes", {"cursor": "!!"})
    assert result.is_error
    assert "cursor is not valid" in result.content[0].text
