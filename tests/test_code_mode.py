"""Code Mode: one Python program that combines Docker tool calls."""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp_tiny_mcp import Client, Endpoint, Registry, elicit_accept, elicit_decline
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore
from aiohttp_tiny_mcp.testing import connect

import docker_tiny_mcp
from docker_tiny_mcp.__main__ import Parser, assemble, console_for
from docker_tiny_mcp.consent import Policy
from docker_tiny_mcp.runs import Runs
from docker_tiny_mcp.server import CODE_MODE_INSTRUCTIONS, build

pytest.importorskip("pydantic_monty", reason="Code Mode needs Python 3.11 or later")

COMBINE = """
import asyncio
import resources
import tools

volumes = await tools.volumes()
containers = await tools.containers(all=True)
volumes, containers, info = await asyncio.gather(
    volumes.fetch_all(), containers.fetch_all(), resources.read("docker://info")
)
{
    "unused": [row["name"] for row in volumes if not row["used_by"]],
    "containers": len(containers),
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


START = """
import tools

job = await tools.run(image="redis:7", name="job", command=["make"])
state = await tools.mcp_task_get(task_id=job.id, state=True)
{"id": job.id, "status": state["status"], "message": state["statusMessage"]}
"""


async def test_a_program_gets_a_job_and_a_later_program_waits_for_it(storage, client, fake):
    registry = registry_with(storage, client, Policy())
    finish = """
import tools
from tasks import Job

result = await Job(id=TASK).wait()
output = await tools.logs(container=result["container"])
{"exit_code": result["exit_code"], "lines": await output.next()}
"""
    async with connect(registry) as caller:
        started = await caller.call_tool("code_mode", {"code": START})
        assert not started.is_error, started.content[0].text
        identity = fake.find("job")
        # The task state gives the container name before the command ends.
        assert started.structured_content["status"] == "working"
        assert started.structured_content["message"] == Runs.message("job", identity[:12])
        fake.logs[identity] = [("2026-09-01T10:00:01Z", "stdout", "done")]
        fake.finish("job", 2)
        await registry.providers[Runs].value.sweep()
        code = finish.replace("TASK", repr(started.structured_content["id"]))
        result = await caller.call_tool("code_mode", {"code": code})
    await registry.aclose()

    assert not result.is_error, result.content[0].text
    assert result.structured_content == {"exit_code": 2, "lines": ["2026-09-01T10:00:01Z out done"]}


async def test_a_program_cancels_a_job_and_the_container_stops(storage, client, fake):
    registry = registry_with(storage, client, Policy())
    cancel = "from tasks import Job\nawait Job(id=TASK).cancel()"
    async with connect(registry) as caller:
        started = await caller.call_tool("code_mode", {"code": START})
        assert not started.is_error, started.content[0].text
        code = cancel.replace("TASK", repr(started.structured_content["id"]))
        cancelled = await caller.call_tool("code_mode", {"code": code})
        await registry.providers[Runs].value.sweep()
    await registry.aclose()

    assert not cancelled.is_error, cancelled.content[0].text
    assert fake.stopped == [fake.find("job")]


async def test_the_programs_of_the_sandbox_skill_run(storage, client, fake):
    skill = Path(docker_tiny_mcp.__file__).parent / "skills" / "sandbox" / "SKILL.md"
    section = skill.read_text().split("## Run a long command")[1].split("\n## ")[0]
    start, later = re.findall(r"```python\n(.*?)\n```", section, flags=re.DOTALL)
    registry = registry_with(storage, client, Policy())
    async with connect(registry) as caller:
        started = await caller.call_tool(
            "code_mode", {"code": start.replace("BUILD_IMAGE", "redis:7")}
        )
        assert not started.is_error, started.content[0].text
        identity = fake.find("build-RUN_ID")
        fake.logs[identity] = [
            ("2026-09-01T10:00:01Z", "stdout", "compiling"),
            ("2026-09-01T10:00:02Z", "stderr", "error: one test failed"),
        ]
        fake.finish("build-RUN_ID", 1)
        await registry.providers[Runs].value.sweep()
        task_id = json.loads(started.content[0].text)
        result = await caller.call_tool("code_mode", {"code": later.replace("TASK_ID", task_id)})
    await registry.aclose()

    assert not result.is_error, result.content[0].text
    assert result.structured_content == {
        "exit_code": 1,
        "errors": ["2026-09-01T10:00:02Z err error: one test failed"],
    }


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


async def test_the_turn_timeout_and_the_user_concurrency_follow_the_settings(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    program = """
import sandbox

limits = sandbox.budget()
[limits["turn_timeout"], limits["user_concurrency"]]
"""
    changed = ["--code-mode-turn-timeout", "2.5", "--code-mode-user-concurrency", "3"]
    for extra, expected in (([], [1.0, 16]), (changed, [2.5, 3])):
        registry, storage, docker, _ = assemble(Parser().parse_args(arguments + extra))
        try:
            async with connect(registry) as caller:
                result = await caller.call_tool("code_mode", {"code": program})
            assert result.structured_content == expected
        finally:
            await registry.aclose()
            await docker.close()
            await storage.close()
    for flag in ("--code-mode-turn-timeout", "--code-mode-user-concurrency"):
        with pytest.raises(SystemExit, match=flag):
            assemble(Parser().parse_args(arguments + [flag, "0"]))


async def test_a_program_that_makes_no_call_stops_at_the_turn_timeout(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    registry, storage, docker, _ = assemble(
        Parser().parse_args(arguments + ["--code-mode-turn-timeout", "0.2"])
    )
    try:
        async with connect(registry) as caller:
            result = await caller.call_tool("code_mode", {"code": "while True:\n    pass"})
        assert result.is_error and "turn time limit" in result.content[0].text
    finally:
        await registry.aclose()
        await docker.close()
        await storage.close()


async def test_the_call_limit_follows_the_settings(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    # Three calls: one to `sandbox.budget` and one for each page of `tools.volumes`.
    program = """
import sandbox
import tools

limit = sandbox.budget()["max_calls"]
await (await tools.volumes()).next()
await (await tools.volumes()).next()
limit
"""
    # Monty has no Python 3.10 release, so import the class after the module check.
    from aiohttp_tiny_mcp.monty import CodeMode

    # Without the option, the limit of the library applies.
    default = inspect.signature(CodeMode).parameters["max_calls"].default
    for extra, limit, passes in (([], default, True), (["--code-mode-max-calls", "2"], 2, False)):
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
