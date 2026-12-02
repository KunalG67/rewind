import sqlite3
from collections.abc import Collection, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from typing import Any

from rewind.storage.state import Checkpoint, DeltaRow, checkpoint_at, deltas_between


@dataclass(frozen=True, slots=True)
class Step:
    """Identify a recorded position and its source location."""

    step: int
    event_type: str
    filename: str
    line_number: int
    function_name: str
    call_depth: int
    frame_id: int


class TraceReader:
    """Read navigation data from an open SQLite trace."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def bounds(self) -> tuple[int, int]:
        """Return the first and last recorded steps."""
        row = self._one(
            "SELECT (SELECT MIN(step) FROM steps), (SELECT MAX(step) FROM steps)"
        )
        if row is None or row[0] is None:
            raise ValueError("Trace contains no recorded steps")
        return row[0], row[1]

    def position(self, step: int) -> Step:
        """Look up one recorded step."""
        row = self._one(
            """
            SELECT step, event_type, filename, line_number, function_name, call_depth, frame_id
            FROM steps WHERE step = ?
            """,
            (step,),
        )
        if row is None:
            raise ValueError(f"No recorded step {step}")
        return Step(*row)

    def checkpoint(self, step: int) -> tuple[int, Checkpoint]:
        """Read the nearest checkpoint at or before step."""
        return checkpoint_at(self._connection, step)

    def deltas(self, start: int, end: int) -> Iterator[DeltaRow]:
        """Read the steps in an incremental replay range."""
        return deltas_between(self._connection, start, end)

    def at_depth(
        self, current: Step, *, reverse: bool, shallower: bool = False
    ) -> int | None:
        """Find the closest step within the requested call depth."""
        max_depth = current.call_depth - 1 if shallower else current.call_depth
        if max_depth < 0:
            return None
        comparison, order, nearest = _direction(reverse)
        row = self._one(
            f"""
            WITH RECURSIVE depths(depth) AS (
                VALUES (?) UNION ALL SELECT depth - 1 FROM depths WHERE depth > 0
            )
            SELECT {nearest}((
                SELECT step FROM steps WHERE call_depth = depths.depth AND step {comparison} ?
                ORDER BY step {order} LIMIT 1
            )) FROM depths
            """,
            (max_depth, current.step),
        )
        return None if row is None else row[0]

    def frame_edge(self, frame_id: int, *, reverse: bool) -> int:
        """Find the frame's start or return, falling back to its first or last step."""
        _, _, nearest = _direction(reverse)
        event = "PY_START" if reverse else "PY_RETURN"
        row = self._one(
            f"""
            SELECT COALESCE(
                (SELECT {nearest}(step) FROM steps WHERE frame_id = ? AND event_type = ?),
                (SELECT {nearest}(step) FROM steps WHERE frame_id = ?)
            )
            """,
            (frame_id, event, frame_id),
        )
        assert row is not None and row[0] is not None
        return int(row[0])

    def at_breakpoint(
        self, locations: Collection[tuple[str, int]], step: int, *, reverse: bool
    ) -> int | None:
        """Find the closest line event at any given breakpoint location."""
        if not locations:
            return None
        comparison, order, nearest = _direction(reverse)
        values = ", ".join("(?, ?)" for _ in locations)
        parameters: list[str | int] = [
            value for location in locations for value in location
        ]
        parameters.append(step)
        row = self._one(
            f"""
            WITH locations(filename, line_number) AS (VALUES {values})
            SELECT {nearest}((
                SELECT step FROM steps
                WHERE event_type = 'LINE' AND filename = locations.filename
                    AND line_number = locations.line_number AND step {comparison} ?
                ORDER BY step {order} LIMIT 1
            )) FROM locations
            """,
            parameters,
        )
        return None if row is None else row[0]

    def line_steps(self, filename: str, line: int, *, limit: int = -1) -> list[int]:
        """Return recorded line events at a source location."""
        with closing(self._connection.cursor()) as cursor:
            cursor.row_factory = None
            return [
                step
                for (step,) in cursor.execute(
                    """
                    SELECT step FROM steps WHERE event_type = 'LINE' AND filename = ?
                    AND line_number = ? ORDER BY step LIMIT ?
                    """,
                    (filename, line, limit),
                )
            ]

    def _one(
        self, sql: str, parameters: Sequence[str | int] = ()
    ) -> tuple[Any, ...] | None:
        with closing(self._connection.cursor()) as cursor:
            cursor.row_factory = None
            row: tuple[Any, ...] | None = cursor.execute(sql, parameters).fetchone()
            return row


def _direction(reverse: bool) -> tuple[str, str, str]:
    return ("<", "DESC", "MAX") if reverse else (">", "ASC", "MIN")
