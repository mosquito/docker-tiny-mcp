"""What a container wrote, dated, one page at a time.

The daemon can deliver both streams at once but not labelled, so they are
read separately and merged by time -- which is the only reason a line knows
whether it was a report or a failure.

The daemon has no page parameter. It applies `tail` before `until`, so only
the newest page can use `tail`. For an older page, the server reads the log
up to the cursor and keeps the end. For a page in forward order, the server
reads from the cursor and closes the stream when the page is full.
"""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import datetime, timezone
from typing import Any

from aiodocker import Docker
from aiodocker.containers import DockerContainer
from aiodocker.multiplexed import multiplexed_result_stream
from aiohttp_tiny_mcp import Page

from docker_tiny_mcp import daemon, paging
from docker_tiny_mcp.errors import clear
from docker_tiny_mcp.models import LogLine, LogRequest, Stream

UNDATED = "~"

#: The most lines that one call examines for `contains` or for one stream.
MOST_SCANNED = 5000

STREAMS: tuple[Stream, ...] = ("stdout", "stderr")

#: The daemon stores the lines of the two streams almost in the order of their times.
#: A line can be a small distance from its position by time. `tail` and `until` use
#: the stored order, so a read asks for this many more lines and seconds.
GUARD_LINES = 256
GUARD_SECONDS = 1


def timestamped(text: str, stream: Stream) -> LogLine:
    """One line as Docker writes it with `timestamps=1`: a time, a space, the
    line. A line without one is kept, because a log is worth reading even
    where the daemon did not date it."""
    head, _, rest = text.partition(" ")
    if head.count("-") == 2 and head.count(":") >= 2:
        return LogLine(at=head, stream=stream, text=rest)
    return LogLine(at=None, stream=stream, text=text)


def stamp(line: LogLine) -> str:
    """Give the sort key of a line. A line without a time sorts after all dated lines."""
    return line.at or UNDATED


def as_epoch(text: str) -> str:
    """One log timestamp, in the seconds `since` is actually counted in.

    The daemon writes RFC 3339 with nanoseconds and reads back only a Unix
    timestamp -- `since=2026-09-13T20:30:42.897161158Z` is refused as an
    invalid number of seconds. The nanoseconds are carried across as the
    fraction, because a cursor rounded to the second repeats a whole second
    of the log on every read.
    """
    body = text.strip().rstrip("Z")
    if not body or body.replace(".", "", 1).isdigit():
        return body or "0"
    head, _, fraction = body.partition(".")
    moment = datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    seconds = int(moment.timestamp())
    return f"{seconds}.{fraction}" if fraction else str(seconds)


async def written(
    container: DockerContainer, *, stream: Stream, tty: bool, **params: Any
) -> AsyncGenerator[LogLine, None]:
    """Read one stream line by line, dated. The reader holds one frame in memory.

    A frame of the daemon is not always one line, so the reader joins the
    frames and splits the text at each line end.
    """
    query = {"stdout": stream == "stdout", "stderr": stream == "stderr", "timestamps": True}
    held = ""
    async with container.docker._query(
        f"containers/{container.id}/logs", method="GET", params={**query, **params}
    ) as response:
        async for piece in multiplexed_result_stream(response, is_tty=tty):
            *lines, held = (held + str(piece)).split("\n")
            for line in lines:
                if line.strip():
                    yield timestamped(line.rstrip("\r"), stream)
    if held.strip():
        yield timestamped(held.rstrip("\r"), stream)


async def first(lines: AsyncGenerator[LogLine, None], most: int) -> tuple[list[LogLine], bool]:
    """Read the first lines of a stream. Report if the stream has more lines."""
    found: list[LogLine] = []
    async with aclosing(lines) as reader:
        async for line in reader:
            if len(found) == most:
                return found, True
            found.append(line)
    return found, False


async def last(
    lines: AsyncGenerator[LogLine, None], most: int, until: str | None = None
) -> tuple[list[LogLine], bool]:
    """Read a stream to its end and keep the last lines that are not after `until`.

    Report if the stream had more such lines.
    """
    found: deque[LogLine] = deque(maxlen=most)
    total = 0
    async with aclosing(lines) as reader:
        async for line in reader:
            if until is None or stamp(line) <= until:
                total += 1
                found.append(line)
    return list(found), total > most


async def logs(args: LogRequest, client: Docker) -> Page[str]:
    """Read what a container wrote, one page at a time.

    The first place to look when something failed. Every line starts with its
    time. By default the newest line is first and the next page has older
    lines. To read only what is new, pass the time of the newest line as
    `since`. Set `reverse` to false to read a log from its start. Narrow a
    noisy log with `contains` rather than by reading more pages. With
    `contains` or one stream, a page can be empty and still have a cursor.
    """
    found = await daemon.find(client, args.container)
    async with clear("reading the log"):
        tty = bool(((await found.show()).get("Config") or {}).get("Tty"))
    position = paging.decode(args.cursor)
    filtered = bool(args.contains) or args.stream != "both"
    try:
        at, consumed = position if position is not None else (None, 0)
        bound = as_epoch(at) if at not in (None, UNDATED) else None
        most = (MOST_SCANNED if filtered else args.lines) + int(consumed)
    except (TypeError, ValueError) as error:
        raise paging.BadCursor() from error
    params: dict[str, Any] = {}
    if args.since:
        params["since"] = as_epoch(args.since)
    if not args.reverse and bound:
        params["since"] = bound
    held = most
    if args.reverse and bound:
        seconds, _, fraction = bound.partition(".")
        params["until"] = f"{int(seconds) + GUARD_SECONDS}.{fraction or 0}"
    if args.reverse and position is None:
        # The daemon applies `tail` before `until`, so only the newest page can use it.
        held = most + GUARD_LINES
        params["tail"] = held
    collected: list[LogLine] = []
    more = False
    async with clear("reading the log"):
        # The daemon counts `tail` across the two streams. A cursor also counts lines of
        # the two streams. Thus each page reads the two streams, also for one stream.
        for stream in STREAMS:
            reader = written(found, stream=stream, tty=tty, **params)
            if args.reverse:
                lines, cut = await last(reader, held, at if bound else None)
            else:
                lines, cut = await first(reader, most)
            collected += lines
            more = more or cut
    collected.sort(key=stamp)
    needle = (args.contains or "").lower()

    def keep(line: LogLine) -> bool:
        if args.stream != "both" and line.stream != args.stream:
            return False
        if args.since and (line.at or "") <= args.since:
            return False
        return needle in line.text.lower()

    kept, token = paging.walk(
        collected,
        stamp,
        args.cursor,
        args.lines,
        reverse=args.reverse,
        keep=keep,
        scan=most - int(consumed),
        more=more,
    )
    tagged = args.stream == "both"
    return Page(items=[line.rendered(tagged=tagged) for line in kept], next_cursor=token)
