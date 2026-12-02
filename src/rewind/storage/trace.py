import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, current_thread

from rewind.storage.history import (
    HISTORY_INDEXES,
    HISTORY_SCHEMA,
    CallSite,
    HistoryIndex,
)
from rewind.storage.state import (
    Checkpoint,
    FrameDelta,
    FrameState,
    Locals,
    ObjectDelta,
    ObjectState,
    ReprValue,
)
from rewind.storage.values import ValueCatalog, encode

DEFAULT_CHECKPOINT_INTERVAL = 1000

_BATCH_SIZE = 16_384
_SCHEMA = """
BEGIN;
CREATE TABLE run_metadata (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    script_path TEXT NOT NULL,
    python_version TEXT NOT NULL,
    start_time TEXT NOT NULL,
    exit_code INTEGER
);
CREATE TABLE trace_strings (
    id INTEGER PRIMARY KEY,
    value TEXT NOT NULL UNIQUE
);
CREATE TABLE trace_values (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,
    representation TEXT NOT NULL
);
CREATE TABLE step_data (
    step INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    filename_id INTEGER NOT NULL REFERENCES trace_strings (id),
    line_number INTEGER NOT NULL,
    function_id INTEGER NOT NULL REFERENCES trace_strings (id),
    call_depth INTEGER NOT NULL,
    frame_id INTEGER NOT NULL,
    stack_json TEXT,
    frame_metadata_json TEXT,
    object_delta_json TEXT
);
CREATE TABLE checkpoints (
    step INTEGER PRIMARY KEY REFERENCES step_data (step),
    state_json TEXT NOT NULL
);
CREATE VIEW steps AS
SELECT d.step, d.event_type, file.value AS filename, d.line_number, fn.value AS function_name,
    d.call_depth, d.frame_id, d.stack_json,
    json_patch(
        json_patch(
            json_object(CAST(d.frame_id AS TEXT), json_object('line_number', d.line_number)),
            COALESCE(d.frame_metadata_json, '{}')
        ),
        (
            SELECT json_group_object(CAST(frame_id AS TEXT), json(fields))
            FROM (
                SELECT frame_id, json_group_object(field, json(changes)) AS fields
                FROM (
                    SELECT frame_id,
                        CASE kind WHEN 'bound' THEN 'added' ELSE kind END AS field,
                        CASE kind WHEN 'removed' THEN json_group_array(name)
                        ELSE json_group_object(name, json(
                            CASE WHEN object_id IS NOT NULL THEN json_object('object_id', object_id)
                            ELSE json_object('$', value_id) END
                        )) END AS changes
                    FROM local_data WHERE step = d.step GROUP BY frame_id, kind
                ) GROUP BY frame_id
            )
        )
    ) AS locals_delta_json,
    d.object_delta_json
FROM step_data AS d
LEFT JOIN trace_strings AS file ON file.id = d.filename_id
LEFT JOIN trace_strings AS fn ON fn.id = d.function_id;
"""
_INDEXES = (
    "CREATE INDEX steps_depth ON step_data (call_depth, step)",
    "CREATE INDEX steps_frame_event ON step_data (frame_id, event_type, step)",
    "CREATE INDEX steps_line ON step_data (filename_id, line_number, step) WHERE event_type = 'LINE'",
    *HISTORY_INDEXES,
)

type _Step = tuple[str, list[FrameState], dict[int, ObjectState], object]


@dataclass(slots=True)
class _Entry:
    frame_id: int
    function: str
    arguments: Locals
    site: CallSite | None


@dataclass(slots=True)
class _Exit:
    frame_id: int
    result: ReprValue
    raised: bool


type _Event = _Step | _Entry | _Exit | int


class TraceWriter:
    """Write one run and its steps to a SQLite trace."""

    def __init__(
        self,
        database: Path,
        script: Path,
        *,
        checkpoint_interval: int = DEFAULT_CHECKPOINT_INTERVAL,
        _full_snapshots: bool = False,
    ) -> None:
        if checkpoint_interval < 1:
            raise ValueError("Checkpoint interval must be positive")
        self._checkpoint_interval = checkpoint_interval
        self._full_snapshots = _full_snapshots
        self._lock = Lock()
        self._buffer: list[_Event] = []
        self._pending: list[
            tuple[int, str, int, int, int, int, int, str | None, str | None, str | None]
        ] = []
        self._strings: dict[str, int] = {}
        self._pending_strings: list[tuple[int, str]] = []
        self._checkpoints: list[tuple[int, str]] = []
        self._stack: list[int] = []
        self._frames: dict[str, FrameState] = {}
        self._visible_objects: dict[str, ObjectState] = {}
        self._object_history: dict[str, ObjectState] = {}
        self._values = ValueCatalog()
        self._history = HistoryIndex(self._values)
        self._next_step = 1
        self._closed = False
        self._connection = sqlite3.connect(database, check_same_thread=False)
        try:
            self._connection.execute("PRAGMA synchronous = NORMAL")
            with self._connection:
                self._connection.executescript(_SCHEMA + HISTORY_SCHEMA)
                self._connection.execute(
                    """
                    INSERT INTO run_metadata (id, script_path, python_version, start_time)
                    VALUES (1, ?, ?, ?)
                    """,
                    (
                        str(script),
                        sys.version.split()[0],
                        datetime.now(UTC).isoformat(),
                    ),
                )
        except BaseException:
            self._connection.close()
            raise

    def write_step(
        self,
        event_type: str,
        frames: list[FrameState],
        objects: dict[int, ObjectState],
    ) -> None:
        """Queue one step and its changes to the visible state."""
        with self._lock:
            if self._closed:
                return
            self._buffer.append((event_type, frames, objects, current_thread()))
            if len(self._buffer) >= _BATCH_SIZE:
                self._submit()

    def discard_frame(self, frame_id: int) -> None:
        """Release the baseline for an invocation that has exited."""
        with self._lock:
            self._buffer.append(frame_id)

    def enter_frame(
        self,
        frame_id: int,
        function: str,
        arguments: Locals,
        site: CallSite | None = None,
    ) -> None:
        """Queue the call's arguments at frame entry."""
        with self._lock:
            if not self._full_snapshots:
                self._buffer.append(_Entry(frame_id, function, arguments, site))

    def leave_frame(self, frame_id: int, result: ReprValue, *, raised: bool) -> None:
        """Queue the outcome of a completed call."""
        with self._lock:
            if not self._full_snapshots:
                self._buffer.append(_Exit(frame_id, result, raised))

    def _write_step(
        self,
        event_type: str,
        frames: list[FrameState],
        objects: dict[int, ObjectState],
        thread: object,
    ) -> None:
        step = self._next_step
        frame = frames[-1]
        frame_id = frame["frame_id"]
        stack = [item["frame_id"] for item in frames]
        visible_objects = {str(key): value for key, value in objects.items()}
        stack_json = frame_metadata = objects_json = None
        deltas: dict[str, FrameDelta] = {}
        for item in frames:
            key = str(item["frame_id"])
            previous = self._frames.get(key)
            if (
                not self._full_snapshots
                and item is not previous
                and (delta := _frame_delta(previous, item))
            ):
                deltas[key] = delta
            self._frames[key] = item
        if not self._full_snapshots:
            if self._stack != stack:
                stack_json = encode(stack)
            versions: dict[str, ObjectState] = {}
            if visible_objects or self._visible_objects:
                object_delta, versions = self._object_delta(visible_objects)
                if object_delta:
                    objects_json = self._values.payload(object_delta)
            frame_metadata = self._history.observe(
                step, frames, deltas, versions, thread
            )
        self._stack = stack
        self._visible_objects = visible_objects

        self._pending.append(
            (
                step,
                event_type,
                self._intern(frame["filename"]),
                frame["line_number"],
                self._intern(frame["function_name"]),
                len(stack) - 1,
                frame_id,
                stack_json,
                frame_metadata,
                objects_json,
            )
        )
        if self._full_snapshots or step % self._checkpoint_interval == 0:
            checkpoint: Checkpoint = {
                "stack": stack,
                "frames": self._frames,
                "objects": visible_objects,
            }
            self._checkpoints.append((step, self._values.payload(checkpoint)))
        self._next_step += 1

    def _object_delta(
        self, visible: dict[str, ObjectState]
    ) -> tuple[ObjectDelta, dict[str, ObjectState]]:
        added: dict[str, ObjectState] = {}
        mutated: dict[str, ObjectState] = {}
        versions: dict[str, ObjectState] = {}
        for key, value in visible.items():
            if self._visible_objects.get(key) == value:
                continue
            previous = self._object_history.get(key)
            if previous != value:
                versions[key] = value
            if previous is not None and previous != value:
                mutated[key] = value
            else:
                added[key] = value
        self._object_history.update(visible)
        delta: ObjectDelta = {}
        if added:
            delta["added"] = added
        if mutated:
            delta["mutated"] = mutated
        if removed := sorted(self._visible_objects.keys() - visible.keys()):
            delta["removed"] = removed
        return delta, versions

    def _intern(self, value: str) -> int:
        string_id = self._strings.get(value)
        if string_id is None:
            string_id = len(self._strings) + 1
            self._strings[value] = string_id
            self._pending_strings.append((string_id, value))
        return string_id

    def _submit(self, exit_code: int | None = None) -> None:
        events, self._buffer = self._buffer, []
        self._flush(events, exit_code)

    def _flush(self, events: list[_Event], exit_code: int | None = None) -> None:
        for event in events:
            if isinstance(event, tuple):
                self._write_step(*event)
            elif isinstance(event, _Entry):
                self._history.enter(
                    event.frame_id, event.function, event.arguments, event.site
                )
            elif isinstance(event, _Exit):
                self._history.leave(event.frame_id, event.result, raised=event.raised)
            else:
                self._frames.pop(str(event), None)
        self._persist(exit_code)

    def _persist(self, exit_code: int | None) -> None:
        with self._connection:
            self._values.flush(self._connection)
            self._connection.executemany(
                "INSERT INTO trace_strings (id, value) VALUES (?, ?)",
                self._pending_strings,
            )
            self._connection.executemany(
                """
                INSERT INTO step_data (
                    step, event_type, filename_id, line_number, function_id, call_depth,
                    frame_id, stack_json, frame_metadata_json, object_delta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._pending,
            )
            self._connection.executemany(
                "INSERT INTO checkpoints (step, state_json) VALUES (?, ?)",
                self._checkpoints,
            )
            self._history.flush(
                self._connection,
                final_step=self._next_step - 1 if exit_code is not None else None,
            )
            if exit_code is not None:
                self._connection.execute(
                    "UPDATE run_metadata SET exit_code = ? WHERE id = 1", (exit_code,)
                )
                for index in _INDEXES:
                    self._connection.execute(index)
        self._pending.clear()
        self._values.clear()
        self._pending_strings.clear()
        self._checkpoints.clear()
        self._history.clear()

    def close(self, exit_code: int) -> None:
        """Flush remaining steps, save the exit code, and close the trace."""
        with self._lock:
            self._closed = True
            try:
                self._submit(exit_code)
            finally:
                self._connection.close()


def _frame_delta(previous: FrameState | None, frame: FrameState) -> FrameDelta:
    current = frame["locals"]
    if previous is None:
        return {
            "filename": frame["filename"],
            "function_name": frame["function_name"],
            "line_number": frame["line_number"],
            "added": current,
        }
    delta: FrameDelta = {}
    before = previous["locals"]
    if frame["line_number"] != previous["line_number"]:
        delta["line_number"] = frame["line_number"]
    if before is current or before == current:
        return delta
    added: Locals = {}
    rebound: Locals = {}
    for name, value in current.items():
        old = before.get(name)
        if old is None:
            added[name] = value
        elif old != value:
            rebound[name] = value
    if added:
        delta["added"] = added
    if rebound:
        delta["rebound"] = rebound
    if removed := sorted(before.keys() - current.keys()):
        delta["removed"] = removed
    return delta
