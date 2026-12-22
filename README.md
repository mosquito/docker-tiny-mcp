# docker-tiny-mcp

An MCP server for Docker, built on
[aiohttp-tiny-mcp](https://github.com/mosquito/aiohttp-tiny-mcp).

It began as the worked example of a complete server in that repository: a real
client library underneath, a real store and event source, a command line, and
tests that run where Docker is not installed. Every protocol revision the
package speaks is served by the same handlers.

## Running it

```bash
uvx --from docker-tiny-mcp docker-tiny-mcp         # http://127.0.0.1:8080/mcp
uv run docker-tiny-mcp --stdio               # for a locally-installed client
uv run docker-tiny-mcp --port 9000 --state /var/lib/docker-tiny-mcp/state.sqlite3
```

Every setting can also come from the environment or a config file. Three files
are read where they exist: `/etc/docker/mcp.ini`, then `~/.config/docker/mcp.ini`,
then `.docker-tiny-mcp.ini` in this directory, each overriding the one before.
`--config FILE` overrides all three. The order of precedence is defaults, then
those files, then `DOCKER_TINY_MCP_*`, then the command line:

```bash
DOCKER_TINY_MCP_PORT=9000 DOCKER_TINY_MCP_STATE=/tmp/state.sqlite3 uv run docker-tiny-mcp
```

`--help` lists everything, including which environment variable each setting
reads. `--generate-config` writes every setting, its help and its default to a
config file, so a deployment edits that file instead of a command line:

```bash
uv run docker-tiny-mcp --generate-config /etc/docker/mcp.ini
uv run docker-tiny-mcp --generate-config -        # to standard output
```

Top-level settings go under `[DEFAULT]`, and a group of settings has its own
section, such as `[jwt]`. A list is written as a Python literal, in the config
file and in the environment alike:

```ini
allowed_origin = ["https://docker.example.com"]
```

```bash
DOCKER_TINY_MCP_ALLOWED_ORIGIN='["https://docker.example.com"]' uv run docker-tiny-mcp
```

Open `/console` to browse the MCP catalogue. Clients on MCP `2025-11-25` or
`2026-07-28` receive light and dark icons for the server and its catalogue entries.

For HTTP, set `resources=tool` to use `mcp_resources_list` and
`mcp_resources_read`. Set `prompts=resource` to add prompts to the resource
catalogue. A prompt URI uses one query parameter per argument, as in
`prompt://diagnose?container=worker`. Set `prompts=tool` to use
`mcp_prompts_list` and `mcp_prompts_get`.

For stdio, the same values are command-line options. Each option takes one or
more values, as a repeated URL parameter does:

| Option | Values | URL parameter |
| --- | --- | --- |
| `--stdio-mcp` | A protocol revision, such as `2025-06-18` | `mcp` |
| `--stdio-tools` | `native`, `code` | `tools` |
| `--stdio-resources` | `native`, `tool`, `code` | `resources` |
| `--stdio-prompts` | `native`, `resource`, `tool`, `code` | `prompts` |
| `--stdio-extensions` | `native`, `core` | `extensions` |

Use `--stdio-resources tool` for resource tools and `--stdio-prompts tool` for
prompt tools. Use `--stdio-prompts resource` to add prompts to the resource
catalogue. Use `--stdio-resources native tool` to give a client the two forms.
To show a client only `code_mode`, with the resources and the prompts inside
the program, use:

```bash
docker-tiny-mcp --stdio --stdio-tools code --stdio-resources code --stdio-prompts code
```

In an environment variable or the config file, write these values as a Python
list, such as `DOCKER_TINY_MCP_STDIO_RESOURCES='["native", "tool"]'` or
`stdio_resources = ["tool"]`.

Read `skill://sandbox/SKILL.md` to share work files, `skill://debug/SKILL.md`
to diagnose a container, or `skill://toolbox/SKILL.md` to build and reuse a CLI.
Find the skills with `skills/list` or read the `skills://list` resource.

## Unprivileged mode

Enable runtime checks for host access with `--unprivileged`:

```bash
uv run docker-tiny-mcp --unprivileged
uv run docker-tiny-mcp --unprivileged --network sandbox
```

The `create` tool hides and rejects `network`. Its `volumes` argument accepts
only named volumes, such as `data:/data`, `data:/data:rw` or `data:/data:ro`.
Host paths, Docker socket mounts, extra mount flags and unknown creation
arguments are rejected. Missing named volumes are created with the `local`
driver. Existing volumes must use `local` without driver options, because
[volume options can mount host paths](https://docs.docker.com/engine/storage/volumes/).
Named volumes persist after their containers are removed.

For example, call `create` with:

```json
{"image": "redis:7-alpine", "name": "cache", "volumes": ["cache-data:/data"]}
```

Before reading a file resource or calling `read`, `write`, `exec`, `start` or `restart`,
the server inspects the target container. It rejects host mounts, extra capabilities or devices,
shared host namespaces, custom runtimes and relaxed security settings.
New containers use `no-new-privileges` and the default bridge network unless
the operator selects another local bridge network or `none`.
Published ports remain available.

Equivalent settings are `DOCKER_TINY_MCP_UNPRIVILEGED=true` or `unprivileged=true`
in the config file. Python callers can use `build(registry, client, unprivileged=True)`.

This mode restricts Docker configuration exposed through MCP. It does not
filter container network traffic, provide per-user volume isolation or
protect against Docker/kernel vulnerabilities and concurrent changes by
another Docker administrator. Use a dedicated daemon for untrusted workloads.

## Fixed network

`--network NAME` works independently of `--unprivileged`:

```bash
uv run docker-tiny-mcp --network sandbox
```

The network must already exist. The server uses it for new containers,
hides and rejects `create.network`, omits the `networks` tool and removes
`networks` from `prune.what`. This option does not enable unprivileged mode.

Equivalent settings are `DOCKER_TINY_MCP_NETWORK=sandbox` or `network=sandbox`
in the config file. Python callers can use `build(registry, client, network="sandbox")`.
Add `--unprivileged` separately when both restrictions are needed.

## Authentication

`--jwt-psk` verifies an HS256 JWT on every HTTP request. The audience is this
endpoint's public URL: a token must name it, and the endpoint publishes it as
its protected resource.

```bash
uv run docker-tiny-mcp --jwt-psk "$KEY" \
    --jwt-audience https://docker.example.com/mcp \
    --jwt-issuer https://docker.example.com
```

The key needs at least 32 bytes. It is a secret argument: its `repr` is
`******`, so a log of the settings does not hold it. The config file or
`DOCKER_TINY_MCP_JWT_PSK` keeps it out of the command line, which another user on
the machine can read. `--jwt-issuer` is optional; an empty issuer accepts a
token from any issuer.

These three settings are one group, and the config file holds them in one
section:

```ini
[jwt]
psk = a-key-of-at-least-32-random-bytes
audience = https://docker.example.com/mcp
issuer = https://docker.example.com
```

Mint a token with the same key, and send it as `Authorization: Bearer <token>`:

<!-- name: async test_readme_jwt -->
```python
import time

import jwt

from docker_tiny_mcp.__main__ import Parser, authentication

key = "replace-this-example-key-with-32-random-bytes"
parser = Parser()
parser.parse_args(
    [
        "--jwt-psk",
        key,
        "--jwt-audience",
        "https://docker.example.com/mcp",
        "--jwt-issuer",
        "https://docker.example.com",
    ]
)
auth = authentication(parser)

token = jwt.encode(
    {
        "sub": "laptop",
        "iss": "https://docker.example.com",
        "aud": "https://docker.example.com/mcp",
        "exp": time.time() + 86400,
    },
    key,
    algorithm="HS256",
)
assert (await auth.principal(f"Bearer {token}")).subject == "laptop"
```

`--jwt-query-token` accepts the `token` query argument if the `Authorization`
header is empty or missing.

```
https://docker.example.com/mcp?token=<token>
```

A nonempty header takes precedence. The option is off by default because
the URL can carry credentials into browser history, saved client settings,
and logs that keep the query. The aiohttp access log writes `token=[REDACTED]`.

A token expires, and the server rejects one without `exp`. Revocation is
collective: replace the key and restart the server. This is a credential on
the wire, so terminate TLS in front of the server. The policy protects the MCP
route; the console page itself stays public and asks for the token in its
dialog. `--stdio` ignores the key, because one process serves one caller.

Other deployments need other identity: `Registry(auth=...)` also takes Basic
authentication, an OAuth protected resource, or a policy of your own. See
[authentication](https://mosquito.github.io/aiohttp-tiny-mcp/guide/auth.html).

## What it offers

Enough on its own. An agent given this server and nothing else can find a
container, read its files and its log, run a command in it, change it, and
start a new one.

| Tool | Does |
| --- | --- |
| `containers` | List containers, filtered by name and by whether they run |
| `logs` | What it wrote, dated, newest line first, one page at a time |
| `images` | Images with sizes, and what still holds each one |
| `networks`, `volumes` | What is attached, and what mounts what |
| `events` | What the daemon did lately: started, died, removed |
| `stats` | Processor, memory, network and disk, as rates |
| `create` | Make one and start it -- `docker run`, with the flags named |
| `create_volume` | Create a local named volume with a description shown by `volumes` |
| `remove_volume` | Remove one volume and its data after confirmation. Docker refuses if a container uses it |
| `commit` | Save a stopped container as a `localhost/` image with a description |
| `tag`, `untag` | Add or remove a tag on a prepared local image |
| `start`, `stop`, `restart` | The obvious things, reporting the state that followed |
| `wait` | Hold until it is running, stopped, or healthy |
| `exec` | Run a command inside it -- **asks unless the command only reads** |
| `run` | Run one command in a new container and return a task ID. No time limit unless `seconds` is set |
| `read` | Read a complete file from a running or stopped container |
| `share` | Give the user a short HTTP link to a file in a named volume. HTTP transport only |
| `upload_start`, `upload_status` | Take a file from the client into a named volume through one HTTP request. HTTP transport only |
| `write` | Put a file into it, running or not |
| `remove`, `remove_image`, `prune` | Reclaim space -- **each asks first** |
| `pull` | Start an image download and return a task ID |
| `code_mode` | Run a sandboxed Python program that combines calls to the tools above. Python 3.11 or later |

Use `tasks/get` to check a download or get its result. Use `tasks/cancel` to
cancel it. Clients without native Tasks can use `mcp_task_get` and
`mcp_task_cancel`. When `create` downloads an image, it waits for the download
before it creates the container.

`containers`, `images`, `networks`, `volumes`, `events` and `logs` return one
page: `items` and `nextCursor`. Pass `nextCursor` as `cursor` with the same
arguments to read the next page. The cursor holds a position and the server
keeps no state for it. `logs` and `events` start at the newest entry; set
`reverse` to false to read from the oldest. In `logs`, a page of older lines
reads the log from its start to the cursor, so it costs more for a long log.

Use `run` for a command that is longer than `exec` permits. It takes the
arguments of `create` and a required `command`. Docker runs the command in a
new container, and the server completes the task when the container exits. The
task status names the container. The task result gives the exit code and no
output: read the output with `logs`, also while the task is working. The
container stays after the task. `seconds` stops the container after that time.
Cancel the task to stop the container.

Call `read` with `container` and an absolute `path`. It returns UTF-8 text,
an image block, or an embedded resource with the binary file. The server
detects PNG, JPEG, GIF, WebP, PDF, ZIP and gzip by signature. Other binary
files use `application/octet-stream`.

You can also read the complete file through `docker://containers/{name}/files{+path}`.
For example, use `docker://containers/cache/files/tmp/screenshot.png` for
`/tmp/screenshot.png`. Percent-encode URI delimiters such as `#` and `?` in filenames.

Call `share` with `volume` and the `path` of a file from the volume root to
give the user an artifact, such as a report or an image. The tool checks that
the file exists and returns a link of the form `/s/{token}` on the address at
which the client reached the server. Behind a TLS proxy, the link uses the
scheme from `X-Forwarded-Proto`. The link needs no authentication: the random
token is its only credential. It works for `ttl_seconds`, one hour by default
and 24 hours at most. Set `mime_type` to choose the content type; otherwise
the server derives it from the file name. The link sends the current content
of the file. The server removes the links of a volume when the volume is
removed. `--stdio` has no `share` tool. Set `--no-share`,
`DOCKER_TINY_MCP_NO_SHARE=true`, or `no_share = true` in the config file to
turn the tool, its links and its container off.

Call `upload_start` with `volume`, the `path` of the file from the volume
root and `size_bytes` to bring a file from the environment of the client into
a named volume. Set `sha256` to make the server check the content. The tool
returns `upload_id`, a link of the form `/f/{token}` and `hint`, a curl
command that has the link. Send the bytes of the file as the body of one
`POST` request to the link:

```bash
curl --fail --data-binary @photo.jpg -H 'Content-Type: application/octet-stream' "$URL"
```

The server keeps the body in a temporary file and checks its size and its
digest. Then it writes the file into the volume through a container that
mounts only this volume and never runs. A response with status 200 and
`"state": "ready"` means that the file is in the volume. A body with another
size or another digest changes nothing in the volume. The file replaces a
file that is at the path.

The link needs no authentication: the random token is its only credential.
It works for 15 minutes and accepts one request, also when the request fails.
Call `upload_status` with `upload_id` to read the result of a request that
gave no response; the server keeps the result for one hour after the link
stops. Start again with `upload_start` after a failure.

`upload_start` refuses a file that has more than 1 GiB. Set
`--upload-max-bytes`, `DOCKER_TINY_MCP_UPLOAD_MAX_BYTES`, or `upload_max_bytes`
in the config file to change the limit. The temporary file is in the
temporary directory of the system; set `--upload-dir`,
`DOCKER_TINY_MCP_UPLOAD_DIR`, or `upload_dir` to use another directory. The
container uses the image of `--share-image`. `--stdio` has no upload tools.
Set `--no-upload`, `DOCKER_TINY_MCP_NO_UPLOAD=true`, or `no_upload = true` in
the config file to turn the tools and their links off.

Call `code_mode` with a Python program in `code` to combine several calls and
return only the data that you need. For example, this program reads the volume
list and the container list in parallel and returns the unused volumes:

```py
import asyncio
import tools

volumes = await tools.volumes()
containers = await tools.containers(all=True)
volumes, containers = await asyncio.gather(volumes.fetch_all(), containers.fetch_all())
{
    "unused": [row["name"] for row in volumes if not row["used_by"]],
    "containers": len(containers),
}
```

In a program, a tool that returns pages gives a cursor. `fetch_all()` reads all
pages and returns one list, and `next()` reads one page.

The program runs in [Monty](https://github.com/pydantic/monty), a sandbox
interpreter for a subset of Python, in a separate worker process. It has no
direct access to host files, processes or the network. Each call in the program
uses the permissions and the confirmation settings of the caller. A tool that
asks for confirmation also asks inside a program: the client gets the question
on the `code_mode` call, and the program continues after the answer. A refusal
stops only that call. The program timer stops while the user decides. On
protocol revision `2026-07-28`, the paused program stays available for 60
seconds. Read `code-mode://guide` for the program
interface and the limits. Add `?tools=native` or `?tools=code` to the endpoint
URL to show a client only the Docker tools or only `code_mode`. See
[Code Mode](https://mosquito.github.io/aiohttp-tiny-mcp/guide/code-mode.html).

Code Mode needs Python 3.11 or later. On Python 3.10 the server runs without
the tool. Set `--no-code-mode`, `DOCKER_TINY_MCP_NO_CODE_MODE=true`, or
`no_code_mode = true` in the config file to turn the tool off.

One program can run for 300 seconds by default. The time includes the wait for
a worker and the tool calls, so a program can use `exec` or `wait` with a long
`seconds` value. Set `--code-mode-timeout`, `DOCKER_TINY_MCP_CODE_MODE_TIMEOUT`,
or `code_mode_timeout` in the config file to change the limit. A timeout does
not undo the changes that the program already made.

One program can compute for 1 second between two calls by default. The limit
stops a program that does not call the server, such as an endless loop. Set
`--code-mode-turn-timeout`, `DOCKER_TINY_MCP_CODE_MODE_TURN_TIMEOUT`, or
`code_mode_turn_timeout` in the config file to change the limit.

One user can run 16 programs at the same time by default. Set
`--code-mode-user-concurrency`, `DOCKER_TINY_MCP_CODE_MODE_USER_CONCURRENCY`,
or `code_mode_user_concurrency` in the config file to change the limit.

The number of calls that one program can make is the limit of aiohttp-tiny-mcp
by default. Tool calls, resource reads, prompt requests and calls to the
`sandbox` module count. Set `--code-mode-max-calls`,
`DOCKER_TINY_MCP_CODE_MODE_MAX_CALLS`, or `code_mode_max_calls` in the config
file to change the limit. The interpreter has its own limits, which can stop a
program earlier. `sandbox.budget()` returns all of them.

The server passes each link request to nginx in one service container,
`docker-tiny-mcp-share`, so links support ranges, `ETag`, `Last-Modified`,
conditional requests and gzip for text files. The container has a read-only root, its own network,
and the volume directory of the daemon mounted read-only. It publishes a
port that Docker selects on `127.0.0.1` of the Docker host, and nginx refuses
a request without the key that the server sends. The server creates and
starts the container at startup and when a request finds it missing or
stopped. At startup it also checks that nginx answers, and logs a warning if
it does not.

By default the server must run on the Docker host. If the Docker daemon is on
another host, set where Docker publishes nginx and where the server reaches
it. Links always go to the server; these settings change only the path from
the server to nginx.

```ini
share_publish = 10.0.0.5:8081
share_upstream = https://docker-host.internal:8443
```

`share_publish` is `ADDRESS` or `ADDRESS:PORT` on the Docker host. Without a
port, Docker selects one. `share_upstream` is the URL of nginx as the server
sees it, for example a reverse proxy or a tunnel; it can have a path prefix.
Without it, the server connects to the published address. The server sends
the key in a header of each request. Protect that path with TLS, a tunnel or
a private network when the port is not on the loopback address. Set `--share-image`,
`DOCKER_TINY_MCP_SHARE_IMAGE`, or `share_image` in the config file to choose
its image, `nginx:alpine` by default. The server pulls the image if it is
missing. `share` refuses a volume that has a non-local driver or mount
options, a directory, and a path that has a symbolic link.

By default, `create` runs Docker's init as PID 1 to reap orphaned processes.
This helps when `sleep infinity` keeps the container running and `exec` starts
background services. Set `init=false` if the container command must run as
PID 1. The `docker://containers/{name}` resource reports the configured value.

Set `shm_size` on `create` to size `/dev/shm` in MiB. Docker normally uses
64 MiB when the field is omitted. The server limits explicit sizes to 1024 MiB
by default. Set `--max-shm-size`, `DOCKER_TINY_MCP_MAX_SHM_SIZE`, or
`max_shm_size` in the config file to change that limit. The container details
resource reports the size in MiB.

To reuse a prepared container, write `/AGENTS.md` at its root, stop the
container and call `commit` with an image name such as `dev-env:v1` and a
description. The image appears in `images` as `localhost/dev-env:v1`. Set
`overwrite=true` to replace an existing tag. Read `/AGENTS.md` from a new
container before using the image. The image keeps environment values and files
that may contain credentials. Mounted volume data is excluded.

Use `tag({"image":"dev-env:v1","target":"dev-env:latest"})` to give the same
image ID a second name. Both arguments use the `repository:tag` format.
The server adds `localhost/`. Set `overwrite=true` to move an existing tag.
Use `untag({"image":"dev-env:latest"})` to remove that name. Use
`remove_image` when you intend to delete the last tag and its image.

The shared SQLite state file coordinates concurrent MCP operations on the same
container or image tag. A reservation can last up to one hour after a timeout
or interrupted request. Direct commands to the Docker daemon bypass these reservations.

Resources: `docker://info`, `docker://containers`,
`docker://containers/{name}`, `docker://containers/{name}/logs`,
`docker://images`.

On MCP `2026-07-28`, clients may privately cache catalogue listings for 60
seconds and `docker://containers/{name}` for 5 seconds. File and log reads
have a cache lifetime of zero.

Prompts: `diagnose` for a container that misbehaves, `reclaim` for finding
space. Container and image names are suggested while either is filled in.

## The parts worth copying

**Handlers are plain functions.** Nothing in `tools/` knows about a registry.
Each is a coroutine over a connected `aiodocker.Docker`, so a test calls it
directly:

<!-- name: async test_readme_direct -->
```python
from docker_tiny_mcp import tools
from docker_tiny_mcp.models import ContainerFilter


async def show(client):
    listed = await tools.containers(ContainerFilter(all=True), client)
    return [item.name for item in listed.items]
```

**One file per tool, holding the whole tool.** `tools/stats.py` has the two
samples, the arithmetic between them, and the handler -- open it and there is
nothing else to find. Nothing was factored out for its own sake: a helper
moves to `daemon.py` only where a second tool calls it, which is true of six
functions in all.

```
daemon.py         what more than one tool asks the daemon
tools/            one file per tool, plus results.py
resources/        addressed rather than called
resources/templates/   the ones whose address a client fills in
```

What a tool may do is read from its signature, not from where its file sits. A
handler taking only `(args, client)` changes nothing and can ask nobody; one
taking `ex: Exchange` may put a question; one taking `policy: Policy` may
destroy something. That is one place to look, and it is in the file already.

There is no wrapper around the daemon. `aiodocker.Docker` is the connection,
the application opens one and hands it to the registry, and a handler takes it
as `client: Docker`. Several functions in `daemon.py` never see it at all -- a
container reads its own log -- which a wrapper hid.

`templates/` is apart because a fixed resource can be listed and subscribed
to, a template cannot be listed at all, and a client only discovers that
difference by failing.

`server.py` registers handlers and selects deployment restrictions.
`safety.py` checks Docker configuration at runtime in unprivileged mode:

<!-- name: async test_readme_inventory -->
```python
from aiodocker import Docker
from aiohttp_tiny_mcp import MemoryHub, MemorySessionStore, Registry

from docker_tiny_mcp.server import build

# `build` says what is offered and nothing else. Reading it is reading the
# whole surface -- the daemon is never asked anything until a tool is called.
client = Docker()
try:
    registry = build(
        Registry("docker", "0.1.0", hub=MemoryHub(), session_store=MemorySessionStore()),
        client,
    )
    assert {"containers", "logs", "exec", "write", "create"} <= set(registry.tools)
finally:
    await client.close()
```

**Asking is rationed, and the deployment sets the rate.** A server that asks
before everything is a server whose questions nobody reads -- and there is
usually a host in front of this one asking its own permission for every call,
so a second question buys only the habit of clicking through both. Four things
cut it down, in order: a policy decides which actions are worth a question at
all, a command that only reads skips confirmation by default, an answer that said "do not ask
again" is honoured, and what is left asks once.

```bash
uv run docker-tiny-mcp                      # asks only before what cannot be undone
uv run docker-tiny-mcp --confirm never      # disables default confirmations
uv run docker-tiny-mcp --confirm changes    # also asks before create, run, write and non-overwriting commit
```

Under the default, `create` and `write` do not interrupt: creating is undone
by removing, and a file written into a container goes away with it. `remove`,
`remove_image`, `remove_volume`, `untag`, `prune`, tag replacement and a command that is not merely reading do:

<!-- name: async test_readme_consent -->
```python
from docker_tiny_mcp.consent import Policy, only_reads

assert only_reads(["cat", "/etc/hosts"])
assert not only_reads(["sh", "-c", "rm -rf /"])
assert not only_reads(["find", "/app", "-delete"])

assert Policy().asks("remove") and not Policy().asks("write")
assert not Policy("never").asks("remove")
assert Policy("changes").asks("write")
```

Override the policy for any Docker tool in `[confirm]`. Set a tool to
`ask` to require approval or to `allow` to skip it. An omitted tool uses the
global mode. An explicit `exec = ask` also asks before read-only commands.
Every confirmation asks again; set a tool to `allow` to stop the questions.

```ini
[confirm]
mode = destructive
remove_volume = ask
read = allow
```

Use `--confirm-remove-volume ask` or set
`DOCKER_TINY_MCP_CONFIRM_REMOVE_VOLUME=ask` to set the same flag. Existing
`[DEFAULT]` keys named `confirm` still set the global mode.

`ex.ask` reaches a client through MRTR on `2026-07-28`, a pushed request on
`2025-11-25` and `2025-06-18`, and the tool call itself on `2025-03-26`. The
handler says one line and knows none of that.

**Failures are said in words, not status numbers.** `errors.py` translates
Docker failures. A command sent to a stopped container came
back as `DockerError: [409] container 3156cbe0b5f6... is not running`, which
names an id nobody typed and does not say what to do:

<!-- name: async test_readme_errors -->
```python
import pytest
from aiodocker.exceptions import DockerError

from docker_tiny_mcp.errors import NotRunning, clear


async def check():
    with pytest.raises(NotRunning, match="Start it first"):
        async with clear("running a command", subject="cache"):
            raise DockerError(409, "container 3156cbe0b5f6 is not running")
```

**A change reports the state that followed it.** Docker answers `start`
before the process is up, so a container that starts and dies at once would
be reported as started. Every changing tool reads the state a moment later,
and says what went differently:

<!-- name: async test_readme_outcome -->
```python
from docker_tiny_mcp import tools

done = tools.outcome("web", "start", {"Status": "exited", "ExitCode": 3}, "running")
assert done.exit_code == 3
assert "did not stay running" in done.note
```

**The application owns the connection.** `__main__.py` opens one
`aiodocker.Docker`, hands it over with `registry.provide_instance(client)`, and
closes it on the way out. No lazy opening, no second lifetime to keep in step
with the first:

```python
client = Docker(url=parser.docker_url) if parser.docker_url else Docker()
return build(registry, client, parser.confirm.policy()), storage, client
```

**State is SQLite.** `aiohttp_tiny_mcp.storage.sqlite` holds the sessions and the
events in one file, which is what several workers on one machine share. This
example used to carry its own copy of that; the package ships it now, and
`aiohttp-tiny-mcp[sqlite]` is what brings it. Across machines the same two
contracts are served by `aiohttp_tiny_mcp.storage.redis` or `.postgres`.

**The daemon's own events become notifications.** A container that dies is
published to the hub, and whoever subscribed hears about it.

## Tests

```bash
uv sync --all-groups
uv run pytest
```

They need no Docker. `tests/fake_docker.py` is an aiohttp application
answering the endpoints these tools use, so the real `aiodocker`, the real
SQLite store, the real endpoint and a real MCP client are all exercised --
only the daemon is a stand-in.

Two layers, deliberately:

- `test_functions.py` calls the handlers directly. Fast, and it says what
  broke.
- `test_reading.py`, `test_changing.py` and `test_events.py` drive a real
  client over HTTP, once per protocol revision where the revision matters.
- `test_real_daemon.py` lives one container end to end against a real daemon:
  create, wait, exec, write, read, logs, stats, events, stop, remove. It is
  skipped where Docker is not reachable, and it is what caught `since` on the
  log endpoint taking a Unix timestamp while every line it returns is dated
  RFC 3339.

To run against a real daemon instead, point the tests at it:

```bash
DOCKER_TINY_MCP_DOCKER_URL=unix:///var/run/docker.sock uv run pytest -k real
```
