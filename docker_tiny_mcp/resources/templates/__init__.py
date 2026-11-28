"""Resource templates with handler arguments supplied by URI variables."""

from __future__ import annotations

from .container import container
from .file import FILE_URI, file, file_unprivileged
from .logs import logs

__all__ = [
    "FILE_URI",
    "container",
    "file",
    "file_unprivileged",
    "logs",
]
