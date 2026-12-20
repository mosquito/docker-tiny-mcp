"""`run`: a command in a new container, as a task that the container completes."""

from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp import web
from aiohttp_tiny_mcp import Client, Endpoint, Registry, elicit_decline
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore
from aiohttp_tiny_mcp.testing import connect

from docker_tiny_mcp.__main__ import Parser, assemble
from docker_tiny_mcp.consent import Confirmation, Policy
from docker_tiny_mcp.events import watch
from docker_tiny_mcp.runs import Runs
from docker_tiny_mcp.server import build

MODERN = AdapterSet.default().by_version["2026-07-28"]
LEGACY = AdapterSet.default().by_version["2025-11-25"]
JOB = {"image": "redis:7", "name": "job", "command": ["make", "test"]}


def runs_of(registry: Registry) -> Runs:
    return registry.providers[Runs].value


def registry_with(storage, client, policy: Policy | None = None, **settings) -> Registry:
    return build(
        Registry(
            "docker",
            "0.1.0",
            hub=SqliteHub(storage, look_again=0.01),
            session_store=SqliteSessionStore(storage),
        ),
        client,
        policy,
        **settings,
    )


async def serve(registry: Registry):
    runner = web.AppRunner(Endpoint(registry).app("/mcp"))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    return runner, f"http://{host}:{port}/mcp"


async def test_run_returns_a_task_that_the_container_completes(url, registry, fake):
    async with Client(url, MODERN, extensions={TASKS_EXTENSION: {}}) as client:
        await client.initialize()
        started = await client.call_tool("run", JOB)
        assert started["resultType"] == "task" and started["status"] == "working"
        identity = fake.find("job")
        # The status names the container, so `logs` works before the task ends.
        assert started["statusMessage"] == Runs.message("job", identity[:12])
        made = fake.created[0]
        assert made["config"]["Cmd"] == ["make", "test"]
        assert made["config"]["Labels"] == {Runs.TASK_LABEL: started["taskId"]}
        assert fake.containers[identity]["State"] == "running"

        await runs_of(registry).sweep()
        working = await client.request_method("tasks/get", {"taskId": started["taskId"]})
        assert working["status"] == "working"

        fake.finish("job", 3)
        await runs_of(registry).sweep()
        done = await client.request_method("tasks/get", {"taskId": started["taskId"]})

    assert done["status"] == "completed"
    # A failed command is a result, and the result holds no output.
    assert done["result"]["isError"] is False
    assert done["result"]["structuredContent"] == {
        "container": "job",
        "id": identity[:12],
        "exit_code": 3,
        "timed_out": False,
    }
    assert identity in fake.containers and fake.stopped == []


async def test_logs_read_the_output_by_the_name_and_the_id_of_the_status(url, registry, fake):
    async with Client(url, LEGACY) as client:
        await client.initialize()
        # Docker invents the name when the caller gives none.
        started = await client.call_tool("run", {"image": "redis:7", "command": ["make"]})
        message = started.structured_content["statusMessage"]
        identity = fake.find("invented")
        assert message == Runs.message("invented", identity[:12])
        fake.logs[identity] = [("2026-09-01T10:00:01Z", "stdout", "compiling")]
        by_name = await client.call_tool("logs", {"container": "invented"})
        assert by_name.structured_content["lines"] == ["2026-09-01T10:00:01Z out compiling"]

        fake.logs[identity].append(("2026-09-01T10:00:02Z", "stderr", "one test failed"))
        fake.finish("invented", 1)
        await runs_of(registry).sweep()
        task = {"task_id": started.structured_content["taskId"], "wait": 5}
        result = await client.call_tool("mcp_task_get", task)
        by_id = await client.call_tool("logs", {"container": identity[:12], "stream": "stderr"})

    assert result.structured_content["exit_code"] == 1
    assert by_id.structured_content["lines"] == ["2026-09-01T10:00:02Z one test failed"]


async def test_the_watcher_completes_a_task_when_the_container_exits(url, registry, client, fake):
    runs = runs_of(registry)
    jobs = [
        asyncio.ensure_future(job) for job in (runs.following(), watch(registry, client, runs=runs))
    ]
    try:
        async with Client(url, LEGACY) as caller:
            await caller.initialize()
            started = await caller.call_tool("run", JOB)
            fake.finish("job")
            task = {"task_id": started.structured_content["taskId"], "wait": 5}
            result = await asyncio.wait_for(caller.call_tool("mcp_task_get", task), 5)
    finally:
        fake.live.put_nowait(None)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    assert result.structured_content["exit_code"] == 0


async def test_a_long_task_does_not_expire(storage, client, fake):
    base = Registry(
        "docker",
        "0.1.0",
        hub=SqliteHub(storage, look_again=0.01),
        session_store=SqliteSessionStore(storage),
    )
    base.extension(Tasks(retention=2, poll_interval=0.05))
    registry = build(base, client)
    runs = runs_of(registry)
    job = asyncio.ensure_future(runs.following())
    try:
        async with connect(registry) as caller:
            started = await caller.call_tool("run", JOB)
            task_id = started.structured_content["taskId"]
            # The container works for longer than the retention of the task.
            await asyncio.sleep(3.2)
            record = await registry.tasks.find(task_id)
            assert record is not None and record.status.value == "working"
            assert record.message == Runs.message("job", fake.find("job")[:12])
            fake.finish("job")
            result = await caller.call_tool("mcp_task_get", {"task_id": task_id, "wait": 5})
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await registry.aclose()

    assert result.structured_content["exit_code"] == 0


async def test_seconds_stop_the_container(storage, client, fake):
    later = [0.0]
    registry = Registry("docker", "0.1.0", session_store=SqliteSessionStore(storage))
    runs = Runs(registry, client, clock=lambda: time.time() + later[0])
    build(registry, client, runs=runs)
    async with connect(registry) as caller:
        started = await caller.call_tool("run", {**JOB, "seconds": 60})
        identity = fake.find("job")
        assert set(fake.created[0]["config"]["Labels"]) == {Runs.TASK_LABEL, Runs.DEADLINE_LABEL}
        await runs.sweep()
        assert fake.stopped == []

        later[0] = 61
        await runs.sweep()
        task = {"task_id": started.structured_content["taskId"], "wait": 5}
        result = await caller.call_tool("mcp_task_get", task)
    await registry.aclose()

    assert fake.stopped == [identity] and identity in fake.containers
    assert result.structured_content["timed_out"] is True
    assert result.structured_content["exit_code"] == 137


async def test_a_removed_container_fails_its_task(url, registry, fake):
    async with Client(url, MODERN, extensions={TASKS_EXTENSION: {}}) as client:
        await client.initialize()
        started = await client.call_tool("run", JOB)
        await runs_of(registry).sweep()
        fake.containers.pop(fake.find("job"))
        await runs_of(registry).sweep()
        failed = await client.request_method("tasks/get", {"taskId": started["taskId"]})

    assert failed["status"] == "failed"
    assert "removed" in failed["error"]["message"]


async def test_a_refusal_makes_no_task_and_no_container(storage, client, fake):
    asked = []

    async def deny(request):
        asked.append(request["params"]["message"])
        return elicit_decline()

    for policy in (Policy(overrides={"run": Confirmation.ASK}), Policy("changes")):
        registry = registry_with(storage, client, policy)
        async with connect(registry, on_ask=deny) as caller:
            result = await caller.call_tool("run", JOB)
        assert result.is_error and "not created: decline" in result.content[0].text
        await registry.aclose()

    assert len(asked) == 2 and asked[0].startswith("Create a container from redis:7")
    assert fake.created == []


async def test_an_unprivileged_run_has_the_restrictions_of_create(storage, client, fake):
    registry = registry_with(storage, client, unprivileged=True, network="bridge")
    async with connect(registry) as caller:
        started = await caller.call_tool("run", {**JOB, "volumes": ["data:/data"]})
        refused = await caller.call_tool("run", {**JOB, "name": "other", "volumes": ["/etc:/etc"]})
    await registry.aclose()

    assert not started.is_error, started.content[0].text
    host = fake.created[0]["config"]["HostConfig"]
    assert host["SecurityOpt"] == ["no-new-privileges:true"] and host["Privileged"] is False
    assert Runs.TASK_LABEL in fake.created[0]["config"]["Labels"]
    assert refused.is_error and len(fake.created) == 1


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"image": "redis:7"}, "command"),
        ({**JOB, "command": []}, "command"),
        ({**JOB, "start": False}, "always starts"),
        ({**JOB, "restart": "always"}, "restart=no"),
        ({**JOB, "seconds": 0}, "seconds"),
    ],
)
async def test_run_refuses_arguments_that_cannot_end_a_task(registry, fake, arguments, reason):
    async with connect(registry) as caller:
        result = await caller.call_tool("run", arguments)

    assert result.is_error and reason in result.content[0].text
    assert fake.created == []


@pytest.mark.parametrize(
    "extra", [[], ["--stdio"], ["--network", "bridge"], ["--unprivileged"]], ids=str
)
async def test_each_mode_offers_run_with_the_arguments_of_create(docker_url, tmp_path, extra):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    registry, storage, docker, _ = assemble(Parser().parse_args(arguments + extra))
    try:
        run = registry.tools["run"].input_schema
        create = registry.tools["create"].input_schema
        assert set(run["properties"]) == set(create["properties"]) | {"seconds"}
        assert set(run["required"]) == {"image", "command"}
        assert run["properties"]["command"]["type"] == "array"
        assert run.get("additionalProperties") == create.get("additionalProperties")
    finally:
        await registry.aclose()
        await docker.close()
        await storage.close()
