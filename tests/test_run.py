"""`run`: a command in a new container, as a task that the container completes."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import jwt
import pytest
from aiohttp import ClientSession, web
from aiohttp_tiny_mcp import Client, ClientError, Endpoint, Registry, elicit_decline
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore
from aiohttp_tiny_mcp.testing import connect

import docker_tiny_mcp
from docker_tiny_mcp.__main__ import Parser, assemble, authentication, background
from docker_tiny_mcp.consent import Confirmation, Policy
from docker_tiny_mcp.events import watch
from docker_tiny_mcp.models import LogRequest, UnprivilegedRunRequest
from docker_tiny_mcp.runs import Runs
from docker_tiny_mcp.server import build

MODERN = AdapterSet.default().by_version["2026-07-28"]
LEGACY = AdapterSet.default().by_version["2025-11-25"]
SKILL = Path(docker_tiny_mcp.__file__).parent / "skills" / "sandbox" / "SKILL.md"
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


class Server:
    """One server process: the registry of `assemble` with the jobs of `background`."""

    def __init__(self, docker_url: str, state, fake, *extra: str) -> None:
        self.arguments = ["--docker-url", docker_url, "--state", str(state), "--no-share", *extra]
        self.fake = fake

    async def __aenter__(self) -> Registry:
        parsed = Parser().parse_args(self.arguments)
        self.registry, self.storage, self.docker, sharing = assemble(parsed)
        self.jobs = await background(self.registry, self.storage, self.docker, sharing)
        return self.registry

    async def __aexit__(self, *error) -> None:
        # End the event stream of this process, so it does not take the events of the next one.
        self.fake.live.put_nowait(None)
        await asyncio.sleep(0.05)
        for job in self.jobs:
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        await self.registry.aclose()
        await self.docker.close()
        await self.storage.close()
        while not self.fake.live.empty():
            self.fake.live.get_nowait()


async def final(registry: Registry, task_id: str, seconds: float = 5):
    """Wait until the task has its permanent state, and give its record."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        record = await registry.tasks.find(task_id)
        assert record is not None
        if record.status.is_final():
            return record
        await asyncio.sleep(0.02)
    raise AssertionError(f"the task is still {record.status.value}")


async def run_job(registry: Registry, **more) -> str:
    async with connect(registry) as caller:
        started = await caller.call_tool("run", {**JOB, **more})
    assert not started.is_error, started.content[0].text
    return started.structured_content["taskId"]


MODES = pytest.mark.parametrize("mode", [[], ["--stdio"]], ids=["http", "stdio"])


@MODES
async def test_a_task_continues_after_a_server_restart(docker_url, tmp_path, fake, mode):
    state = tmp_path / "state.sqlite3"
    async with Server(docker_url, state, fake, *mode) as registry:
        task_id = await run_job(registry)

    assert fake.stopped == []
    async with Server(docker_url, state, fake, *mode) as registry:
        await asyncio.sleep(0.2)
        record = await registry.tasks.find(task_id)
        # The stop of the server did not cancel the task.
        assert record is not None and record.status.value == "working"
        fake.finish("job", 5)
        record = await final(registry, task_id)

    assert record.status.value == "completed"
    assert record.result["structuredContent"]["exit_code"] == 5


@MODES
async def test_a_container_that_exited_without_the_server_completes_its_task(
    docker_url, tmp_path, fake, mode
):
    state = tmp_path / "state.sqlite3"
    async with Server(docker_url, state, fake, *mode) as registry:
        task_id = await run_job(registry)
    fake.finish("job", 7)
    fake.live.get_nowait()

    async with Server(docker_url, state, fake, *mode) as registry:
        record = await final(registry, task_id)

    assert record.result["structuredContent"] == {
        "container": "job",
        "id": fake.find("job")[:12],
        "exit_code": 7,
        "timed_out": False,
    }
    assert fake.stopped == []


@MODES
async def test_a_time_limit_that_ended_without_the_server_stops_the_container(
    docker_url, tmp_path, fake, mode
):
    state = tmp_path / "state.sqlite3"
    async with Server(docker_url, state, fake, *mode) as registry:
        task_id = await run_job(registry, seconds=1)
    await asyncio.sleep(1.1)
    assert fake.stopped == []

    async with Server(docker_url, state, fake, *mode) as registry:
        record = await final(registry, task_id)

    assert fake.stopped == [fake.find("job")]
    assert record.result["structuredContent"]["timed_out"] is True


@MODES
async def test_a_container_without_a_task_record_stays_as_it_was(docker_url, tmp_path, fake, mode):
    async with Server(docker_url, tmp_path / "first.sqlite3", fake, *mode) as registry:
        await run_job(registry)
    identity = fake.find("job")

    # The new state file has no record of the task.
    server = Server(docker_url, tmp_path / "second.sqlite3", fake, *mode)
    async with server as registry:
        runs = runs_of(registry)
        for _ in range(100):
            if identity in runs.settled:
                break
            await asyncio.sleep(0.02)
        assert identity in runs.settled
        assert not any(job.done() for job in server.jobs)

    assert fake.containers[identity]["State"] == "running" and fake.stopped == []


async def test_a_cancelled_task_stops_its_container(url, registry, fake):
    async with Client(url, LEGACY) as caller:
        await caller.initialize()
        started = await caller.call_tool("run", JOB)
        task_id = started.structured_content["taskId"]
        await runs_of(registry).sweep()
        await caller.call_tool("mcp_task_cancel", {"task_id": task_id})
        await runs_of(registry).sweep()
        # A later sweep does not stop the container again.
        await runs_of(registry).sweep()

    identity = fake.find("job")
    record = await registry.tasks.find(task_id)
    assert record.status.value == "cancelled" and record.result is None
    assert fake.stopped == [identity]
    assert fake.containers[identity]["State"] == "exited"


async def test_a_native_cancellation_stops_the_container_without_a_wait(
    url, registry, client, fake
):
    runs = runs_of(registry)
    jobs = [asyncio.ensure_future(runs.following())]
    try:
        async with Client(url, MODERN, extensions={TASKS_EXTENSION: {}}) as caller:
            await caller.initialize()
            started = await caller.call_tool("run", JOB)
            task = {"taskId": started["taskId"]}
            await caller.request_method("tasks/cancel", task)
            cancelled = await caller.request_method("tasks/get", task)
            # The write of the cancellation wakes the watcher.
            for _ in range(100):
                if fake.stopped:
                    break
                await asyncio.sleep(0.02)
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    identity = fake.find("job")
    assert cancelled["status"] == "cancelled"
    assert fake.stopped == [identity] and identity in fake.containers


async def test_a_cancellation_after_the_exit_keeps_the_result(url, registry, fake):
    async with Client(url, LEGACY) as caller:
        await caller.initialize()
        started = await caller.call_tool("run", JOB)
        task_id = started.structured_content["taskId"]
        fake.finish("job", 2)
        await runs_of(registry).sweep()
        late = await caller.call_tool("mcp_task_cancel", {"task_id": task_id})
        await runs_of(registry).sweep()
        result = await caller.call_tool("mcp_task_get", {"task_id": task_id})

    assert not late.is_error, late.content[0].text
    assert result.structured_content["exit_code"] == 2
    assert fake.stopped == []


async def test_a_cancellation_after_the_exit_of_a_working_task_stops_nothing(url, registry, fake):
    async with Client(url, LEGACY) as caller:
        await caller.initialize()
        started = await caller.call_tool("run", JOB)
        task_id = started.structured_content["taskId"]
        fake.finish("job", 2)
        # The watcher did not see the exit before the cancellation.
        await caller.call_tool("mcp_task_cancel", {"task_id": task_id})
        await runs_of(registry).sweep()

    assert (await registry.tasks.find(task_id)).status.value == "cancelled"
    assert fake.stopped == []


@pytest.mark.parametrize("mode", [[], ["--stdio"]], ids=["http", "stdio"])
async def test_a_cancellation_without_the_server_stops_the_container_at_the_start(
    docker_url, tmp_path, fake, mode
):
    state = tmp_path / "state.sqlite3"
    async with Server(docker_url, state, fake, *mode) as registry:
        task_id = await run_job(registry)

    # A process without the watcher writes the cancellation to the shared state.
    arguments = ["--docker-url", docker_url, "--state", str(state), "--no-share", *mode]
    registry, storage, docker, _ = assemble(Parser().parse_args(arguments))
    await registry.tasks.cancel(task_id)
    await registry.aclose()
    await docker.close()
    await storage.close()
    assert fake.stopped == []

    identity = fake.find("job")
    async with Server(docker_url, state, fake, *mode) as registry:
        for _ in range(100):
            if fake.stopped:
                break
            await asyncio.sleep(0.02)
        record = await registry.tasks.find(task_id)

    assert record.status.value == "cancelled"
    assert fake.stopped == [identity] and identity in fake.containers


KEY = "a-pre-shared-key-of-at-least-32-bytes"
AUDIENCE = "https://docker.example.com/mcp"


def bearer(subject: str) -> dict[str, str]:
    claims = {"sub": subject, "aud": AUDIENCE, "exp": time.time() + 60}
    return {"Authorization": f"Bearer {jwt.encode(claims, KEY, algorithm='HS256')}"}


async def test_another_caller_cannot_cancel_the_task(storage, client, fake):
    parser = Parser()
    parser.parse_args(["--jwt-psk", KEY, "--jwt-audience", AUDIENCE])
    registry = build(
        Registry(
            "docker",
            "0.1.0",
            hub=SqliteHub(storage, look_again=0.01),
            session_store=SqliteSessionStore(storage),
            auth=authentication(parser),
        ),
        client,
    )
    runner, url = await serve(registry)
    try:
        async with ClientSession(headers=bearer("alice")) as http:
            async with Client(url, LEGACY, session=http) as owner:
                await owner.initialize()
                started = await owner.call_tool("run", JOB)
                task_id = started.structured_content["taskId"]
        async with ClientSession(headers=bearer("bob")) as http:
            async with Client(url, LEGACY, session=http) as other:
                await other.initialize()
                try:
                    refused = await other.call_tool("mcp_task_cancel", {"task_id": task_id})
                    assert refused.is_error
                except ClientError:
                    pass
        await runs_of(registry).sweep()
        record = await registry.tasks.find(task_id)
    finally:
        await runner.cleanup()
        await registry.aclose()

    assert record.status.value == "working"
    assert fake.stopped == []


async def test_the_instructions_and_the_skill_describe_run(registry):
    section = SKILL.read_text().split("## Run a long command")[1].split("\n## ")[0]
    for text in (registry.instructions, section):
        for word in ("`run`", "task", "`logs`", "ancel the task", "emove"):
            assert word in text, word

    run, get, *logs = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", section)]
    # The examples agree with the schemas of the tools, also in the strictest mode.
    assert UnprivilegedRunRequest.model_validate(run).seconds == 3600
    async with connect(registry) as caller:
        tools = {tool.name: tool for tool in await caller.list_tools()}
    assert set(get) <= set(tools["mcp_task_get"].input_schema["properties"])
    assert [LogRequest.model_validate(example).container for example in logs] == [
        "CONTAINER_NAME",
        "CONTAINER_NAME",
    ]
    for name in ("mcp_task_get", "mcp_task_cancel", "logs", "remove"):
        assert name in tools
    for field in ("container", "id", "exit_code", "timed_out"):
        assert f"`{field}`" in section
