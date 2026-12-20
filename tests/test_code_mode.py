"""Code Mode: one Python program that combines Docker tool calls."""

from __future__ import annotations

import json

import pytest
from aiohttp import web
from aiohttp_tiny_mcp import Client, Endpoint, Registry, elicit_accept, elicit_decline
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore
from aiohttp_tiny_mcp.testing import connect

from docker_tiny_mcp.__main__ import Parser, assemble, console_for
from docker_tiny_mcp.consent import Policy
from docker_tiny_mcp.runs import Runs
from docker_tiny_mcp.server import CODE_MODE_INSTRUCTIONS, build

pytest.importorskip("pydantic_monty", reason="Code Mode needs Python 3.11 or later")

COMBINE = """
import asyncio
import resources
import tools

volumes, containers, info = await asyncio.gather(
    tools.volumes(), tools.containers(all=True), resources.read("docker://info")
)
{
    "unused": [row["name"] for row in volumes["volumes"] if not row["used_by"]],
    "containers": containers["total"],
    "info": info["contents"][0]["uri"],
}
"""

REMOVE = """
import tools

try:
    result = await tools.remove(container="cache")
except ToolError as error:
    result = "refused: " + str(error)
result
"""

REMOVE_TWO = """
import asyncio
import tools

await asyncio.gather(tools.remove(container="cache"), tools.remove(container="worker"))
"""


def registry_with(storage, client, policy: Policy) -> Registry:
    return build(
        Registry(
            "docker",
            "0.1.0",
            hub=SqliteHub(storage, look_again=0.01),
            session_store=SqliteSessionStore(storage),
        ),
        client,
        policy,
        code_mode=True,
    )


async def test_a_program_combines_tools_and_resources(storage, client):
    registry = registry_with(storage, client, Policy())
    assert registry.instructions.endswith(CODE_MODE_INSTRUCTIONS)
    async with connect(registry) as caller:
        names = {tool.name for tool in await caller.list_tools()}
        assert {"code_mode", "containers", "remove"} <= names
        result = await caller.call_tool("code_mode", {"code": COMBINE})
    assert not result.is_error
    assert result.structured_content == {
        "unused": ["orphan-data"],
        "containers": 2,
        "info": "docker://info",
    }


async def test_a_tool_that_asks_runs_inside_a_program_after_a_yes(storage, client, fake):
    asked = []

    async def answer(request):
        asked.append(request["params"]["message"])
        return elicit_accept({"confirmed": True})

    async with connect(registry_with(storage, client, Policy()), on_ask=answer) as caller:
        result = await caller.call_tool("code_mode", {"code": REMOVE})
    assert result.structured_content == "removed cache"
    assert asked == ["Remove container cache? This cannot be undone."]
    assert len(fake.removed) == 1


async def test_a_refusal_inside_a_program_stops_only_that_call(storage, client, fake):
    asked = []

    async def answer(request):
        asked.append(request["params"]["message"])
        # Refuse the second container only.
        return elicit_decline() if len(asked) == 2 else elicit_accept({"confirmed": True})

    async with connect(registry_with(storage, client, Policy()), on_ask=answer) as caller:
        result = await caller.call_tool("code_mode", {"code": REMOVE_TWO})
    assert result.structured_content == ["removed cache", "not removed: decline"]
    assert len(asked) == 2 and len(fake.removed) == 1


async def test_a_client_that_cannot_answer_gets_the_question(storage, client, fake):
    async with connect(registry_with(storage, client, Policy())) as caller:
        result = await caller.call_tool("code_mode", {"code": REMOVE})
    assert result["resultType"] == "input_required"
    [request] = result["inputRequests"].values()
    assert request["params"]["message"] == "Remove container cache? This cannot be undone."
    assert fake.removed == []


async def test_a_tool_that_does_not_ask_runs_inside_a_program(storage, client, fake):
    async with connect(registry_with(storage, client, Policy("never"))) as caller:
        result = await caller.call_tool("code_mode", {"code": REMOVE})
    assert result.structured_content == "removed cache"
    assert len(fake.removed) == 1


async def test_the_console_offers_code_mode_only_when_the_server_has_it(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    for extra, offered in (([], True), (["--no-code-mode"], False)):
        parser = Parser().parse_args(arguments + extra)
        registry, storage, docker, _ = assemble(parser)
        try:
            options = json.loads(
                console_for(parser, registry).substitutions("/console")["ENDPOINT_OPTIONS"]
            )
            assert ("tools" in options["properties"]) is offered
            assert ("code" in options["properties"]["resources"]["enum"]) is offered
        finally:
            await registry.aclose()
            await docker.close()
            await storage.close()


async def test_a_program_runs_a_task_and_reads_its_result_and_output(storage, client, fake):
    registry = registry_with(storage, client, Policy())
    start = 'import tools\nawait tools.run(image="redis:7", name="job", command=["make"])'
    finish = """
import tools

result = await tools.mcp_task_get(task_id=TASK, wait=5)
output = await tools.logs(container=result["container"])
{"exit_code": result["exit_code"], "lines": output["lines"]}
"""
    async with connect(registry) as caller:
        started = await caller.call_tool("code_mode", {"code": start})
        assert not started.is_error, started.content[0].text
        task_id = started.structured_content["taskId"]
        fake.logs[fake.find("job")] = [("2026-09-01T10:00:01Z", "stdout", "done")]
        fake.finish("job", 2)
        await registry.providers[Runs].value.sweep()
        code = finish.replace("TASK", repr(task_id))
        result = await caller.call_tool("code_mode", {"code": code})
    await registry.aclose()

    assert not result.is_error, result.content[0].text
    assert result.structured_content == {"exit_code": 2, "lines": ["2026-09-01T10:00:01Z out done"]}


async def test_the_default_registry_has_no_code_mode(registry):
    assert "code_mode" not in registry.tools
    assert registry.code_mode is None


async def test_no_code_mode_turns_the_tool_off(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    for extra, offered in (([], True), (["--stdio"], True), (["--no-code-mode"], False)):
        registry, storage, docker, _ = assemble(Parser().parse_args(arguments + extra))
        try:
            assert ("code_mode" in registry.tools) is offered
            assert "containers" in registry.tools
        finally:
            await registry.aclose()
            await docker.close()
            await storage.close()


async def test_a_client_selects_native_tools_or_code_mode(storage, client):
    runner = web.AppRunner(Endpoint(registry_with(storage, client, Policy())).app("/mcp"))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    adapter = AdapterSet.default().by_version["2026-07-28"]
    try:
        seen = {}
        for mode in ("native", "code"):
            async with Client(f"http://{host}:{port}/mcp?tools={mode}", adapter) as caller:
                await caller.initialize()
                seen[mode] = {tool.name for tool in await caller.list_tools()}
    finally:
        await runner.cleanup()
    assert "code_mode" not in seen["native"] and "containers" in seen["native"]
    assert seen["code"] == {"code_mode"}


async def test_the_program_timeout_follows_the_settings(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    for extra, seconds in (([], 300.0), (["--code-mode-timeout", "45.5"], 45.5)):
        registry, storage, docker, _ = assemble(Parser().parse_args(arguments + extra))
        try:
            assert registry.code_mode.timeout == seconds
            async with connect(registry) as caller:
                result = await caller.call_tool(
                    "code_mode", {"code": 'import sandbox\nsandbox.budget()["timeout"]'}
                )
            assert result.structured_content == seconds
        finally:
            await registry.aclose()
            await docker.close()
            await storage.close()
    with pytest.raises(SystemExit, match="--code-mode-timeout"):
        assemble(Parser().parse_args(arguments + ["--code-mode-timeout", "0"]))


async def test_a_program_that_runs_past_the_timeout_fails(storage, client, fake):
    registry = build(
        Registry(
            "docker",
            "0.1.0",
            hub=SqliteHub(storage, look_again=0.01),
            session_store=SqliteSessionStore(storage),
        ),
        client,
        Policy("never"),
        code_mode=True,
        code_mode_timeout=0.5,
    )
    program = 'import tools\nawait tools.wait(container="worker", state="running", seconds=5)'
    async with connect(registry) as caller:
        result = await caller.call_tool("code_mode", {"code": program})
    assert result.is_error and "timed out" in result.content[0].text


async def test_the_call_limit_follows_the_settings(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    # Three calls: one to `sandbox.budget` and two to `tools.volumes`.
    program = """
import sandbox
import tools

limit = sandbox.budget()["max_calls"]
await tools.volumes()
await tools.volumes()
limit
"""
    for extra, limit, passes in (([], 10_000, True), (["--code-mode-max-calls", "2"], 2, False)):
        registry, storage, docker, _ = assemble(Parser().parse_args(arguments + extra))
        try:
            async with connect(registry) as caller:
                result = await caller.call_tool("code_mode", {"code": program})
            if passes:
                assert result.structured_content == limit
            else:
                assert result.is_error and "call limit" in result.content[0].text
        finally:
            await registry.aclose()
            await docker.close()
            await storage.close()
    with pytest.raises(SystemExit, match="--code-mode-max-calls"):
        assemble(Parser().parse_args(arguments + ["--code-mode-max-calls", "0"]))


async def test_a_program_makes_more_calls_than_the_library_default(storage, client):
    program = """
import asyncio
import tools

rows = await asyncio.gather(*[tools.volumes() for _ in range(600)])
len(rows)
"""
    async with connect(registry_with(storage, client, Policy())) as caller:
        result = await caller.call_tool("code_mode", {"code": program})
    assert result.structured_content == 600
