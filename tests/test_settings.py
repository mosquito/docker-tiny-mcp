"""Where settings come from: the command line, the environment and a file."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestServer
from aiohttp_tiny_mcp import AdapterSet, Client, Endpoint, elicit_accept, elicit_decline

from docker_tiny_mcp.__main__ import Confirm, Parser, assemble
from docker_tiny_mcp.consent import Confirmation

CONFIG = """
[DEFAULT]
network = sandbox
unprivileged = true
max_shm_size = 512
allowed_origin = ["https://docker.example.com"]

[jwt]
psk = a-pre-shared-key-of-at-least-32-bytes
audience = https://docker.example.com/mcp
issuer = https://docker.example.com
"""


def test_the_command_line_lists_the_origins():
    parser = Parser()
    parser.parse_args(["--allowed-origin", "https://one.example.com", "https://two.example.com"])
    assert parser.allowed_origin == frozenset(
        {"https://one.example.com", "https://two.example.com"}
    )


def test_the_environment_holds_the_origins_as_a_list(monkeypatch):
    # An environment variable holds a Python literal, as a config file does.
    monkeypatch.setenv(
        "DOCKER_TINY_MCP_ALLOWED_ORIGIN", '["https://one.example.com", "https://two.example"]'
    )
    parser = Parser(auto_env_var_prefix="DOCKER_TINY_MCP_")
    parser.parse_args([])
    assert parser.allowed_origin == frozenset({"https://one.example.com", "https://two.example"})


def test_no_origin_leaves_the_set_empty():
    parser = Parser()
    parser.parse_args([])
    assert not parser.allowed_origin


def test_a_config_file_holds_every_setting(tmp_path):
    path = tmp_path / "docker-tiny-mcp.ini"
    path.write_text(CONFIG, encoding="utf-8")
    parser = Parser(config_files=[str(path)])
    parser.parse_args([])
    assert parser.network == "sandbox"
    assert parser.unprivileged is True
    assert parser.max_shm_size == 512
    assert parser.allowed_origin == frozenset({"https://docker.example.com"})
    assert str(parser.jwt.psk) == "a-pre-shared-key-of-at-least-32-bytes"
    assert parser.jwt.audience == "https://docker.example.com/mcp"
    assert parser.jwt.issuer == "https://docker.example.com"


def test_confirmation_flags_follow_settings_precedence(tmp_path, monkeypatch):
    path = tmp_path / "docker-tiny-mcp.ini"
    path.write_text(
        "[DEFAULT]\nconfirm = never\n[confirm]\nread = ask\nremove_volume = ask\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKER_TINY_MCP_CONFIRM_READ", "allow")
    parser = Parser(config_files=[path], auto_env_var_prefix="DOCKER_TINY_MCP_").parse_args(
        ["--confirm-remove-volume", "allow", "--confirm-start", "ask"]
    )
    assert parser.confirm.mode == "never"
    assert parser.confirm.policy().overrides == {
        "read": Confirmation.ALLOW,
        "remove_volume": Confirmation.ALLOW,
        "start": Confirmation.ASK,
    }
    assert Parser().parse_args([]).confirm.policy().overrides == {}


@pytest.mark.parametrize("revision", ["2026-07-28", "2025-03-26"])
async def test_configured_tool_confirmations(docker_url, fake, tmp_path, revision):
    parser = Parser().parse_args(
        [
            "--docker-url",
            docker_url,
            "--state",
            str(tmp_path / "state.sqlite3"),
            "--confirm-read",
            "ask",
            "--confirm-containers",
            "ask",
            "--confirm-exec",
            "ask",
            "--confirm-pull",
            "ask",
            "--confirm-remove-volume",
            "allow",
        ]
    )
    registry, storage, docker, _ = assemble(parser)
    asked = []
    replies = iter(
        [
            elicit_decline(),
            elicit_accept({"confirmed": True}),
            elicit_accept({"confirmed": True}),
            elicit_decline(),
            elicit_decline(),
        ]
    )

    async def answer(request):
        asked.append(request["params"]["message"])
        return next(replies)

    adapter = AdapterSet.default().by_version[revision]
    try:
        # The Code Mode extension registers `code_mode`, which has no confirmation flag.
        assert set(registry.tools) - {"code_mode"} == set(Confirm.__annotations__) - {"mode"}
        assert registry.tools["containers"].output_schema["title"] == "Containers"
        async with TestServer(Endpoint(registry).app("/mcp")) as server:
            async with Client(str(server.make_url("/mcp")), adapter, on_ask=answer) as client:
                await client.initialize()
                sample = {"container": "cache", "path": "/etc/redis.conf"}
                declined = await client.call_tool("read", sample)
                assert declined.is_error and not fake.archive_reads
                read = await client.call_tool("read", sample)
                assert read.content[0].text == "maxmemory 256mb\n"
                listed = await client.call_tool("containers", {"all": True})
                assert json.loads(listed.content[0].text)["total"] == 2
                await client.call_tool("exec", {"container": "cache", "command": ["ls"]})
                assert not fake.executed
                pull = await client.call_tool("pull", {"image": "redis:7"})
                assert pull.is_error and not fake.pulled
                removed = await client.call_tool("remove_volume", {"name": "orphan-data"})
                assert removed.content[0].text == "removed orphan-data"
    finally:
        await docker.close()
        await storage.close()

    assert asked == [
        "Run read for cache /etc/redis.conf?",
        "Run read for cache /etc/redis.conf?",
        "Run containers?",
        "Run `ls` inside cache?",
        "Run pull for redis:7?",
    ]


def test_the_generated_config_names_every_setting(tmp_path):
    path = tmp_path / "generated.ini"
    with pytest.raises(SystemExit) as stopped:
        Parser().parse_args(["--confirm-remove-volume", "ask", "--generate-config", str(path)])
    assert stopped.value.code == 0
    written = path.read_text(encoding="utf-8")
    assert "[DEFAULT]" in written and "[jwt]" in written
    assert "[confirm]" in written
    for key in (
        "state",
        "network",
        "max_shm_size",
        "unprivileged",
        "allowed_origin",
        "psk",
        "audience",
    ):
        assert f"# {key} = " in written

    # The generated file reloads, and every setting keeps its default.
    parser = Parser(config_files=[str(path)])
    parser.parse_args([])
    assert parser.network == "" and parser.unprivileged is False
    assert not parser.allowed_origin
    assert parser.confirm.policy().overrides == {"remove_volume": Confirmation.ASK}


async def test_no_share_turns_the_share_tool_off(docker_url, tmp_path):
    arguments = ["--docker-url", docker_url, "--state", str(tmp_path / "state.sqlite3")]
    for extra, offered in (([], True), (["--no-share"], False), (["--stdio"], False)):
        registry, storage, docker, sharing = assemble(Parser().parse_args(arguments + extra))
        try:
            assert ("share" in registry.tools) is offered
            assert (sharing is not None) is offered
            assert "remove_volume" in registry.tools
        finally:
            await docker.close()
            await storage.close()
