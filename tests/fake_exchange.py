"""Handler test doubles for elicitation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aiohttp_tiny_mcp import MemorySessionStore
from aiohttp_tiny_mcp.protocol.core import Answer, AnswerAction


class FakeHub:
    def __init__(self) -> None:
        self.published: list[tuple[str, Mapping[str, Any]]] = []

    async def publish(self, topic: str, message: Mapping[str, Any]) -> None:
        self.published.append((topic, message))


class FakeRegistry:
    def __init__(self) -> None:
        self.hub = FakeHub()
        self.session_store = MemorySessionStore()


class FakeExchange:
    def __init__(
        self,
        *,
        answers: Mapping[str, Mapping[str, Any]] | None = None,
        action: str = "accept",
    ) -> None:
        self.answers = dict(answers or {})
        self.action_taken = AnswerAction(action)
        self.asked: list[str] = []
        self.logged: list[tuple[str, Any]] = []
        self.progress_reports: list[tuple[float, float | None]] = []
        self.registry = FakeRegistry()

    async def ask(self, key: str, request: Mapping[str, Any], *, default: Any = None) -> Answer:
        self.asked.append(request["params"]["message"])
        return Answer(action=self.action_taken, content=self.answers.get(key, {}))

    def action(self, key: str) -> AnswerAction:
        return self.action_taken

    def answered(self, key: str) -> bool:
        return key in self.answers

    def accepted(self, key: str) -> bool:
        return self.action_taken is AnswerAction.ACCEPT

    async def log(self, level: str, data: Any, *, logger: str | None = None) -> None:
        self.logged.append((level, data))

    async def progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        self.progress_reports.append((progress, total))
