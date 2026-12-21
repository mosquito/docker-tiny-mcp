"""Running one command in a new container, as a task.

`exec` holds the call open and has a time limit. `run` returns at once: the
Docker daemon runs the command, and `runs.Runs` completes the task when the
container exits. The task does not hold the output. `logs` reads it from the
container, which stays after the task.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from aiodocker import Docker
from aiohttp_tiny_mcp import Exchange, TaskHandle

from docker_tiny_mcp.consent import Policy
from docker_tiny_mcp.models import (
    DEFAULT_CREATE_LIMITS,
    CreateLimits,
    CreateRequest,
    FixedNetworkRunRequest,
    Ran,
    RunOptions,
    RunRequest,
    UnprivilegedRunRequest,
)
from docker_tiny_mcp.runs import Runs

from .create import create_container


async def run_container(
    args: RunOptions,
    network: str | None,
    client: Docker,
    ex: Exchange,
    policy: Policy,
    limits: CreateLimits,
    runs: Runs,
    *,
    unprivileged: bool = False,
) -> TaskHandle[Ran]:
    """Start the container of a task and return the task with the container name."""
    tasks = ex.registry.tasks
    started: list[str] = []

    async def labels() -> dict[str, str]:
        # The task starts here, after the confirmation: a handler cannot ask after this.
        handle = await ex.create_task_handle()
        started.append(handle.task_id)
        return runs.labels(handle.task_id, args.seconds, runs.clock())

    request = CreateRequest(**args.model_dump(exclude={"seconds", "network"}), network=network)
    created = await create_container(
        request, client, ex, policy, limits, unprivileged=unprivileged, action="run", labels=labels
    )
    task_id = started[0]
    await tasks.set_status(task_id, runs.message(created.name, created.id))
    runs.notice()
    record = await tasks.find(task_id)
    if record is None:
        raise RuntimeError("the task of this call is not in the store")
    return record.handle()


async def run(
    args: RunRequest,
    client: Docker,
    ex: Exchange,
    policy: Policy,
    runs: Runs,
    limits: CreateLimits = DEFAULT_CREATE_LIMITS,
) -> TaskHandle[Ran]:
    """Run one command in a new container as a task, and return at once.

    Use this for work that is longer than `exec` permits. The arguments are
    those of `create`. The task status names the container. The task result
    gives the exit code and no output: read the output with `logs` and the
    container name, also while the task is working. The container stays after
    the task, so remove it when you have what you need. Cancel the task to stop
    the container. `seconds` stops the container after that time.
    """
    return await run_container(args, args.network, client, ex, policy, limits, runs)


def fixed_network_run(network: str) -> Callable[..., Awaitable[TaskHandle[Ran]]]:
    """Bind operator settings without exposing them as tool arguments."""

    async def run_fixed_network(
        args: FixedNetworkRunRequest,
        client: Docker,
        ex: Exchange,
        policy: Policy,
        limits: CreateLimits,
        runs: Runs,
    ) -> TaskHandle[Ran]:
        """Run one command in a new container on the server's fixed network, as a task.

        Use this for work that is longer than `exec` permits. The arguments are
        those of `create`. The task status names the container. The task result
        gives the exit code and no output: read the output with `logs` and the
        container name, also while the task is working. The container stays
        after the task, so remove it when you have what you need. Cancel the
        task to stop the container. `seconds` stops the container after that time.
        """
        return await run_container(args, network, client, ex, policy, limits, runs)

    return run_fixed_network


def unprivileged_run(network: str | None) -> Callable[..., Awaitable[TaskHandle[Ran]]]:
    """Bind the operator's network for unprivileged runs."""

    async def run_unprivileged(
        args: UnprivilegedRunRequest,
        client: Docker,
        ex: Exchange,
        policy: Policy,
        limits: CreateLimits,
        runs: Runs,
    ) -> TaskHandle[Ran]:
        """Run one command in a new isolated container as a task, and return at once.

        Use this for work that is longer than `exec` permits. The arguments are
        those of `create`: volumes use name:/path[:ro|rw], and host paths and
        network overrides are forbidden. The task status names the container.
        The task result gives the exit code and no output: read the output with
        `logs` and the container name, also while the task is working. The
        container stays after the task, so remove it when you have what you
        need. Cancel the task to stop the container. `seconds` stops the
        container after that time.
        """
        return await run_container(
            args, network, client, ex, policy, limits, runs, unprivileged=True
        )

    return run_unprivileged
