"""Docker MCP tool handlers."""

from __future__ import annotations

from .commit import commit
from .container import container
from .containers import containers
from .create import create
from .create_volume import create_volume
from .events import events
from .exec import exec, exec_unprivileged
from .images import images
from .info import info
from .logs import logs
from .networks import networks
from .prune import prune
from .pull import pull
from .remove import remove
from .remove_image import remove_image
from .remove_volume import remove_volume
from .restart import restart, restart_unprivileged
from .results import outcome, settled
from .share import share
from .start import start, start_unprivileged
from .stats import stats
from .stop import stop
from .tags import tag, untag
from .upload import upload_start, upload_status
from .volumes import volumes
from .wait import wait
from .write import write, write_unprivileged

__all__ = [
    "commit",
    "container",
    "containers",
    "create",
    "create_volume",
    "events",
    "exec",
    "exec_unprivileged",
    "images",
    "info",
    "logs",
    "networks",
    "outcome",
    "prune",
    "pull",
    "remove",
    "remove_image",
    "remove_volume",
    "restart",
    "restart_unprivileged",
    "settled",
    "share",
    "start",
    "start_unprivileged",
    "stats",
    "stop",
    "tag",
    "untag",
    "upload_start",
    "upload_status",
    "volumes",
    "wait",
    "write",
    "write_unprivileged",
]
