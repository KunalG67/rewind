import sqlite3

from rewind.storage.state import (
    FrameDelta,
    FrameState,
    Locals,
    ObjectState,
    ReprValue,
    Value,
)
from rewind.storage.values import ValueCatalog, encode

HISTORY_SCHEMA = """
CREATE TABLE local_data (
    frame_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    step INTEGER NOT NULL,
    function_name TEXT NOT NULL,
    writer_step INTEGER NOT NULL,
    kind TEXT NOT NULL,
    value_id INTEGER REFERENCES trace_values (id),
    object_id INTEGER,
    PRIMARY KEY (frame_id, name, step)
) WITHOUT ROWID;
CREATE VIEW local_changes AS
SELECT l.frame_id, l.name, l.step, l.function_name, l.writer_step, l.kind,
    CASE WHEN l.object_id IS NOT NULL THEN json_object('object_id', l.object_id)
        WHEN v.id IS NOT NULL THEN json_object('type', v.type, 'repr', v.representation)
    END AS value_json, l.object_id
FROM local_data AS l LEFT JOIN trace_values AS v ON v.id = l.value_id;
CREATE TABLE object_changes (
    object_id INTEGER NOT NULL,
    step INTEGER NOT NULL,
    writer_step INTEGER NOT NULL,
    value_json TEXT NOT NULL,
    PRIMARY KEY (object_id, step)
) WITHOUT ROWID;
CREATE TABLE object_edges (
    parent_id INTEGER NOT NULL,
    child_id INTEGER NOT NULL,
    PRIMARY KEY (parent_id, child_id)
) WITHOUT ROWID;
CREATE TABLE invocations (
    frame_id INTEGER PRIMARY KEY,
    function_name TEXT NOT NULL,
    entry_step INTEGER NOT NULL,
    arguments_json TEXT NOT NULL,
    exit_step INTEGER,
    return_json TEXT,
    exception_json TEXT
);
CREATE TABLE call_sites (
    frame_id INTEGER PRIMARY KEY REFERENCES invocations (frame_id),
    caller_step INTEGER,
    line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    column_number INTEGER NOT NULL,
    end_column INTEGER NOT NULL,
    positional_count INTEGER NOT NULL,
    positional_only INTEGER NOT NULL
);
CREATE TABLE frame_spans (
    start_step INTEGER PRIMARY KEY,
    end_step INTEGER NOT NULL,
    frame_id INTEGER NOT NULL,
    function_name TEXT NOT NULL
);
"""
HISTORY_INDEXES = (
    "CREATE INDEX local_changes_name ON local_data (name, step, frame_id)",
    "CREATE INDEX local_changes_function ON local_data (name, function_name, step, frame_id)",
    "CREATE INDEX local_changes_step ON local_data (step)",
    (
        "CREATE INDEX local_changes_objects ON local_data (name, function_name, object_id) "
        "WHERE object_id IS NOT NULL"
    ),
    "CREATE INDEX invocations_function ON invocations (function_name, entry_step)",
    "CREATE INDEX call_sites_caller ON call_sites (caller_step)",
    "CREATE INDEX frame_spans_function ON frame_spans (function_name, start_step)",
)

type SourceSpan = tuple[int, int, int, int]
type CallSite = tuple[int, SourceSpan, int, int]


def object_ids(values: list[Value]) -> set[int]:
    """Find object references in a collection of shallow values."""
    return {
        object_id
        for value in values
        if isinstance(object_id := value.get("object_id"), int)
    }


def children(value: ObjectState) -> set[int]:
    """Find directly referenced object IDs in a shallow object snapshot."""
    references: set[int] = set()
    for item in value["items"]:
        references.update(object_ids(item if isinstance(item, list) else [item]))
    for entry in value.get("attributes", []):
        references.update(object_ids(entry))
    return references


def reachable_objects(
    value: Value, objects: dict[int, ObjectState]
) -> dict[int, ObjectState]:
    """Collect the recorded object graph reachable from one value."""
    pending = object_ids([value])
    result: dict[int, ObjectState] = {}
    while pending:
        object_id = pending.pop()
        result[object_id] = objects[object_id]
        pending.update(children(result[object_id]) - result.keys())
    return result


class HistoryIndex:
    """Batch indexed history rows alongside the replay data."""

    def __init__(self, values: ValueCatalog) -> None:
        self._values = values
        self._locals: list[
            tuple[int, str, int, str, int, str, int | None, int | None]
        ] = []
        self._objects: list[tuple[int, int, int, str]] = []
        self._edges: set[tuple[int, int]] = set()
        self._known_edges: set[tuple[int, int]] = set()
        self._entries: list[tuple[int, str, int, str]] = []
        self._sites: list[tuple[int, int | None, int, int, int, int, int, int]] = []
        self._exits: list[tuple[int, str | None, str | None, int]] = []
        self._spans: list[tuple[int, int, int, str]] = []
        self._last_step: dict[int, int] = {}
        self._previous: dict[object, int] = {}
        self._span: tuple[int, int, str] | None = None

    def observe(
        self,
        step: int,
        frames: list[FrameState],
        deltas: dict[str, FrameDelta],
        versions: dict[str, ObjectState],
        thread: object,
    ) -> str | None:
        """Index bindings and return metadata needed for replay."""
        writer_step = self._previous.get(thread, step)
        self._previous[thread] = step
        top = frames[-1]
        top_id = top["frame_id"]
        self._last_step[top_id] = step
        if self._span is None or self._span[1] != top_id:
            self._close_span(step - 1)
            self._span = step, top_id, top["function_name"]

        metadata: dict[str, object] = {}
        for frame in frames:
            frame_id = frame["frame_id"]
            key = str(frame_id)
            if (delta := deltas.get(key)) is None:
                continue
            function = frame["function_name"]
            if "filename" in delta:
                metadata[key] = {
                    "filename": frame["filename"],
                    "function_name": function,
                    "line_number": frame["line_number"],
                }
            elif frame_id != top_id and "line_number" in delta:
                metadata[key] = {"line_number": delta["line_number"]}
            for kind, values in (
                ("bound", delta.get("added", {})),
                ("rebound", delta.get("rebound", {})),
            ):
                for name, value in values.items():
                    object_id = value.get("object_id")
                    value_id = (
                        self._values.reference(value) if object_id is None else None
                    )
                    self._locals.append(
                        (
                            frame_id,
                            name,
                            step,
                            function,
                            writer_step,
                            kind,
                            value_id,
                            object_id if isinstance(object_id, int) else None,
                        )
                    )
            for name in delta.get("removed", []):
                self._locals.append(
                    (frame_id, name, step, function, writer_step, "removed", None, None)
                )

        for key, version in versions.items():
            object_id = int(key)
            self._objects.append(
                (object_id, step, writer_step, self._values.payload(version))
            )
            for child in children(version):
                edge = object_id, child
                if edge not in self._known_edges:
                    self._known_edges.add(edge)
                    self._edges.add(edge)
        return encode(metadata) if metadata else None

    def enter(
        self, frame_id: int, function: str, arguments: Locals, site: CallSite | None
    ) -> None:
        """Record the arguments of an invocation at entry."""
        self._entries.append(
            (
                frame_id,
                function,
                self._last_step[frame_id],
                self._values.payload(arguments),
            )
        )
        if site is not None:
            caller, span, positional, positional_only = site
            self._sites.append(
                (
                    frame_id,
                    self._last_step.get(caller),
                    *span,
                    positional,
                    positional_only,
                )
            )

    def leave(self, frame_id: int, result: ReprValue, *, raised: bool) -> None:
        """Record a return or an exception escaping an invocation."""
        if (step := self._last_step.pop(frame_id, None)) is not None:
            payload = self._values.payload(result)
            self._exits.append(
                (
                    step,
                    None if raised else payload,
                    payload if raised else None,
                    frame_id,
                )
            )

    def flush(self, connection: sqlite3.Connection, *, final_step: int | None) -> None:
        """Write pending history rows in the trace writer's transaction."""
        if final_step is not None:
            self._close_span(final_step)
            self._span = None
        connection.executemany(
            "INSERT INTO local_data VALUES (?, ?, ?, ?, ?, ?, ?, ?)", self._locals
        )
        connection.executemany(
            "INSERT INTO object_changes VALUES (?, ?, ?, ?)", self._objects
        )
        connection.executemany("INSERT INTO object_edges VALUES (?, ?)", self._edges)
        connection.executemany(
            "INSERT INTO invocations (frame_id, function_name, entry_step, arguments_json) VALUES (?, ?, ?, ?)",
            self._entries,
        )
        connection.executemany(
            "INSERT INTO call_sites VALUES (?, ?, ?, ?, ?, ?, ?, ?)", self._sites
        )
        connection.executemany(
            "UPDATE invocations SET exit_step = ?, return_json = ?, exception_json = ? WHERE frame_id = ?",
            self._exits,
        )
        connection.executemany(
            "INSERT INTO frame_spans VALUES (?, ?, ?, ?)", self._spans
        )

    def clear(self) -> None:
        """Discard the rows committed by the trace writer."""
        self._locals.clear()
        self._objects.clear()
        self._edges.clear()
        self._entries.clear()
        self._sites.clear()
        self._exits.clear()
        self._spans.clear()

    def _close_span(self, end: int) -> None:
        if self._span is not None:
            start, frame_id, function = self._span
            self._spans.append((start, end, frame_id, function))
