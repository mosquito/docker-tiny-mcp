"""Mutating tools and confirmation delivery across protocol revisions."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp_tiny_mcp import (
    Client,
    ClientError,
    elicit_accept,
    elicit_cancel,
    elicit_decline,
)
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from fake_docker import WORKER

pytestmark = pytest.mark.asyncio

EVERY_REVISION = AdapterSet.default().adapters
MODERN = AdapterSet.default().by_version["2026-07-28"]


def agreeing(seen: list[str] | None = None):
    async def answer(request):
        if seen is not None:
            seen.append(request["params"]["message"])
        return elicit_accept({"confirmed": True})

    return answer


async def test_a_container_is_started_and_stopped(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        started = await client.call_tool("start", {"container": "worker"})
        stopped = await client.call_tool("stop", {"container": "cache", "seconds": 1})

    assert started.structured_content["state"] == "running"
    assert stopped.structured_content["state"] == "exited"
    assert fake.started == ["3333333333334444444444"]
    assert fake.stopped == ["1111111111112222222222"]


async def test_restarting_reports_the_state_it_ended_in(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("restart", {"container": "cache"})

    assert result.structured_content == {
        "container": "cache",
        "action": "restart",
        "state": "running",
        "exit_code": None,
        "health": "healthy",
        "note": None,
    }


async def test_commit_excludes_competing_tag_writes_and_container_starts(url, fake):
    args = {"container": "worker", "image": "project-env:v1", "description": "Build tools"}
    fake.commit_ready.clear()
    async with Client(url, MODERN) as first, Client(url, MODERN) as second:
        await first.initialize()
        await second.initialize()
        pending = asyncio.create_task(first.call_tool("commit", args))
        try:
            await asyncio.wait_for(fake.commit_started.wait(), timeout=5)
            other = await second.call_tool("commit", args)
            start = await second.call_tool("start", {"container": "333333"})
            assert other.is_error and "in progress for image tag" in other.content[0].text
            assert start.is_error and "in progress for container" in start.content[0].text
        finally:
            fake.commit_ready.set()
            committed = await pending

    assert not committed.is_error
    assert len(fake.committed) == 1
    assert not fake.started


async def test_commit_overwrite_asks_before_replacing_a_tag(url, fake):
    async def deny(request):
        return elicit_decline()

    args = {"container": "worker", "image": "project-env:v1", "description": "Build tools"}
    async with Client(url, MODERN, on_ask=deny) as client:
        await client.initialize()
        committed = await client.call_tool("commit", args)
        refused = await client.call_tool("commit", {**args, "overwrite": True})

    assert not committed.is_error
    assert refused.is_error and "decline" in refused.content[0].text
    assert len(fake.committed) == 1


async def test_commit_rechecks_state_after_a_legacy_confirmation(url, fake):
    async def allow_after_start(request):
        fake.containers[WORKER]["State"] = "running"
        return elicit_accept({"confirmed": True})

    args = {
        "container": "worker",
        "image": "project-env:v1",
        "description": "Build tools",
        "overwrite": True,
    }
    legacy = AdapterSet.default().by_version["2025-11-25"]
    async with Client(url, legacy, on_ask=allow_after_start) as client:
        await client.initialize()
        refused = await client.call_tool("commit", args)

    assert refused.is_error and "Run stop" in refused.content[0].text
    assert not fake.committed


@pytest.mark.parametrize("adapter", EVERY_REVISION, ids=lambda a: a.version)
async def test_removing_asks_first_on_every_revision(url, fake, adapter):
    """Exercise MRTR, pushed elicitation, and tool-argument confirmations."""
    asked: list[str] = []
    async with Client(url, adapter, on_ask=agreeing(asked)) as client:
        await client.initialize()
        result = await client.call_tool("remove", {"container": "worker"})

    assert len(asked) == 1
    assert "cannot be undone" in asked[0]
    assert result.content[0].text == "removed worker"
    assert fake.removed == ["3333333333334444444444"]


@pytest.mark.parametrize(
    "reply,expected",
    [(elicit_decline(), "decline"), (elicit_cancel(), "cancel")],
    ids=["declined", "cancelled"],
)
async def test_a_refusal_removes_nothing(url, fake, reply, expected):
    async def answer(request):
        return reply

    async with Client(url, MODERN, on_ask=answer) as client:
        await client.initialize()
        result = await client.call_tool("remove", {"container": "worker"})

    assert result.content[0].text == f"not removed: {expected}"
    assert fake.removed == []


async def test_remove_volume_asks_and_preserves_volumes_in_use(url, fake):
    async def deny(request):
        return elicit_decline()

    async with Client(url, MODERN, on_ask=deny) as client:
        await client.initialize()
        declined = await client.call_tool("remove_volume", {"name": "orphan-data"})
    assert declined.content[0].text == "not removed: decline"
    assert {volume["Name"] for volume in fake.volumes} == {"cache-data", "orphan-data"}

    asked: list[str] = []
    async with Client(url, MODERN, on_ask=agreeing(asked)) as client:
        await client.initialize()
        in_use = await client.call_tool("remove_volume", {"name": "cache-data"})
        removed = await client.call_tool("remove_volume", {"name": "orphan-data"})
        missing = await client.call_tool("remove_volume", {"name": "orphan-data"})

    assert in_use.is_error and "volume is in use" in in_use.content[0].text
    assert not removed.is_error and removed.content[0].text == "removed orphan-data"
    assert missing.is_error and "was not found" in missing.content[0].text
    assert "orphan-data" in asked[1]
    assert {volume["Name"] for volume in fake.volumes} == {"cache-data"}


async def test_saying_no_inside_an_accepted_form_removes_nothing(url, fake):
    """An accepted form with confirmed=false is still a refusal."""

    async def answer(request):
        return elicit_accept({"confirmed": False})

    async with Client(url, MODERN, on_ask=answer) as client:
        await client.initialize()
        result = await client.call_tool("remove", {"container": "worker"})

    assert "not removed" in result.content[0].text
    assert fake.removed == []


async def test_a_client_that_cannot_be_asked_removes_nothing(url, fake):
    """No on_ask means pushed questions cannot be answered."""
    legacy = AdapterSet.default().by_version["2025-11-25"]
    async with Client(url, legacy) as client:
        await client.initialize()
        with pytest.raises(ClientError, match="did not declare the elicitation capability"):
            await client.call_tool("remove", {"container": "worker"})

    assert fake.removed == []


async def test_a_reading_command_runs_without_interrupting_anybody(url, fake):
    asked: list[str] = []
    async with Client(url, MODERN, on_ask=agreeing(asked)) as client:
        await client.initialize()
        result = await client.call_tool("exec", {"container": "cache", "command": ["ls", "/"]})

    assert asked == []
    assert result.is_error is False, result.content[0].text
    reported = result.structured_content
    assert reported["exit_code"] == 0
    assert "boot" in reported["stdout"]
    assert [entry["Cmd"] for entry in fake.executed] == [["ls", "/"]]


async def test_a_command_that_could_change_something_asks_first(url, fake):
    asked: list[str] = []
    async with Client(url, MODERN, on_ask=agreeing(asked)) as client:
        await client.initialize()
        result = await client.call_tool(
            "exec", {"container": "cache", "command": ["sh", "-c", "echo hi"]}
        )

    assert "Run `sh -c echo hi` inside cache?" in asked[0]
    assert result.is_error is False, result.content[0].text


async def test_a_refused_command_does_not_run(url, fake):
    async def answer(request):
        return elicit_decline()

    async with Client(url, MODERN, on_ask=answer) as client:
        await client.initialize()
        result = await client.call_tool(
            "exec", {"container": "cache", "command": ["rm", "-rf", "/"]}
        )

    assert result.structured_content["exit_code"] == -1
    assert fake.executed == []


@pytest.mark.parametrize("adapter", EVERY_REVISION, ids=lambda a: a.version)
async def test_a_permission_is_remembered_on_every_revision(url, fake, adapter):
    """Grants must survive separate requests, including revisions without protocol sessions."""
    asked: list[str] = []

    async def answer(request):
        asked.append(request["params"]["message"])
        return elicit_accept({"confirmed": True, "remember": "any"})

    async with Client(url, adapter, on_ask=answer) as client:
        await client.initialize()
        await client.call_tool("remove_image", {"image": "postgres:16"})
        await client.call_tool("remove_image", {"image": "redis:7"})

    assert len(asked) == 1, "the second removal asked again"
    assert fake.removed_images == ["postgres:16", "redis:7"]


async def test_the_choice_is_offered_only_where_it_can_be_kept(url, fake):
    schemas: list[dict] = []

    async def answer(request):
        schemas.append(request["params"]["requestedSchema"])
        return elicit_accept({"confirmed": True})

    async with Client(url, MODERN, on_ask=answer) as client:
        await client.initialize()
        await client.call_tool("remove", {"container": "worker"})

    assert "remember" in schemas[0]["properties"]


async def test_a_file_is_read_and_written_through_the_server(url, fake):
    uri = "docker://containers/worker/files/app/settings.ini"
    async with Client(url, MODERN, on_ask=agreeing()) as client:
        await client.initialize()
        before = await client.read_resource(uri)
        await client.call_tool(
            "write",
            {
                "container": "worker",
                "path": "/app/settings.ini",
                "content": "[queue]\nname = jobs\n",
            },
        )
        after = await client.read_resource(uri)

    assert "name = missing" in before.contents[0].text
    assert "name = jobs" in after.contents[0].text


async def test_creating_a_container_is_one_call(url, fake):
    async with Client(url, MODERN, on_ask=agreeing()) as client:
        await client.initialize()
        result = await client.call_tool(
            "create", {"image": "redis:7", "name": "fresh", "ports": ["8080:6379"]}
        )

    assert result.is_error is False, result.content[0].text
    assert result.structured_content["name"] == "fresh"
    assert result.structured_content["state"] == "running"
    assert fake.created[0]["name"] == "fresh"


async def test_pulling_reports_progress_as_it_goes(url, fake):
    progress = []
    messages = []

    async def note(frame):
        if frame.get("method") == "notifications/progress":
            progress.append(frame["params"]["progress"])
        if frame.get("method") == "notifications/message":
            messages.append(frame["params"]["data"])

    async with Client(url, MODERN, log_level="info", on_notification=note) as client:
        await client.initialize()
        result = await client.call_tool("pull", {"image": "redis:7-alpine"})

    assert fake.pulled == ["redis:7-alpine"]
    assert result.content[0].text == "pulled redis:7-alpine (3 layers)"
    assert progress, "a pull that says nothing looks like a hang"
    assert progress == sorted(progress), "progress must not go backwards"
    assert messages[0].startswith("pulling")
    assert messages[-1].startswith("pulled")
