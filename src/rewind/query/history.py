import ast
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import merge
from itertools import groupby
from typing import cast

from rewind.navigation.expressions import (
    EXPRESSION_ERRORS,
    matches_locals,
    parse_condition,
    parse_path,
    resolve_value,
)
from rewind.storage.history import children, object_ids
from rewind.storage.reader import Step, TraceReader
from rewind.storage.state import Locals, ObjectState, ReprValue, Value
from rewind.storage.values import ValueReader, encode


@dataclass(frozen=True, slots=True)
class RecordedValue:
    """Hold a historical value and its reachable object snapshots."""

    value: Value
    objects: dict[int, ObjectState]


@dataclass(frozen=True, slots=True)
class Change:
    """Describe a change observed at a step and its preceding writer location."""

    step: int
    frame_id: int | None
    kind: str
    old: RecordedValue | None
    new: RecordedValue | None
    writer: Step


@dataclass(frozen=True, slots=True)
class Call:
    """Describe one recorded invocation and its outcome."""

    frame_id: int
    function: str
    entry_step: int
    exit_step: int | None
    arguments: Locals
    objects: dict[int, ObjectState]
    return_value: ReprValue | None
    exception: ReprValue | None


@dataclass(frozen=True, slots=True)
class WriteOrigin:
    """Identify a writer and the step where its change became visible."""

    position: Step
    observed_step: int
    mutation: bool


class TraceQueries:
    """Answer whole-trace queries using an open Stage 4 trace."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._values = ValueReader(connection)
        self._reader = TraceReader(connection)
        if (
            connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'local_changes' AND type IN ('table', 'view')"
            ).fetchone()
            is None
        ):
            raise ValueError("History queries require a Stage 4 recording")
        self._end: int = connection.execute(
            "SELECT COALESCE(MAX(step), 0) FROM steps"
        ).fetchone()[0]

    def history(self, name: str, function: str | None = None) -> list[Change]:
        """Find bindings and mutations for a local name or recorded path."""
        root, path = parse_path(name)
        scoped, parameters = _scope(root, function)
        previous: dict[int, Value | None] = {}
        changes: list[Change] = []
        anchored: dict[int, tuple[int, int]] = {}
        bindings = self._connection.execute(
            f"""
            SELECT frame_id, step, writer_step, kind, value_json, object_id
            FROM local_changes WHERE {scoped} ORDER BY step, frame_id
            """,
            parameters,
        )
        for frame, step, writer, kind, payload, object_id in bindings:
            before = previous.get(frame)
            after = _value(payload)
            previous[frame] = after
            if kind == "removed":
                continue
            old = self._snapshot(before, step - 1, root, path)
            new = self._snapshot(after, step, root, path)
            if isinstance(path, ast.Name) or old != new:
                changes.append(
                    Change(step, frame, kind, old, new, self._reader.position(writer))
                )
            if object_id is not None:
                anchored.setdefault(object_id, (step, frame))

        if isinstance(path, ast.Name):
            intervals = self._connection.execute(
                f"""
                SELECT l.step, MIN(COALESCE((
                    SELECT MIN(next.step) - 1 FROM local_changes AS next
                    WHERE next.frame_id = l.frame_id AND next.name = l.name AND next.step > l.step
                ), ?), COALESCE(i.exit_step, ?)), l.frame_id, l.object_id
                FROM local_changes AS l LEFT JOIN invocations AS i USING (frame_id)
                WHERE {_scope(root, function, prefix="l.")[0]} AND l.object_id IS NOT NULL
                """,
                (self._end, self._end, *parameters),
            )
            for start, end, frame, object_id in intervals:
                changes.extend(
                    self._mutations(object_id, start, end, frame, root, path)
                )
        else:
            for object_id, (start, frame) in anchored.items():
                changes.extend(
                    self._mutations(object_id, start, self._end, frame, root, path)
                )
        return sorted(changes, key=lambda change: (change.step, change.frame_id or 0))

    def object_history(self, object_id: int | str) -> list[Change]:
        """Follow one object identity or a local attribute or index path."""
        if isinstance(object_id, str):
            return self.history(object_id)
        if not 1 <= object_id < 2**63:
            raise ValueError("Object ID must be a positive SQLite integer")
        return list(self._mutations(object_id, 0, self._end, None, "", None))

    def first(self, condition: str, function: str | None = None) -> Step | None:
        """Find the earliest step satisfying a condition over visible locals."""
        return self._find(condition, function, reverse=False)

    def last(self, condition: str, function: str | None = None) -> Step | None:
        """Find the latest step satisfying a condition over visible locals."""
        return self._find(condition, function, reverse=True)

    def calls(self, function: str, where: str | None = None) -> list[Call]:
        """Find invocations of a function, optionally filtering their entry arguments."""
        condition = parse_condition(where) if where is not None else None
        rows = self._connection.execute(
            """
            SELECT frame_id, entry_step, exit_step, arguments_json, return_json, exception_json
            FROM invocations WHERE function_name = ? ORDER BY entry_step
            """,
            (function,),
        )
        calls: list[Call] = []
        for frame, entry, exit_, arguments, result, exception in rows:
            locals_ = cast("Locals", self._values.load(arguments))
            objects = self._graph(object_ids(list(locals_.values())), entry)
            if condition is None or _matches(condition, locals_, objects):
                calls.append(
                    Call(
                        frame,
                        function,
                        entry,
                        exit_,
                        locals_,
                        objects,
                        None
                        if result is None
                        else cast("ReprValue", self._values.load(result)),
                        None
                        if exception is None
                        else cast("ReprValue", self._values.load(exception)),
                    )
                )
        return calls

    def writer(self, name: str, step: int) -> Step | None:
        """Find the last writer of the visible value as of a step."""
        origin = self.write_origin(name, step)
        return None if origin is None else origin.position

    def write_origin(
        self, name: str, step: int, *, frame_id: int | None = None
    ) -> WriteOrigin | None:
        """Find the writer and observation step in the selected frame."""
        root, path = parse_path(name)
        if not 1 <= step <= self._end:
            raise ValueError(f"No recorded step {step}")
        frame = self._reader.position(step).frame_id if frame_id is None else frame_id
        binding = self._binding(frame, root, step)
        if binding is None:
            return None
        start, writer, payload, object_id = binding
        raw = _value(payload)
        if self._snapshot(raw, step, root, path) is None:
            return None
        if object_id is not None:
            ids = self._descendants({object_id})
            lower = start
            if (
                not isinstance(path, ast.Name)
                and self._reader.position(start).event_type == "PY_START"
            ):
                lower = 1
            for changed, origin in self._versions(ids, lower, step, reverse=True):
                before = self._snapshot(raw, changed - 1, root, path)
                after = self._snapshot(raw, changed, root, path)
                if before == after:
                    continue
                if changed < start and before is None:
                    previous = self._snapshot(raw, changed - 1, root, None)
                    if previous is None or object_id not in previous.objects:
                        continue
                if after is not None:
                    return WriteOrigin(self._reader.position(origin), changed, True)
        return WriteOrigin(self._reader.position(writer), start, False)

    def _binding(
        self, frame_id: int, name: str, step: int
    ) -> tuple[int, int, str | None, int | None] | None:
        row: tuple[int, int, str | None, int | None] | None = self._connection.execute(
            """
            SELECT step, writer_step, value_json, object_id FROM local_changes
            WHERE frame_id = ? AND name = ? AND step <= ? ORDER BY step DESC LIMIT 1
            """,
            (frame_id, name, step),
        ).fetchone()
        return row

    def _mutations(
        self,
        object_id: int,
        start: int,
        end: int,
        frame: int | None,
        root: str,
        path: ast.expr | None,
    ) -> Iterator[Change]:
        raw: Value = {"object_id": object_id}
        for step, writer in self._versions(self._descendants({object_id}), start, end):
            old = self._snapshot(raw, step - 1, root, path)
            new = self._snapshot(raw, step, root, path)
            if old != new:
                kind = "bound" if old is None else "mutated"
                yield Change(step, frame, kind, old, new, self._reader.position(writer))

    def _snapshot(
        self, value: Value | None, step: int, root: str, path: ast.expr | None
    ) -> RecordedValue | None:
        if value is None:
            return None
        roots = object_ids([value])
        objects = self._graph(roots, step)
        if roots - objects.keys():
            return None
        if path is not None and not isinstance(path, ast.Name):
            try:
                value = resolve_value(path, {root: value}, objects)
            except EXPRESSION_ERRORS:
                return None
            selected = object_ids([value])
            reachable: dict[int, ObjectState] = {}
            while selected:
                object_id = selected.pop()
                if object_id not in reachable:
                    reachable[object_id] = objects[object_id]
                    selected.update(children(objects[object_id]) - reachable.keys())
            objects = reachable
        return RecordedValue(value, objects)

    def _graph(self, pending: set[int], step: int) -> dict[int, ObjectState]:
        objects: dict[int, ObjectState] = {}
        seen: set[int] = set()
        while pending:
            object_id = pending.pop()
            if object_id in seen:
                continue
            seen.add(object_id)
            row = self._connection.execute(
                """
                SELECT value_json FROM object_changes
                WHERE object_id = ? AND step <= ? ORDER BY step DESC LIMIT 1
                """,
                (object_id, step),
            ).fetchone()
            if row is not None:
                value = cast("ObjectState", self._values.load(row[0]))
                objects[object_id] = value
                pending.update(children(value) - seen)
        return objects

    def _descendants(self, roots: set[int]) -> set[int]:
        if not roots:
            return set()
        return {
            object_id
            for (object_id,) in self._connection.execute(
                """
                WITH RECURSIVE reachable(id) AS (
                    SELECT value FROM json_each(?)
                    UNION
                    SELECT e.child_id FROM reachable AS r JOIN object_edges AS e ON e.parent_id = r.id
                )
                SELECT id FROM reachable
                """,
                (encode(sorted(roots)),),
            )
        }

    def _versions(
        self, ids: set[int], start: int, end: int, *, reverse: bool = False
    ) -> Iterator[tuple[int, int]]:
        order = "DESC" if reverse else "ASC"
        streams = [
            self._connection.execute(
                f"""
                SELECT step, writer_step FROM object_changes
                WHERE object_id = ? AND step > ? AND step <= ? ORDER BY step {order}
                """,
                (object_id, start, end),
            )
            for object_id in ids
        ]
        for event, _ in groupby(merge(*streams, reverse=reverse)):
            yield event

    def _find(self, source: str, function: str | None, *, reverse: bool) -> Step | None:
        condition = parse_condition(source)
        names = sorted(
            {node.id for node in ast.walk(condition) if isinstance(node, ast.Name)}
        )
        previous: tuple[Locals, dict[int, ObjectState]] | None = None
        for candidate in self._candidates(names, function, reverse=reverse):
            position = self._reader.position(candidate)
            if function is not None and position.function_name != function:
                continue
            locals_: Locals = {}
            for name in names:
                binding = self._binding(position.frame_id, name, candidate)
                if binding is not None and (value := _value(binding[2])) is not None:
                    locals_[name] = value
            objects = self._graph(object_ids(list(locals_.values())), candidate)
            if previous != (locals_, objects):
                if _matches(condition, locals_, objects):
                    return position
                previous = locals_, objects
        return None

    def _candidates(
        self, names: list[str], function: str | None, *, reverse: bool
    ) -> Iterator[int]:
        order = "DESC" if reverse else "ASC"
        edge = "end_step" if reverse else "start_step"
        # A reverse match belongs at the last step before the next value change.
        adjustment = 1 if reverse else 0
        scope = "WHERE function_name = ?" if function is not None else ""
        spans = self._connection.execute(
            f"SELECT {edge} FROM frame_spans {scope} ORDER BY start_step {order}",
            (function,) if function is not None else (),
        )
        streams: list[Iterator[int]] = [(step for (step,) in spans)]
        roots: set[int] = set()
        for name in names:
            scoped, parameters = _scope(name, function, prefix="l.")
            rows = self._connection.execute(
                f"""
                SELECT l.step - ? FROM local_changes AS l JOIN steps AS s ON s.step = l.step
                WHERE {scoped} AND l.frame_id = s.frame_id ORDER BY l.step {order}
                """,
                (adjustment, *parameters),
            )
            streams.append(step for (step,) in rows)
            roots.update(
                object_id
                for (object_id,) in self._connection.execute(
                    f"SELECT DISTINCT object_id FROM local_changes AS l WHERE {scoped} AND l.object_id IS NOT NULL",
                    parameters,
                )
            )
        streams.append(
            (
                step - adjustment
                for step, _ in self._versions(
                    self._descendants(roots), 0, self._end, reverse=reverse
                )
            )
        )
        for step, _ in groupby(merge(*streams, reverse=reverse)):
            if step > 0:
                yield step


def _scope(
    name: str, function: str | None, *, prefix: str = ""
) -> tuple[str, tuple[str, ...]]:
    sql = f"{prefix}name = ?"
    if function is not None:
        return f"{sql} AND {prefix}function_name = ?", (name, function)
    return sql, (name,)


def _value(payload: str | None) -> Value | None:
    return None if payload is None else cast("Value", json.loads(payload))


def _matches(
    condition: ast.expr, locals_: Locals, objects: dict[int, ObjectState]
) -> bool:
    try:
        return matches_locals(condition, locals_, objects)
    except EXPRESSION_ERRORS:
        return False
