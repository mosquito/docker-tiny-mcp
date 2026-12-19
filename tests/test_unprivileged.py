"""Restricted Docker operations through the MCP transport and deployment parser."""

from __future__ import annotations

import json
from base64 import b64decode
from urllib.parse import quote

import pytest
from aiodocker.exceptions import DockerError
from aiohttp_tiny_mcp import (
    BlobResourceContents,
    Client,
    ClientError,
    EmbeddedResource,
    ImageContent,
    Registry,
)
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from fake_docker import CACHE, WORKER

from docker_tiny_mcp.__main__ import Parser, assemble
from docker_tiny_mcp.consent import Policy
from docker_tiny_mcp.models import MIB, CreateLimits
from docker_tiny_mcp.resources.templates import FILE_URI
from docker_tiny_mcp.server import build

EVERY_REVISION = AdapterSet.default().adapters
MODERN = AdapterSet.default().by_version["2026-07-28"]


@pytest.fixture
def settings(request):
    return getattr(request, "param", {"unprivileged": True})


@pytest.fixture
def registry(client, fake, settings):
    fake.inspect_overrides[CACHE] = {"Mounts": [], "HostConfig": {"NetworkMode": "bridge"}}
    return build(Registry("docker", "0.1.0"), client, Policy("never"), **settings)


@pytest.mark.parametrize("adapter", EVERY_REVISION, ids=lambda adapter: adapter.version)
async def test_restricted_schema_and_unknown_arguments(url, fake, adapter):
    async with Client(url, adapter) as client:
        await client.initialize()
        offered = {tool.name: tool for tool in await client.list_tools()}
        schema = offered["create"].input_schema
        assert "network" not in schema["properties"]
        assert schema["additionalProperties"] is False
        assert "Host paths are forbidden" in schema["properties"]["volumes"]["description"]
        for argument in ("network", "privileged", "devices", "cap_add", "security_opt"):
            result = await client.call_tool("create", {"image": "redis:7", argument: "host"})
            assert result.is_error
    assert not fake.created
    assert not fake.pulled
    assert not fake.created_volumes


@pytest.mark.parametrize("settings", [{}, {"unprivileged": True}], indirect=True)
async def test_create_sets_docker_init_and_container_reports_it(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        for options in ({"init": True}, {"init": False}, {}):
            made = await client.call_tool("create", {"image": "redis:7", "start": False, **options})
            assert not made.is_error
            identity = made.structured_content["id"]
            detail = await client.read_resource(f"docker://containers/{identity}")
            assert json.loads(detail.contents[0].text)["init"] is options.get("init", True)
            host = fake.created[-1]["config"]["HostConfig"]
            assert host["Init"] is options.get("init", True)


@pytest.mark.parametrize(
    "settings",
    [
        {"create_limits": CreateLimits(max_shm_size=128)},
        {"unprivileged": True, "create_limits": CreateLimits(max_shm_size=128)},
    ],
    indirect=True,
)
async def test_create_applies_shared_memory_size_within_the_server_limit(url, fake):
    args = {"image": "redis:7", "start": False}
    async with Client(url, MODERN) as client:
        await client.initialize()
        for value in (129, 0, -1, True):
            denied = await client.call_tool("create", {**args, "shm_size": value})
            assert denied.is_error
            if value == 129:
                assert "128 MiB" in denied.content[0].text
        assert not fake.created

        for options, size in (({"shm_size": 128}, 128), ({}, 64)):
            made = await client.call_tool("create", {**args, **options})
            assert not made.is_error
            identity = made.structured_content["id"]
            detail = await client.read_resource(f"docker://containers/{identity}")
            assert json.loads(detail.contents[0].text)["shm_size"] == size
    configured, default = [item["config"]["HostConfig"] for item in fake.created]
    assert configured["ShmSize"] == 128 * MIB
    assert "ShmSize" not in default


@pytest.mark.parametrize(
    "mount",
    [
        "/:/host",
        "/var/run/docker.sock:/var/run/docker.sock",
        "./data:/data",
        "../data:/data",
        "~/data:/data",
        "C:\\data:/data",
        "data:relative",
        "data:/data:ro,rshared",
        "data:/data:z",
        "data:/data:ro:rw",
        "data:/data\x00",
        "data:/data\n",
    ],
)
async def test_host_mounts_and_mount_flags_are_rejected(url, fake, mount):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("create", {"image": "redis:7", "volumes": [mount]})
        assert result.is_error
    assert not fake.created
    assert not fake.pulled
    assert not fake.created_volumes


async def test_named_volume_survives_container_replacement(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        first = await client.call_tool(
            "create", {"image": "redis:7", "name": "first", "volumes": ["persistent:/data"]}
        )
        assert not first.is_error
        written = await client.call_tool(
            "write", {"container": "first", "path": "/data/note.txt", "content": "persistent data"}
        )
        assert not written.is_error
        removed = await client.call_tool("remove", {"container": "first", "force": True})
        assert not removed.is_error
        second = await client.call_tool(
            "create", {"image": "redis:7", "name": "second", "volumes": ["persistent:/data:ro"]}
        )
        assert not second.is_error
        read = await client.read_resource("docker://containers/second/files/data/note.txt")
        assert read.contents[0].text == "persistent data"
    assert fake.created_volumes == [{"Name": "persistent", "Driver": "local"}]
    assert any(volume["Name"] == "persistent" for volume in fake.volumes)
    host = fake.created[-1]["config"]["HostConfig"]
    assert host["Mounts"] == [
        {"Type": "volume", "Source": "persistent", "Target": "/data", "ReadOnly": True}
    ]
    assert "Binds" not in host
    assert host["Privileged"] is False
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["NetworkMode"] == "bridge"


@pytest.mark.parametrize("settings", [{}, {"unprivileged": True}], indirect=True)
async def test_named_volume_description_round_trips(url, fake):
    fake.volumes.append(
        {"Name": "external", "Driver": "local", "Labels": {"description": "Backup"}}
    )
    args = {"name": "project.data-1", "description": "Project build cache"}
    async with Client(url, MODERN) as client:
        await client.initialize()
        for _ in range(2):
            made = await client.call_tool("create_volume", args)
            assert made.structured_content == args
        conflict = await client.call_tool("create_volume", {**args, "description": "Other data"})
        listed = await client.call_tool("volumes", {})

    assert conflict.is_error
    assert "different description" in conflict.content[0].text
    assert fake.created_volumes[0] == {
        "Name": args["name"],
        "Driver": "local",
        "Labels": {"description": args["description"]},
    }
    descriptions = {
        item["name"]: item["description"] for item in listed.structured_content["volumes"]
    }
    assert descriptions[args["name"]] == args["description"]
    assert descriptions["external"] == "Backup"
    assert descriptions["cache-data"] == ""


async def test_volume_creation_rejects_driver_options_and_host_paths(url, fake):
    args = {"name": "local-data", "description": "Build data"}
    async with Client(url, MODERN) as client:
        await client.initialize()
        for override in (
            {"name": "/host/data"},
            {"name": "a:/host/data"},
            {"path": "/host/data"},
            {"driver": "nfs"},
            {"driver_opts": {"device": "/host"}},
        ):
            refused = await client.call_tool("create_volume", {**args, **override})
            assert refused.is_error

    assert fake.created_volumes == []


@pytest.mark.parametrize("settings", [{}, {"unprivileged": True}], indirect=True)
async def test_commit_saves_a_prepared_container_as_a_local_image(url, fake):
    args = {"container": "cache", "image": "project-env:v1", "description": 'Build env for "A"'}
    async with Client(url, MODERN) as client:
        found = await client.initialize()
        assert "`/AGENTS.md`" in found["instructions"]
        assert "`stop`, then `commit`" in found["instructions"]

        written = await client.call_tool(
            "write", {"container": "cache", "path": "/AGENTS.md", "content": "Build with make."}
        )
        assert not written.is_error
        stopped = await client.call_tool("stop", {"container": "cache", "seconds": 1})
        assert stopped.structured_content["state"] == "exited"
        committed = await client.call_tool("commit", args)
        image = committed.structured_content["image"]
        assert image == "localhost/project-env:v1"
        assert "Mounted volume data is excluded" in committed.structured_content["note"]
        assert committed.structured_content["id"].startswith("sha256:")

        listed = await client.call_tool("images", {})
        images = {tag: item for item in listed.structured_content["images"] for tag in item["tags"]}
        assert images[image]["description"] == args["description"]
        assert images["redis:7"]["description"] == ""
        assert "hunter2" not in str(listed.structured_content)

        made = await client.call_tool("create", {"name": "reuse", "image": image, "start": False})
        assert not made.is_error
        for path, text in [
            ("/AGENTS.md", "Build with make."),
            ("/etc/redis.conf", "maxmemory 256mb\n"),
        ]:
            read = await client.read_resource(f"docker://containers/reuse/files{quote(path)}")
            assert read.contents[0].text == text

        conflict = await client.call_tool("commit", {**args, "description": "Revision two"})
        assert conflict.is_error
        assert "already exists" in conflict.content[0].text
        replaced = await client.call_tool("commit", {**args, "overwrite": True})
        assert replaced.structured_content["id"] != committed.structured_content["id"]

    assert len(fake.committed) == 2
    query = fake.committed[0]["query"]
    assert query == {
        "container": CACHE,
        "repo": "localhost/project-env",
        "tag": "v1",
        "pause": "0",
    }
    assert "REDIS_PASSWORD=hunter2" in fake.committed[0]["config"]["Env"]
    assert not fake.pulled


@pytest.mark.parametrize("settings", [{}, {"unprivileged": True}], indirect=True)
async def test_commit_rejects_live_containers_and_external_image_names(url, fake):
    fake.containers[WORKER]["State"] = "paused"
    args = {"image": "project-env:v1", "description": "Build tools"}
    async with Client(url, MODERN) as client:
        await client.initialize()
        for name in ("cache", "worker"):
            refused = await client.call_tool("commit", {**args, "container": name})
            assert refused.is_error
            assert "Run stop" in refused.content[0].text
        for image in ("docker.io/project:v1", "localhost/project:v1", "user/project:v1", "project"):
            refused = await client.call_tool(
                "commit", {**args, "container": "worker", "image": image}
            )
            assert refused.is_error
            assert "pattern" in refused.content[0].text

    assert fake.containers[CACHE]["State"] == "running"
    assert fake.containers[WORKER]["State"] == "paused"
    assert not fake.stopped
    assert not fake.committed


@pytest.mark.parametrize(
    "volume",
    [
        {
            "Name": "unsafe",
            "Driver": "local",
            "Options": {"type": "none", "o": "bind", "device": "/"},
        },
        {"Name": "unsafe", "Driver": "external-plugin", "Options": {}},
    ],
)
async def test_existing_unsafe_volume_is_rejected(url, fake, volume):
    fake.volumes.append(volume)
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("create", {"image": "redis:7", "volumes": ["unsafe:/data"]})
    assert result.is_error
    assert "local volume without options" in result.content[0].text
    assert not fake.created
    assert not fake.created_volumes
    assert not fake.pulled


async def test_volume_name_collision_is_checked_after_creation(url, fake, client, monkeypatch):
    fake.volumes.append({"Name": "collision", "Driver": "local", "Options": {"device": "/"}})

    async def missing(name):
        raise DockerError(404, "The volume was absent during the first lookup")

    monkeypatch.setattr(client.volumes, "get", missing)
    async with Client(url, MODERN) as mcp:
        await mcp.initialize()
        result = await mcp.call_tool("create", {"image": "redis:7", "volumes": ["collision:/data"]})
    assert result.is_error
    assert "local volume without options" in result.content[0].text
    assert fake.created_volumes == [{"Name": "collision", "Driver": "local"}]
    assert not fake.created
    assert not fake.pulled


@pytest.mark.parametrize("status", [403, 500])
async def test_volume_inspection_failure_does_not_create_a_volume(
    url, fake, client, monkeypatch, status
):
    async def failed(name):
        raise DockerError(status, "Volume inspection failed")

    monkeypatch.setattr(client.volumes, "get", failed)
    async with Client(url, MODERN) as mcp:
        await mcp.initialize()
        result = await mcp.call_tool("create", {"image": "redis:7", "volumes": ["data:/data"]})
    assert result.is_error
    assert not fake.created_volumes
    assert not fake.created
    assert not fake.pulled


DANGEROUS_CONFIGURATIONS = [
    {"HostConfig": {"Privileged": True}},
    {"HostConfig": {"CapAdd": ["SYS_ADMIN"]}},
    {"HostConfig": {"Devices": [{"PathOnHost": "/dev/sda"}]}},
    {"HostConfig": {"DeviceRequests": [{"Driver": "nvidia"}]}},
    {"HostConfig": {"DeviceCgroupRules": ["a *:* rwm"]}},
    {"HostConfig": {"VolumesFrom": ["host-access"]}},
    {"HostConfig": {"Binds": ["/:/host:ro"]}},
    {"HostConfig": {"Mounts": [{"Type": "bind", "Source": "/", "Target": "/host"}]}},
    {"HostConfig": {"NetworkMode": "host"}},
    {"HostConfig": {"NetworkMode": "container:other"}},
    {"HostConfig": {"PidMode": "host"}},
    {"HostConfig": {"IpcMode": "host"}},
    {"HostConfig": {"UTSMode": "host"}},
    {"HostConfig": {"UsernsMode": "host"}},
    {"HostConfig": {"CgroupnsMode": "host"}},
    {"HostConfig": {"Runtime": "custom-runtime"}},
    {"HostConfig": {"SecurityOpt": ["seccomp=unconfined"]}},
    {"HostConfig": {"MaskedPaths": []}},
    {"HostConfig": {"MaskedPaths": ["/proc/kcore"]}},
    {"HostConfig": {"ReadonlyPaths": []}},
    {"HostConfig": {"ReadonlyPaths": ["/proc/sys"]}},
    {"Mounts": [{"Type": "bind", "Source": "/", "Destination": "/host", "RW": False}]},
    {"Mounts": [{"Type": "unknown", "Destination": "/data"}]},
    {"Mounts": [{"Type": "volume", "Name": "unsafe", "Destination": "/data"}]},
]


@pytest.mark.parametrize("configuration", DANGEROUS_CONFIGURATIONS)
async def test_existing_unsafe_container_cannot_execute(url, fake, configuration):
    fake.inspect_overrides[CACHE].update(configuration)
    fake.volumes.append({"Name": "unsafe", "Driver": "local", "Options": {"device": "/"}})
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool(
            "exec", {"container": "cache", "command": ["cat", "/etc/passwd"]}
        )
    assert result.is_error
    assert not fake.executed


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("read", {"path": "/etc/redis.conf"}),
        ("write", {"path": "/etc/redis.conf", "content": "overwrite"}),
        ("exec", {"command": ["ls"]}),
        ("start", {}),
        ("restart", {}),
    ],
)
async def test_host_access_is_blocked_before_container_action(url, fake, tool, arguments):
    fake.inspect_overrides[CACHE]["HostConfig"] = {"Privileged": True}
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool(tool, {"container": "cache", **arguments})
    assert result.is_error
    assert "unprivileged mode" in result.content[0].text
    assert not fake.archive_reads
    assert not fake.written
    assert not fake.executed
    assert not fake.started
    assert not fake.restarted


async def test_safe_existing_container_allows_file_access_and_commands(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        read = await client.read_resource("docker://containers/cache/files/etc/redis.conf")
        assert read.contents[0].text == "maxmemory 256mb\n"
        for tool, arguments in (
            ("write", {"path": "/tmp/note", "content": "safe"}),
            ("exec", {"command": ["ls"]}),
            ("start", {}),
            ("restart", {}),
        ):
            result = await client.call_tool(tool, {"container": "cache", **arguments})
            assert not result.is_error, (tool, result)
    assert fake.executed
    assert fake.written
    assert fake.started
    assert fake.restarted


async def test_unprivileged_file_resource_checks_container_access(url, fake):
    fake.inspect_overrides[CACHE]["HostConfig"] = {"Privileged": True}
    async with Client(url, MODERN) as client:
        await client.initialize()
        with pytest.raises(ClientError, match="unprivileged mode"):
            await client.read_resource("docker://containers/cache/files/etc/redis.conf")
    assert not fake.archive_reads


@pytest.mark.parametrize("settings", [{}, {"unprivileged": True}], indirect=True)
async def test_file_reads_return_images_by_signature(url, fake):
    files = {
        "image/png": b"\x89PNG\r\n\x1a\n" + bytes(300_000),
        "image/jpeg": b"\xff\xd8\xff" + b"pixels",
        "image/gif": b"GIF89a" + b"pixels",
        "image/webp": b"RIFF\x08\x00\x00\x00WEBPVP8 ",
    }
    fake.inspect_overrides[WORKER] = {"Mounts": [], "HostConfig": {"NetworkMode": "bridge"}}
    fake.files[WORKER].update({f"/{kind}": data for kind, data in files.items()})
    fake.files[WORKER]["/not-image.png"] = b"still plain text"

    async with Client(url, MODERN) as client:
        await client.initialize()
        templates = {entry.uri_template for entry in await client.list_resource_templates()}
        assert FILE_URI in templates
        for kind, data in files.items():
            uri = f"docker://containers/worker/files/{kind}"
            result = await client.read_resource(uri)
            block = result.contents[0]
            assert isinstance(block, BlobResourceContents)
            assert block.uri == uri
            assert block.mime_type == kind
            assert b64decode(block.blob) == data
            tool_result = await client.call_tool(
                "read", {"container": "worker", "path": f"/{kind}"}
            )
            image = tool_result.content[0]
            assert isinstance(image, ImageContent)
            assert (image.mime_type, b64decode(image.data)) == (kind, data)

        text = await client.read_resource("docker://containers/worker/files/not-image.png")
        assert text.contents[0].text == "still plain text"


@pytest.mark.parametrize("settings", [{}, {"unprivileged": True}], indirect=True)
async def test_file_reads_return_complete_data(url, fake):
    files = {
        "/tmp/raw%20 #": (b"\0\x01\x02", "application/octet-stream"),
        "/large": (b" " * 300_000 + b"\xff", "application/octet-stream"),
        "/pdf": (b"%PDF-1.7\n", "application/pdf"),
        "/zip": (b"PK\x03\x04\0", "application/zip"),
        "/gzip": (b"\x1f\x8b\x08", "application/gzip"),
    }
    fake.inspect_overrides[WORKER] = {"Mounts": [], "HostConfig": {"NetworkMode": "bridge"}}
    fake.files[WORKER].update({path: data for path, (data, _) in files.items()})
    fake.files[WORKER]["/long-text"] = b"hello\n" * 60_000

    async with Client(url, MODERN) as client:
        await client.initialize()
        for path, (data, mime_type) in files.items():
            uri = f"docker://containers/worker/files{quote(path)}"
            result = await client.read_resource(uri)
            blob = result.contents[0]
            assert isinstance(blob, BlobResourceContents)
            assert (blob.uri, blob.mime_type, b64decode(blob.blob)) == (uri, mime_type, data)
            tool_result = await client.call_tool("read", {"container": "worker", "path": path})
            embedded = tool_result.content[0]
            assert isinstance(embedded, EmbeddedResource)
            assert embedded.resource == blob
        text = await client.read_resource("docker://containers/worker/files/long-text")
        assert text.contents[0].text == "hello\n" * 60_000
        tool_text = await client.call_tool("read", {"container": "worker", "path": "/long-text"})
        assert tool_text.content[0].text == text.contents[0].text

    async with Client(url + "?resources=tool", MODERN) as client:
        await client.initialize()
        uri = f"docker://containers/worker/files{quote('/tmp/raw%20 #')}"
        result = await client.call_tool("mcp_resources_read", {"uri": uri})
        blob = json.loads(result.content[0].text)["contents"][0]
        assert blob["uri"] == uri and b64decode(blob["blob"]) == files["/tmp/raw%20 #"][0]


@pytest.mark.parametrize(
    "settings",
    [{"network": "shop_default"}, {"network": "shop_default", "unprivileged": True}],
    indirect=True,
)
@pytest.mark.parametrize("adapter", EVERY_REVISION, ids=lambda adapter: adapter.version)
async def test_fixed_network_hides_and_rejects_network_management(url, fake, adapter):
    async with Client(url, adapter) as client:
        await client.initialize()
        offered = {tool.name: tool for tool in await client.list_tools()}
        assert "networks" not in offered
        assert "network" not in offered["create"].input_schema["properties"]
        assert "networks" not in offered["prune"].input_schema["properties"]["what"]["enum"]
        refused = await client.call_tool("create", {"image": "redis:7", "network": "host"})
        assert refused.is_error
        refused = await client.call_tool("prune", {"what": "networks"})
        assert refused.is_error
        with pytest.raises(ClientError):
            await client.call_tool("networks", {})
        result = await client.call_tool("create", {"image": "redis:7", "start": False})
        assert not result.is_error
    assert fake.created[-1]["config"]["HostConfig"]["NetworkMode"] == "shop_default"
    assert not fake.pruned


@pytest.mark.parametrize(
    "settings",
    [
        {"unprivileged": True, "network": "host"},
        {"unprivileged": True, "network": "container:cache"},
    ],
    indirect=True,
)
async def test_unsafe_deployment_network_is_rejected(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("create", {"image": "redis:7"})
    assert result.is_error
    assert not fake.created
    assert not fake.pulled


@pytest.mark.parametrize(
    "settings", [{"unprivileged": True, "network": "shop_default"}], indirect=True
)
async def test_non_bridge_deployment_network_is_rejected(url, fake):
    fake.networks = [{**network, "Driver": "macvlan"} for network in fake.networks]
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("create", {"image": "redis:7"})
    assert result.is_error
    assert not fake.created


@pytest.mark.parametrize("settings", [{"unprivileged": True, "network": "none"}], indirect=True)
async def test_network_none_is_supported(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        result = await client.call_tool("create", {"image": "redis:7"})
    assert not result.is_error
    assert fake.created[-1]["config"]["HostConfig"]["NetworkMode"] == "none"


@pytest.mark.parametrize("settings", [{}], indirect=True)
async def test_unrestricted_mode_keeps_existing_options(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        offered = {tool.name: tool for tool in await client.list_tools()}
        assert "networks" in offered
        assert "network" in offered["create"].input_schema["properties"]
        result = await client.call_tool(
            "create",
            {"image": "redis:7", "network": "host", "volumes": ["/tmp:/data"], "start": False},
        )
        assert not result.is_error
    host = fake.created[-1]["config"]["HostConfig"]
    assert host["Binds"] == ["/tmp:/data"]
    assert host["NetworkMode"] == "host"


async def test_registry_restrictions_are_instance_local(client):
    restricted = build(Registry("restricted", "0.1.0"), client, unprivileged=True, network="bridge")
    normal = build(Registry("normal", "0.1.0"), client)
    assert "network" not in restricted.tools["create"].input_schema["properties"]
    assert "network" in normal.tools["create"].input_schema["properties"]
    assert "networks" not in restricted.tools
    assert "networks" in normal.tools


@pytest.mark.parametrize("source", ["cli", "environment", "config"])
@pytest.mark.parametrize("unprivileged", [False, True])
def test_parser_accepts_deployment_restrictions(source, unprivileged, monkeypatch, tmp_path):
    arguments = []
    config = tmp_path / "docker-tiny-mcp.ini"
    monkeypatch.delenv("DOCKER_TINY_MCP_UNPRIVILEGED", raising=False)
    monkeypatch.delenv("DOCKER_TINY_MCP_NETWORK", raising=False)
    if source == "cli":
        arguments = ["--network", "shop_default"]
        if unprivileged:
            arguments.append("--unprivileged")
    elif source == "environment":
        if unprivileged:
            monkeypatch.setenv("DOCKER_TINY_MCP_UNPRIVILEGED", "true")
        monkeypatch.setenv("DOCKER_TINY_MCP_NETWORK", "shop_default")
    else:
        content = "[DEFAULT]\nnetwork=shop_default\n"
        if unprivileged:
            content += "unprivileged=true\n"
        config.write_text(content)
    parser = Parser(auto_env_var_prefix="DOCKER_TINY_MCP_", config_files=[str(config)])
    parser.parse_args(arguments)
    assert parser.unprivileged is unprivileged
    assert parser.network == "shop_default"


@pytest.mark.parametrize("unprivileged", [False, True])
async def test_assemble_passes_restrictions_to_registry(tmp_path, docker_url, unprivileged):
    parser = Parser()
    parser.parse_args(
        [
            "--network",
            "shop_default",
            "--docker-url",
            docker_url,
            "--state",
            str(tmp_path / "assembled.sqlite3"),
        ]
        + (["--unprivileged"] if unprivileged else [])
    )
    registry, storage, client, _ = assemble(parser)
    try:
        assert "network" not in registry.tools["create"].input_schema["properties"]
        assert "networks" not in registry.tools
        assert (
            "Host paths are forbidden"
            in registry.tools["create"].input_schema["properties"]["volumes"]["description"]
        ) is unprivileged
    finally:
        await client.close()
        await storage.close()


@pytest.mark.parametrize("settings", [{}, {"unprivileged": True}], indirect=True)
async def test_local_tag_lifecycle(url, fake):
    async with Client(url, MODERN) as client:
        await client.initialize()
        for tag in ("tool:v1", "tool:v2"):
            result = await client.call_tool(
                "commit", {"container": "worker", "image": tag, "description": "Work tool"}
            )
            assert not result.is_error
        args = {"image": "tool:v1", "target": "tool:latest"}
        for _ in range(2):
            assert not (await client.call_tool("tag", args)).is_error
        assert fake.find_image("localhost/tool:latest") is fake.find_image("localhost/tool:v1")

        args["image"] = "tool:v2"
        assert (await client.call_tool("tag", args)).is_error
        assert not (await client.call_tool("tag", {**args, "overwrite": True})).is_error
        assert fake.find_image("localhost/tool:latest") is fake.find_image("localhost/tool:v2")
        assert not (await client.call_tool("untag", {"image": "tool:latest"})).is_error
        assert fake.find_image("localhost/tool:latest") is None
        last = await client.call_tool("untag", {"image": "tool:v2"})
        assert last.is_error and "last tag" in last.content[0].text
        assert fake.find_image("localhost/tool:v2")
        for bad in ("example.org/tool:v1", "localhost/tool:v1", "tool"):
            assert (await client.call_tool("tag", {**args, "target": bad})).is_error
            assert (await client.call_tool("untag", {"image": bad})).is_error
