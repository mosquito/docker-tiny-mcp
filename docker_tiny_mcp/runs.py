"""Tasks whose work runs in a container.

`run` starts a container and returns a task. The Docker daemon does the work,
and this module watches the container. The container labels and the task record
hold the state, so a new server process continues where the old one stopped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

from aiodocker import Docker
from aiodocker.containers import DockerContainer
from aiodocker.exceptions import DockerError
from aiohttp_tiny_mcp import Registry, TaskStatus

from .daemon import name_of
from .errors import Trouble, clear
from .models import Ran

log = logging.getLogger(__name__)


class Runs:
    """Complete the tasks of `run` from the state of their containers.

    Stop the container of a task that was cancelled or that passed its time limit.
    """

    #: The label that holds the task id.
    TASK_LABEL = "docker-tiny-mcp.task"
    #: The label that holds the time limit as seconds since the epoch.
    DEADLINE_LABEL = "docker-tiny-mcp.task-deadline"
    #: The part of the task retention after which the status is written again.
    REFRESH = 0.25
    #: Container states in which the command can still run.
    ALIVE = frozenset({"created", "running", "paused", "restarting"})

    def __init__(
        self, registry: Registry, client: Docker, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.registry = registry
        self.client = client
        self.clock = clock
        #: Set to start a sweep before the interval ends.
        self.wake = asyncio.Event()
        #: Containers that need no more work, by full id.
        self.settled: set[str] = set()
        #: Containers of working tasks that the last sweep found: full id to task id.
        self.running: dict[str, str] = {}

    @classmethod
    def labels(cls, task_id: str, seconds: int | None, now: float) -> dict[str, str]:
        """Give the labels that bind a container to its task."""
        labels = {cls.TASK_LABEL: task_id}
        if seconds is not None:
            labels[cls.DEADLINE_LABEL] = str(now + seconds)
        return labels

    @staticmethod
    def message(name: str, identity: str) -> str:
        """Give the status message of a working task. It names the container for `logs`."""
        return f"Running in container {name} (id {identity}). Read its output with `logs`."

    def notice(self) -> None:
        """Start a sweep now. Call this when a container changed."""
        self.wake.set()

    async def sweep(self) -> None:
        """Read each container of a task once and write what changed to the task."""
        filters = json.dumps({"label": [self.TASK_LABEL]})
        async with clear("listing containers"):
            found = await self.client.containers.list(all=True, filters=filters)
        seen: dict[str, str] = {}
        for container in found:
            raw = container._container
            task_id = (raw.get("Labels") or {}).get(self.TASK_LABEL)
            identity = str(raw.get("Id", ""))
            if not task_id or not identity:
                continue
            seen[identity] = str(task_id)
            if identity in self.settled:
                continue
            try:
                await self.check(container, raw, str(task_id))
            except (Trouble, DockerError, OSError):
                log.warning("task %s: cannot read container %s", task_id, identity[:12])
        for identity, task_id in self.running.items():
            if identity not in seen:
                await self.registry.tasks.set_error(
                    task_id, "The container was removed before the command ended."
                )
        self.settled &= seen.keys()
        self.running = {
            identity: task_id for identity, task_id in seen.items() if identity not in self.settled
        }

    async def check(self, container: DockerContainer, raw: Mapping[str, Any], task_id: str) -> None:
        """Bring one task up to date with its container."""
        tasks = self.registry.tasks
        identity = str(raw["Id"])
        record = await tasks.find(task_id)
        name, short = name_of(raw), identity[:12]
        alive = str(raw.get("State")) in self.ALIVE
        if record is not None and record.status is TaskStatus.CANCELLED and alive:
            # The library does not tell the container about a cancellation.
            async with clear("stopping the container", subject=name):
                await container.stop()
        if record is None or record.status.is_final():
            # The task expired, or it has its permanent state. The container stays.
            self.settled.add(identity)
            return
        if alive:
            deadline = (raw.get("Labels") or {}).get(self.DEADLINE_LABEL)
            if deadline is not None and self.clock() >= float(deadline):
                async with clear("stopping the container", subject=name):
                    await container.stop()
                await tasks.set_result(task_id, await self.result(container, name, short, True))
                self.settled.add(identity)
            elif self.clock() - record.updated >= tasks.retention * self.REFRESH:
                # A record without a write expires. This write keeps a long task alive.
                await tasks.set_status(task_id, self.message(name, short))
            return
        await tasks.set_result(task_id, await self.result(container, name, short, False))
        self.settled.add(identity)

    async def result(
        self, container: DockerContainer, name: str, short: str, timed_out: bool
    ) -> Ran:
        async with clear("reading the container", subject=name):
            shown = await container.show()
        code = (shown.get("State") or {}).get("ExitCode")
        return Ran(container=name, id=short, exit_code=int(code or 0), timed_out=timed_out)

    async def following(self) -> None:
        """Sweep until cancelled: at each task write, at each notice, and at each interval."""
        tasks = self.registry.tasks
        while True:
            changed = tasks.changed
            self.wake.clear()
            try:
                await self.sweep()
            except (Trouble, DockerError, OSError):
                log.warning("cannot read the containers of the tasks", exc_info=True)
            waits = [asyncio.ensure_future(self.wake.wait()), asyncio.ensure_future(changed.wait())]
            try:
                await asyncio.wait(
                    waits, timeout=tasks.poll_interval, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for wait in waits:
                    wait.cancel()
