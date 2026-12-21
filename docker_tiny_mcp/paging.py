"""Cursors for paged tool results.

A cursor holds a position in an ordered list. The server keeps no state for
it, so a cursor stays valid after a restart and on a different worker.
"""

from __future__ import annotations

import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from docker_tiny_mcp.errors import Trouble

Row = TypeVar("Row")


class BadCursor(Trouble, ValueError):
    """The cursor did not come from this tool."""

    def __init__(self) -> None:
        super().__init__(
            "the cursor is not valid. Pass `nextCursor` of the previous page unchanged, "
            "or omit `cursor` to start again."
        )


def encode(position: Any) -> str:
    """Write a position as an opaque token."""
    text = json.dumps(position, separators=(",", ":"))
    return urlsafe_b64encode(text.encode()).decode().rstrip("=")


def decode(cursor: str | None) -> Any:
    """Read a position from a token. None is the start of the list."""
    if cursor is None:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        return json.loads(urlsafe_b64decode(padded.encode()))
    except ValueError as error:
        raise BadCursor() from error


def after(
    rows: Sequence[Row], key: Callable[[Row], list[Any]], cursor: str | None, limit: int
) -> tuple[list[Row], str | None]:
    """Return one page of rows in the order of their unique keys.

    The cursor holds the key of the last row of the previous page. A row that
    was added or removed between two calls does not repeat or hide other rows.
    """
    position = decode(cursor)
    ordered = sorted(rows, key=key)
    if position is not None:
        try:
            ordered = [row for row in ordered if key(row) > position]
        except TypeError as error:
            raise BadCursor() from error
    page = ordered[:limit]
    more = len(ordered) > len(page)
    return page, encode(key(page[-1])) if more else None


def walk(
    rows: Sequence[Row],
    stamp: Callable[[Row], Any],
    cursor: str | None,
    limit: int,
    *,
    reverse: bool = False,
    keep: Callable[[Row], bool] | None = None,
    scan: int | None = None,
    more: bool = False,
) -> tuple[list[Row], str | None]:
    """Return one page of rows that are in ascending order of their stamps.

    Stamps can repeat. The cursor holds the stamp of the last examined row and
    the number of examined rows with that stamp. With `reverse`, the page
    starts at the newest row and the cursor leads to older rows.

    `keep` selects the rows to return. A row that `keep` refuses is examined
    but not returned, so a page can be empty and still have a cursor.
    `scan` is the largest number of rows to examine. Set `more` if `rows` is
    only a part of the data and the source has rows after the last one.
    """
    position = decode(cursor)
    rest = list(rows)
    if position is not None:
        try:
            at, count = position
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise BadCursor()
            if reverse:
                rest = [row for row in rest if stamp(row) <= at]
                rest = rest[: len(rest) - count] if count else rest
            else:
                rest = [row for row in rest if stamp(row) >= at][count:]
        except (TypeError, ValueError) as error:
            raise BadCursor() from error
    ordered = rest[::-1] if reverse else rest
    taken: list[Row] = []
    examined = 0
    for row in ordered if scan is None else ordered[:scan]:
        examined += 1
        if keep is None or keep(row):
            taken.append(row)
        if len(taken) == limit:
            break
    if not examined or (examined == len(ordered) and not more):
        return taken, None
    last = stamp(ordered[examined - 1])
    same = sum(1 for row in ordered[:examined] if stamp(row) == last)
    if position is not None and position[0] == last:
        same += position[1]
    return taken, encode([last, same])


__all__ = ["BadCursor", "after", "decode", "encode", "walk"]
