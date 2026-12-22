"""Tool argument and result models. Results report truncation and observed post-action state."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from aiohttp_tiny_mcp import Text
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Stream = Literal["stdout", "stderr"]
MIB = 1024**2


class Nothing(BaseModel):
    """No arguments."""


class ContainerFilter(BaseModel):
    all: bool = Field(
        False,
        description="Include stopped containers. False lists only running ones.",
    )
    name: str | None = Field(
        None,
        description="Keep only containers whose name contains this text.",
    )
    limit: int = Field(50, ge=1, le=500, description="Most containers in one page.")
    cursor: str | None = Field(
        None, description="`nextCursor` of the previous page. Omit it for the first page."
    )


class ContainerRef(BaseModel):
    container: str = Field(
        description="Container name or id. A short id prefix is enough.",
    )


class ContainerName(BaseModel):
    """Arguments supplied by docker://containers/{name} templates."""

    name: str


class ContainerFile(ContainerName):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
    path: str = Field(description="Absolute path inside the container.")


class StopRequest(ContainerRef):
    seconds: int = Field(10, ge=0, le=600, description="How long to wait before killing it.")


class RemoveRequest(ContainerRef):
    force: bool = Field(False, description="Remove it even while it runs.")
    volumes: bool = Field(False, description="Remove its anonymous volumes too.")


class LogRequest(ContainerRef):
    lines: int = Field(100, ge=1, le=5000, description="Most lines in one page.")
    stream: Literal["both", "stdout", "stderr"] = Field("both", description="Which stream to read.")
    since: str | None = Field(
        None,
        description=(
            "Read only what was written after this time. Pass the time of the "
            "newest line of an earlier read to see what is new since then."
        ),
    )
    contains: str | None = Field(
        None, description="Keep only lines holding this text. Case is ignored."
    )
    reverse: bool = Field(
        True,
        description=(
            "True reads from the newest line to older lines. False reads from the "
            "oldest line, or from `since`, to newer lines."
        ),
    )
    cursor: str | None = Field(
        None, description="`nextCursor` of the previous page. Omit it for the first page."
    )


class ExecRequest(ContainerRef):
    command: list[str] = Field(
        description='The command and its arguments, already split: ["ls", "-la", "/"].',
    )
    seconds: int = Field(
        30,
        ge=1,
        le=600,
        description="How long to let it run before giving up on it.",
    )
    workdir: str | None = Field(None, description="Directory to run it in.")
    user: str | None = Field(None, description='Who to run it as, such as "postgres".')


class ReadRequest(ContainerRef):
    path: str = Field(description="Absolute path inside the container.")


class WriteRequest(ContainerRef):
    path: str = Field(description="Absolute path to write, inside the container.")
    content: Text = Field(description="What the file is to hold. It replaces what is there.")
    mode: str = Field("644", description="Permission bits, as three or four octal digits.")


class Written(BaseModel):
    container: str
    path: str
    size_bytes: int
    note: str | None = None


class CreateLimits(BaseModel, frozen=True):
    max_shm_size: int = Field(1024, ge=1, le=(2**63 - 1) // MIB, strict=True)


DEFAULT_CREATE_LIMITS = CreateLimits()


class CreateOptions(BaseModel):
    """Container creation options; only image is required."""

    image: str = Field(description='Image to run, such as "redis:7-alpine".')
    name: str | None = Field(None, description="What to call it. Docker invents one otherwise.")
    command: list[str] | None = Field(
        None,
        description="What to run instead of the image's own command, already split.",
    )
    environment: dict[str, str] = Field(
        default_factory=dict, description="Variables to set inside it."
    )
    ports: list[str] = Field(
        default_factory=list,
        description='Ports to publish, as "host:container" or "host:container/udp".',
    )
    volumes: list[str] = Field(
        default_factory=list,
        description='Paths to mount, as "/on/host:/in/container" or with ":ro" appended.',
    )
    restart: Literal["no", "on-failure", "always", "unless-stopped"] = Field(
        "no", description="Whether the daemon starts it again after it stops."
    )
    init: bool = Field(
        True,
        description=(
            "Run Docker's init as PID 1 to reap orphaned processes. Enable this when a "
            "command such as sleep infinity will run daemons through exec. Set false "
            "if the command must run as PID 1."
        ),
    )
    shm_size: int | None = Field(
        None,
        gt=0,
        strict=True,
        description="Size of /dev/shm in MiB. Omit to use the Docker default.",
    )
    workdir: str | None = Field(None, description="Directory its command starts in.")
    user: str | None = Field(None, description="Who its command runs as.")
    pull: Literal["missing", "always", "never"] = Field(
        "missing", description="When to download the image first."
    )
    start: bool = Field(True, description="Start it once created.")


class CreateRequest(CreateOptions):
    network: str | None = Field(None, description="Network to join. Otherwise the default one.")


class FixedNetworkCreateRequest(CreateOptions):
    model_config = ConfigDict(extra="forbid")


VOLUME_NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"

NamedVolume = Annotated[
    str,
    StringConstraints(pattern=rf"^{VOLUME_NAME}:/[^:\x00\r\n]+(?::ro|:rw)?$"),
]


class UnprivilegedCreateRequest(FixedNetworkCreateRequest):
    volumes: list[NamedVolume] = Field(
        default_factory=list,
        description=(
            'Named volumes only: "data:/data" or "data:/data:ro". '
            "Missing volumes are created with the local driver. Host paths are forbidden."
        ),
    )


def require_command(schema: dict[str, Any]) -> None:
    """Show `command` as a required list in the schema of `run`."""
    described = schema["properties"]["command"]
    schema["properties"]["command"] = {
        "type": "array",
        "items": {"type": "string"},
        "title": described.get("title", "Command"),
        "description": "The command and its arguments, already split.",
    }
    schema["required"] = [*schema.get("required", []), "command"]


class RunOptions(BaseModel):
    """What `run` adds to the arguments of `create`. Use it with a create model."""

    model_config = ConfigDict(json_schema_extra=require_command)

    seconds: int | None = Field(
        None,
        ge=1,
        description=(
            "Stop the container after this time. Without it, the command has no time limit."
        ),
    )

    @model_validator(mode="after")
    def runs_one_command(self) -> RunOptions:
        """Refuse the arguments with which the container cannot run one command to its end."""
        if not getattr(self, "command", None):
            raise ValueError("command is required: `run` runs one command in a new container")
        if not getattr(self, "start", True):
            raise ValueError("`run` always starts the container; use `create` with start=false")
        if getattr(self, "restart", "no") != "no":
            raise ValueError(
                "`run` needs restart=no: a container that starts again does not end its task"
            )
        return self


class RunRequest(RunOptions, CreateRequest):
    pass


class FixedNetworkRunRequest(RunOptions, FixedNetworkCreateRequest):
    pass


class UnprivilegedRunRequest(RunOptions, UnprivilegedCreateRequest):
    pass


class VolumeRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=rf"^{VOLUME_NAME}$", description="Name of the Docker volume.")


class CreateVolumeRequest(VolumeRef):
    description: Text = Field(min_length=1, description="What the volume holds or is for.")


class ShareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    volume: str = Field(pattern=rf"^{VOLUME_NAME}$", description="Name of the Docker volume.")
    path: str = Field(
        min_length=1,
        pattern=r"^[^\x00]+$",
        description=(
            "Path of the file from the root of the volume, such as report/index.html. "
            "This is not the path at which a container mounts the volume."
        ),
    )
    mime_type: str | None = Field(
        None,
        pattern=r"^[\w.+-]+/[\w.+-]+(;[^\r\n]*)?$",
        description="Content type of the file. Omit it to derive the type from the file name.",
    )
    ttl_seconds: int = Field(
        3600, ge=60, le=86400, description="How long the link works, in seconds."
    )


class WaitRequest(ContainerRef):
    state: Literal["running", "exited", "healthy"] = Field(
        description="What to wait for it to become."
    )
    seconds: int = Field(30, ge=1, le=600, description="How long to wait before giving up.")


class ImageFilter(BaseModel):
    reference: str | None = Field(
        None, description='Keep only images matching this, such as "postgres*".'
    )
    unused: bool = Field(
        False, description="Keep only images no container uses. What is safe to remove."
    )
    limit: int = Field(100, ge=1, le=500, description="Most images in one page.")
    cursor: str | None = Field(
        None, description="`nextCursor` of the previous page. Omit it for the first page."
    )


class ImageRef(BaseModel):
    image: str = Field(description='Image name, tag or id, such as "redis:7-alpine".')
    force: bool = Field(
        False, description="Remove it although a stopped container still refers to it."
    )


class PullRequest(BaseModel):
    image: str = Field(description='Image to pull, such as "redis:7-alpine".')


LocalImageTag = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$"
    ),
]


class UntagRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image: LocalImageTag = Field(
        description="Local repository and tag. Omit the localhost/ prefix."
    )


class TagRequest(UntagRequest):
    target: LocalImageTag = Field(description="New repository and tag. Omit the localhost/ prefix.")
    overwrite: bool = Field(False, description="Allow the target to refer to a different image.")


class CommitRequest(ContainerRef):
    model_config = ConfigDict(extra="forbid")

    image: LocalImageTag = Field(
        description='Repository and tag, such as "dev-env:v1". The server adds "localhost/".',
    )
    description: Text = Field(min_length=1, description="What this image contains and is for.")
    overwrite: bool = Field(False, description="Allow replacing an existing tag.")


class Committed(BaseModel):
    id: str
    image: str
    note: str


class PruneRequest(BaseModel):
    what: Literal["containers", "images", "volumes", "networks"] = Field(
        description="Which kind of unused thing to remove."
    )
    dangling_only: bool = Field(
        True,
        description=(
            "For images: remove only untagged ones. False removes every image "
            "no container uses, which is far more."
        ),
    )


# Arguments of `prune` when the server fixes the network. It does not offer networks.
# It is not a subclass of PruneRequest, because a subclass cannot narrow a field type.
class FixedNetworkPruneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: Literal["containers", "images", "volumes"] = Field(
        description="Which kind of unused thing to remove."
    )
    dangling_only: bool = Field(
        True,
        description=(
            "For images: remove only untagged ones. False removes every image "
            "no container uses, which is far more."
        ),
    )


class NameFilter(BaseModel):
    name: str | None = Field(None, description="Keep only those whose name contains this text.")
    limit: int = Field(100, ge=1, le=500, description="Most rows in one page.")
    cursor: str | None = Field(
        None, description="`nextCursor` of the previous page. Omit it for the first page."
    )


class EventFilter(BaseModel):
    seconds: int = Field(
        300, ge=1, le=86_400, description="How far back to look, in seconds from now."
    )
    container: str | None = Field(None, description="Match a container by exact name or ID prefix.")
    limit: int = Field(100, ge=1, le=1000, description="Most events in one page.")
    reverse: bool = Field(
        True,
        description=(
            "True reads from the newest event to older events. False reads from "
            "the oldest event in the window to newer events."
        ),
    )
    cursor: str | None = Field(
        None, description="`nextCursor` of the previous page. Omit it for the first page."
    )


class Container(BaseModel):
    """One container, as much as is worth knowing without asking again."""

    id: str = Field(description="Short id, twelve characters.")
    name: str
    image: str
    state: str = Field(description="running, exited, paused, created, restarting or dead.")
    status: str = Field(description="Human wording, such as 'Up 3 hours'.")
    ports: list[str] = Field(default_factory=list, description="Published ports.")


class Containers(BaseModel):
    """Every container, for the `docker://containers` resource."""

    containers: list[Container]
    shown: int = Field(description="How many are listed here.")
    total: int = Field(description="How many matched, before the limit.")


class ContainerDetail(BaseModel):
    """Container inspect details; unlike list data, inspect has no human-readable status field."""

    id: str = Field(description="Short id, twelve characters.")
    name: str
    image: str
    state: str = Field(description="running, exited, paused, created, restarting or dead.")
    ports: list[str] = Field(default_factory=list, description="Published ports.")
    created: str = Field(description="When it was created, ISO-8601.")
    started: str | None = Field(None, description="When it last started, ISO-8601.")
    finished: str | None = Field(None, description="When it last stopped, ISO-8601.")
    command: str = Field(description="What it runs, quoted as a shell would.")
    restart_count: int
    restart_policy: str = Field("no", description="What the daemon does after it stops.")
    init: bool | None = Field(None, description="Use Docker init. Null means the daemon default.")
    shm_size: float | None = Field(None, description="Size of /dev/shm in MiB.")
    health: str | None = Field(None, description="healthy, unhealthy, starting, or absent.")
    exit_code: int | None = Field(None, description="Set once it has stopped.")
    error: str | None = None
    compose: str | None = Field(
        None,
        description='Its place in a Compose project, as "project/service", where it has one.',
    )
    networks: list[str] = Field(default_factory=list)
    mounts: list[str] = Field(default_factory=list, description="Source:destination pairs.")
    environment: list[str] = Field(
        default_factory=list, description="Names only. Values are not reported."
    )


class Image(BaseModel):
    id: str
    tags: list[str]
    size_mb: float
    created: str = Field(description="When it was built, ISO-8601.")
    description: str = ""
    used_by: list[str] = Field(
        default_factory=list,
        description="Containers holding it, running or not. Empty means safe to remove.",
    )


class Images(BaseModel):
    """Every image, for the `docker://images` resource."""

    images: list[Image]
    total: int
    reclaimable_mb: float = Field(0.0, description="Size of the listed images no container uses.")


class Network(BaseModel):
    id: str
    name: str
    driver: str
    scope: str
    subnets: list[str] = Field(default_factory=list)
    containers: list[str] = Field(default_factory=list, description="What is attached.")


class Volume(BaseModel):
    name: str
    driver: str
    mountpoint: str
    created: str | None = None
    description: str = ""
    used_by: list[str] = Field(
        default_factory=list, description="Containers mounting it. Empty means safe to remove."
    )


class CreatedVolume(BaseModel):
    name: str
    description: str


class Shared(BaseModel):
    url: str = Field(description="Link to give to the user. It needs no authentication.")
    volume: str
    path: str
    mime_type: str
    size_bytes: int
    expires: str = Field(description="When the link stops working.")


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    volume: str = Field(pattern=rf"^{VOLUME_NAME}$", description="Name of the Docker volume.")
    path: str = Field(
        min_length=1,
        pattern=r"^[^\x00]+$",
        description=(
            "Path of the file from the root of the volume, such as input/photo.jpg. "
            "This is not the path at which a container mounts the volume."
        ),
    )
    size_bytes: int = Field(ge=0, description="Size of the file in bytes.")
    sha256: str | None = Field(
        None,
        pattern=r"^[0-9a-fA-F]{64}$",
        description="SHA-256 digest of the file in hexadecimal. The server checks it if given.",
    )


class UploadStarted(BaseModel):
    upload_id: str = Field(description="Give it to `upload_status` to read the result.")
    url: str = Field(description="Send the bytes of the file here. It needs no authentication.")
    method: str = "POST"
    headers: dict[str, str] = Field(description="Headers to send with the request.")
    hint: str = Field(
        description="A curl command that sends the file. Replace FILE with the path of the file."
    )
    expires_at: str = Field(description="When the link stops working.")


class UploadRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_id: str = Field(min_length=1, description="The `upload_id` that `upload_start` gave.")


class UploadStatus(BaseModel):
    upload_id: str
    state: str = Field(
        description=(
            "`pending`: no request came. `receiving`: the request is in progress. "
            "`ready`: the file is in the volume. `failed`: the request did not give "
            "the file. `expired`: no request came in time."
        )
    )
    volume: str
    path: str
    size_bytes: int
    sha256: str | None = Field(
        description="Digest of the received file if the state is `ready`, else the expected one."
    )
    error: str | None = Field(None, description="Why the upload failed.")


class LogLine(BaseModel):
    """Internal timestamped stream line used to merge stdout and stderr."""

    at: str | None = None
    stream: Stream
    text: str

    def rendered(self, *, tagged: bool) -> str:
        """Render a log line as text."""
        stamp = f"{self.at} " if self.at else ""
        mark = f"{'err' if self.stream == 'stderr' else 'out'} " if tagged else ""
        return f"{stamp}{mark}{self.text}"


class Executed(BaseModel):
    """Command output and exit status, with stdout and stderr kept separate."""

    container: str
    command: str
    exit_code: int = Field(description="Zero is success. -1 means it never ran.")
    stdout: str
    stderr: str
    truncated: bool = Field(False, description="True where the output was too long to return.")
    timed_out: bool = Field(
        False,
        description="True where it outlasted `seconds`. It may still be running inside.",
    )


class Done(BaseModel):
    """Observed state after an action, including exit code and notes on unexpected outcomes."""

    container: str
    action: str
    state: str = Field(description="The state it is in now.")
    exit_code: int | None = Field(None, description="Set where it is stopped.")
    health: str | None = Field(None, description="healthy, unhealthy, starting, or absent.")
    note: str | None = Field(None, description="What went differently, where anything did.")


class Created(BaseModel):
    id: str = Field(description="Short id, twelve characters.")
    name: str
    image: str
    state: str
    ports: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list, description="What the daemon objected to.")
    note: str | None = None


class Ran(BaseModel):
    """The result of a `run` task. Read the output of the command with `logs`."""

    container: str = Field(description="Name of the container. Pass it to `logs` for the output.")
    id: str = Field(description="Short id, twelve characters.")
    exit_code: int = Field(description="Exit code of the command.")
    timed_out: bool = Field(
        False, description="True where the server stopped the container at its time limit."
    )


class Stats(BaseModel):
    """Current resource use, with rates calculated from two counter samples."""

    container: str
    cpu_percent: float = Field(description="Of one core. 200 means two cores are busy.")
    memory_mb: float = Field(
        description="In use without the inactive file cache, as `docker stats` counts it."
    )
    memory_limit_mb: float = Field(
        description="The limit of the container, or the host memory that the daemon reports."
    )
    memory_percent: float = Field(description="`memory_mb` as a part of `memory_limit_mb`.")
    net_rx_mb: float = Field(description="Received since it started.")
    net_tx_mb: float = Field(description="Sent since it started.")
    block_read_mb: float
    block_write_mb: float
    pids: int = Field(description="Processes running inside it.")


class Event(BaseModel):
    at: str = Field(description="When it happened, ISO-8601.")
    kind: str = Field(description="container, image, network, volume or daemon.")
    action: str = Field(description="start, die, destroy, pull, and so on.")
    subject: str = Field(description="Name of what it happened to.")
    exit_code: int | None = Field(None, description="Set on a container that died.")


class Pruned(BaseModel):
    what: str
    removed: list[str] = Field(default_factory=list)
    reclaimed_mb: float


class Info(BaseModel):
    """The daemon itself."""

    endpoint: str = Field(description="Where this server found it.")
    version: str
    api_version: str
    os: str
    architecture: str
    containers_running: int
    containers_total: int
    images: int


def short(value: str) -> str:
    """Twelve characters of an id, the length Docker's own output uses."""
    return value[:12]


def port_list(raw: Any) -> list[str]:
    """Published ports, as one readable string each."""
    published: list[str] = []
    for port in raw or []:
        if not isinstance(port, dict):
            continue
        public = port.get("PublicPort")
        private = port.get("PrivatePort")
        kind = port.get("Type", "tcp")
        if public:
            published.append(f"{port.get('IP', '0.0.0.0')}:{public}->{private}/{kind}")
        elif private:
            published.append(f"{private}/{kind}")
    return published
