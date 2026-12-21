"""The tools that only look, driven through a real MCP client."""

from __future__ import annotations

import json
import sys
from importlib.util import find_spec

import pytest
from aiohttp_tiny_mcp import Client, ClientError, StdioClient
from aiohttp_tiny_mcp.extensions.skills import SKILLS_EXTENSION
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

from docker_tiny_mcp.__main__ import Parser, stdio

pytestmark = pytest.mark.asyncio

MODERN = AdapterSet.default().by_version["2026-07-28"]


async def test_the_server_says_what_it_offers(url):
    async with Client(url, MODERN) as client:
        result = await client.initialize()
        tools = {tool.name for tool in await client.list_tools()}
        prompts = {prompt.name for prompt in await client.list_prompts()}
        resources = {resource.uri for resource in await client.list_resources()}

    assert "Docker" in result["instructions"]
    assert tools == {
        "containers",
        "logs",
        "images",
        "networks",
        "volumes",
        "events",
        "stats",
        "create",
        "create_volume",
        "commit",
        "start",
        "stop",
        "restart",
        "wait",
        "read",
        "write",
        "exec",
        "run",
        "remove",
        "remove_image",
        "tag",
        "untag",
        "remove_volume",
        "prune",
        "pull",
        "mcp_task_get",
        "mcp_task_cancel",
        "mcp_task_update",
    }
    assert prompts == {"diagnose", "reclaim"}
    assert resources == {
        "docker://info",
        "docker://containers",
        "docker://images",
        "skills://list",
        "skill://debug",
        "skill://sandbox",
        "skill://toolbox",
    }


@pytest.mark.parametrize("name", ["debug", "sandbox", "toolbox"])
async def test_skill_is_available_through_skills_and_resource_tools(url, name):
    uri = f"skill://{name}/SKILL.md"
    async with Client(url, MODERN, extensions={SKILLS_EXTENSION: {}}) as client:
        await client.initialize()
        listing = await client.request_method("skills/list")
        (skill,) = [entry for entry in listing["skills"] if entry["uri"] == uri]
        manifest = await client.request_method("skills/get", {"uri": uri})
        assert manifest["skill"] == skill
        definition = await client.read_resource(uri)
        content = definition.contents[0].text

    legacy = AdapterSet.default().by_version["2025-11-25"]
    async with Client(url + "?resources=tool", legacy) as client:
        await client.initialize()
        result = await client.call_tool("mcp_resources_read", {"uri": "skills://list"})
        (catalogue,) = json.loads(result.content[0].text)["contents"]
        assert uri in {entry["uri"] for entry in json.loads(catalogue["text"])["skills"]}
        result = await client.call_tool("mcp_resources_read", {"uri": uri})
        (definition,) = json.loads(result.content[0].text)["contents"]
        assert definition["text"] == content


async def test_every_tool_says_what_it_is_for(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        tools = await client.list_tools()

    for tool in tools:
        assert tool.description, tool.name
        assert len(tool.description) > 40, f"{tool.name}: too terse to choose by"


@pytest.mark.parametrize("revision", ["2025-06-18", "2025-11-25", "2026-07-28"])
async def test_catalogue_icons_follow_the_protocol_revision(url, revision):
    async with Client(url, AdapterSet.default().by_version[revision]) as client:
        await client.initialize()
        entries = (
            await client.list_tools()
            + await client.list_resources()
            + await client.list_resource_templates()
            + await client.list_prompts()
        )

    for entry in entries:
        if revision == "2025-06-18":
            assert entry.icons is None
        else:
            assert [icon.theme for icon in entry.icons] == ["light", "dark"]
            assert all(
                icon.src.startswith("data:image/png;base64,iVBORw0KGgo") for icon in entry.icons
            )


@pytest.mark.parametrize("prompt_mode", ["resource", "tool"])
async def test_stdio_prompts_and_server_metadata(docker_url, tmp_path, monkeypatch, prompt_mode):
    dist_info = tmp_path / "docker_tiny_mcp-9.8.7.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Name: docker-tiny-mcp\nVersion: 9.8.7\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    async with StdioClient.spawn(
        sys.executable,
        "-m",
        "docker_tiny_mcp",
        "--stdio",
        "--docker-url",
        docker_url,
        "--state",
        str(tmp_path / "stdio.sqlite3"),
        "--stdio-resources",
        "tool",
        "--stdio-prompts",
        prompt_mode,
        adapter=MODERN,
    ) as client:
        found = await client.initialize()
        catalogue = await client.request_method("tools/list")
        if prompt_mode == "resource":
            result = await client.call_tool("mcp_resources_read", {"uri": "prompt://reclaim"})
        else:
            result = await client.call_tool("mcp_prompts_get", {"name": "reclaim"})

    info = found["_meta"]["io.modelcontextprotocol/serverInfo"]
    assert info["version"] == "9.8.7"
    assert info["websiteUrl"] == "https://github.com/mosquito/docker-tiny-mcp"
    assert [icon["theme"] for icon in info["icons"]] == ["light", "dark"]
    assert (catalogue["ttlMs"], catalogue["cacheScope"]) == (0, "private")
    messages = json.loads(result.content[0].text)["messages"]
    assert "Find what is taking space" in messages[0]["content"]["text"]


async def offered(docker_url, tmp_path, *flags):
    """Start the stdio server with these flags. Return what a client sees."""
    async with StdioClient.spawn(
        sys.executable,
        "-m",
        "docker_tiny_mcp",
        "--stdio",
        "--docker-url",
        docker_url,
        "--state",
        str(tmp_path / "stdio.sqlite3"),
        *flags,
        adapter=MODERN,
    ) as client:
        found = await client.initialize()
        names = {tool.name for tool in await client.list_tools()}
        program = 'import resources\n(await resources.read("docker://info"))["contents"][0]["uri"]'
        result = await client.call_tool("code_mode", {"code": program}) if "code" in flags else None
    return found["capabilities"], names, result


@pytest.mark.skipif(find_spec("pydantic_monty") is None, reason="Code Mode needs Monty")
async def test_stdio_shows_only_the_selected_tools(docker_url, tmp_path):
    _, both, _ = await offered(docker_url, tmp_path)
    assert {"code_mode", "containers", "logs"} <= both

    _, native, _ = await offered(docker_url, tmp_path, "--stdio-tools", "native")
    assert "code_mode" not in native and {"containers", "logs"} <= native

    forms = ("--stdio-tools", "code", "--stdio-resources", "code", "--stdio-prompts", "code")
    capabilities, code, result = await offered(docker_url, tmp_path, *forms)
    assert code == {"code_mode"}
    assert "resources" not in capabilities and "prompts" not in capabilities
    assert result.structured_content == "docker://info"


async def test_stdio_combines_forms_and_uses_the_selected_revision(docker_url, tmp_path):
    flags = ("--stdio-resources", "native", "tool", "--stdio-mcp", "2025-06-18")
    async with StdioClient.spawn(
        sys.executable,
        "-m",
        "docker_tiny_mcp",
        "--stdio",
        "--docker-url",
        docker_url,
        "--state",
        str(tmp_path / "stdio.sqlite3"),
        *flags,
        adapter=MODERN,
    ) as client:
        found = await client.request_method(
            "initialize",
            {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        )
    # The server answers with the revision of `--stdio-mcp`, not with the requested one.
    assert found["protocolVersion"] == "2025-06-18"
    assert "resources" in found["capabilities"]


async def test_stdio_gives_native_resources_and_resource_tools_together(docker_url, tmp_path):
    capabilities, names, _ = await offered(
        docker_url, tmp_path, "--stdio-resources", "native", "tool"
    )
    assert "resources" in capabilities
    assert {"mcp_resources_list", "mcp_resources_read"} <= names

    capabilities, names, _ = await offered(docker_url, tmp_path, "--stdio-resources", "tool")
    assert "resources" not in capabilities and "mcp_resources_read" in names


@pytest.mark.parametrize(
    "flags, environment, message",
    [
        (["--stdio-tools", "code", "--no-code-mode"], {}, "--stdio-tools code needs Code Mode"),
        (["--stdio-resources", "code", "--no-code-mode"], {}, "--stdio-resources code needs"),
        (["--stdio-prompts", "code", "--stdio-tools", "native"], {}, "--stdio-prompts code needs"),
        ([], {"DOCKER_TINY_MCP_STDIO_PROMPTS": '["bogus"]'}, "--stdio-prompts must be native"),
        ([], {"DOCKER_TINY_MCP_STDIO_PROMPTS": "bogus"}, "--stdio-prompts must be native"),
    ],
)
async def test_stdio_refuses_forms_that_it_cannot_serve(
    docker_url, tmp_path, monkeypatch, flags, environment, message
):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    arguments = ["--stdio", "--docker-url", docker_url, "--state", str(tmp_path / "s.sqlite3")]
    parser = Parser(auto_env_var_prefix="DOCKER_TINY_MCP_")
    with pytest.raises(SystemExit, match=message):
        await stdio(parser.parse_args(arguments + flags))


async def test_stdio_reads_several_forms_from_the_environment(monkeypatch):
    monkeypatch.setenv("DOCKER_TINY_MCP_STDIO_PROMPTS", '["native", "tool"]')
    parser = Parser(auto_env_var_prefix="DOCKER_TINY_MCP_").parse_args(["--stdio"])
    assert parser.stdio_prompts == ["native", "tool"]
    assert parser.stdio_resources == ["native"] and parser.stdio_tools == []


async def test_stdio_reads_one_bare_form_from_the_environment(docker_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_TINY_MCP_STDIO_RESOURCES", "tool")
    capabilities, names, _ = await offered(docker_url, tmp_path)
    assert "resources" not in capabilities and "mcp_resources_read" in names


async def test_anything_destructive_says_so(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        tools = {tool.name: tool for tool in await client.list_tools()}

    assert tools["remove"].annotations["destructiveHint"] is True
    assert tools["remove_image"].annotations["destructiveHint"] is True
    assert tools["remove_volume"].annotations["destructiveHint"] is True
    assert tools["prune"].annotations["destructiveHint"] is True
    assert tools["exec"].annotations["destructiveHint"] is True
    assert tools["write"].annotations["destructiveHint"] is True
    assert tools["containers"].annotations["readOnlyHint"] is True
    assert tools["read"].annotations["readOnlyHint"] is True


async def test_listing_containers_shows_the_running_ones(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("containers", {})

    listed = result.structured_content
    assert [item["name"] for item in listed["items"]] == ["cache"]
    assert listed["items"][0]["ports"] == ["0.0.0.0:6379->6379/tcp"]
    assert listed.get("nextCursor") is None


async def test_listing_everything_includes_the_stopped_ones(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("containers", {"all": True})

    assert {item["name"] for item in result.structured_content["items"]} == {
        "cache",
        "worker",
    }


async def test_containers_can_be_filtered_by_name(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("containers", {"all": True, "name": "work"})

    assert [item["name"] for item in result.structured_content["items"]] == ["worker"]


async def test_a_container_is_found_by_name_or_by_id_prefix(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        by_name = await client.read_resource("docker://containers/cache")
        by_prefix = await client.read_resource("docker://containers/111111")

    assert (
        json.loads(by_name.contents[0].text)["id"] == json.loads(by_prefix.contents[0].text)["id"]
    )


async def test_environment_values_are_never_reported(url):
    """Environment values may contain secrets; expose names only."""
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.read_resource("docker://containers/cache")

    environment = json.loads(result.contents[0].text)["environment"]
    assert environment == ["PATH", "REDIS_PASSWORD"]
    assert "hunter2" not in result.contents[0].text


async def test_an_unknown_container_is_said_plainly(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        with pytest.raises(ClientError, match="no container matches"):
            await client.read_resource("docker://containers/nothing-like-this")


async def test_logs_read_the_end_not_the_beginning(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("logs", {"container": "worker", "lines": 1})

    assert result.structured_content["items"] == [
        "2026-09-13T10:00:02.000000000Z err ValueError: no such queue"
    ]
    assert result.structured_content["nextCursor"], "an older line is on the next page"


async def test_images_are_listed_with_their_sizes(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("images", {})

    listed = {item["tags"][0]: item["size_mb"] for item in result.structured_content["items"]}
    assert listed == {"redis:7": 130.0, "postgres:16": 420.0}


async def test_images_can_be_filtered(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("images", {"reference": "postgres*"})

    assert [item["tags"] for item in result.structured_content["items"]] == [["postgres:16"]]


async def test_info_reports_the_daemon(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.read_resource("docker://info")

    reported = json.loads(result.contents[0].text)
    assert reported["version"] == "27.1.0"
    assert reported["containers_running"] == 1
    assert reported["containers_total"] == 2
    assert reported["images"] == 2


async def test_resource_tools_still_offer_daemon_and_container_details(url):
    async with Client(url + "?resources=tool", MODERN) as client:
        await client.initialize()
        listed = await client.call_tool("mcp_resources_list", {"query": "docker://"})
        catalogue = json.loads(listed.content[0].text)["items"]
        addresses = {item.get("uri") or item.get("uriTemplate") for item in catalogue}
        assert {"docker://info", "docker://containers/{name}"} <= addresses
        for uri, key, value in (
            ("docker://info", "version", "27.1.0"),
            ("docker://containers/cache", "health", "healthy"),
        ):
            result = await client.call_tool("mcp_resources_read", {"uri": uri})
            contents = json.loads(result.content[0].text)["contents"]
            assert json.loads(contents[0]["text"])[key] == value


async def test_resources_read_the_same_things(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        listed = await client.read_resource("docker://containers")
        one = await client.read_resource("docker://containers/cache")
        written = await client.read_resource("docker://containers/worker/logs")

    assert "cache" in listed.contents[0].text
    assert "healthy" in one.contents[0].text
    assert "ValueError" in written.contents[0].text
    assert (one.ttl_ms, one.cache_scope) == (5_000, "private")
    assert listed.ttl_ms == written.ttl_ms == 0


async def test_a_resource_that_matches_nothing_is_refused(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        with pytest.raises(ClientError):
            await client.read_resource("docker://nothing/here")


async def test_names_are_suggested_rather_than_typed_blind(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        containers = await client.complete(
            {"type": "ref/prompt", "name": "diagnose"},
            {"name": "container", "value": "c"},
        )
        images = await client.complete(
            {"type": "ref/prompt", "name": "diagnose"},
            {"name": "image", "value": "post"},
        )

    assert containers.completion.values == ["cache"]
    assert images.completion.values == ["postgres:16"]


async def test_the_prompts_say_how_to_go_about_it(url):
    async with Client(url, MODERN) as client:
        await client.initialize()
        diagnose = await client.get_prompt("diagnose", {"container": "worker"})
        reclaim = await client.get_prompt("reclaim", {})

    assert "worker" in diagnose.messages[0].content.text
    assert "logs" in diagnose.messages[0].content.text
    assert "Do not remove" in reclaim.messages[0].content.text


async def test_http_prompts_can_be_read_as_resources(url):
    async with Client(url + "?prompts=resource", MODERN) as client:
        await client.initialize()
        templates = {entry.uri_template for entry in await client.list_resource_templates()}
        assert "prompt://diagnose?container={container}" in templates
        result = await client.read_resource("prompt://diagnose?container=worker")

    messages = json.loads(result.contents[0].text)["messages"]
    assert "Container worker" in messages[0]["content"]["text"]


async def test_free_text_arguments_are_multiline_in_the_tool_schemas(url):
    """The Console shows a text area for an argument that has `x-multiline`."""
    async with Client(url, MODERN) as client:
        await client.initialize()
        schemas = {tool.name: tool.input_schema["properties"] for tool in await client.list_tools()}
    multiline = {
        (name, key)
        for name, properties in schemas.items()
        for key, schema in properties.items()
        if schema.get("x-multiline")
    }
    assert multiline == {
        ("write", "content"),
        ("create_volume", "description"),
        ("commit", "description"),
    }
