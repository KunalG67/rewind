import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from rewind.storage.values import ValueReader


class ReprValue(TypedDict):
    """Represent an untracked local or container item."""

    type: str
    repr: str


class ObjectRef(TypedDict):
    """Reference a tracked object by its trace ID."""

    object_id: int


type Value = ReprValue | ObjectRef
type Locals = dict[str, Value]


class ObjectState(TypedDict):
    """Store a shallow snapshot of one tracked object."""

    kind: Literal["list", "dict", "set", "instance"]
    type: str
    items: list[Value] | list[list[Value]]
    attributes: NotRequired[list[list[Value]]]


class FrameState(TypedDict):
    """Store the source location and locals of one invocation."""

    frame_id: int
    filename: str
    function_name: str
    line_number: int
    locals: Locals


class State(TypedDict):
    """Return the visible stack, outermost first, and its reachable objects."""

    stack: list[FrameState]
    objects: dict[int, ObjectState]


class FrameDelta(TypedDict, total=False):
    """Describe changes to one frame since its previous observation."""

    filename: str
    function_name: str
    line_number: int
    added: Locals
    rebound: Locals
    removed: list[str]


class ObjectDelta(TypedDict, total=False):
    """Describe changes to the visible object graph."""

    added: dict[str, ObjectState]
    mutated: dict[str, ObjectState]
    removed: list[str]


class Checkpoint(TypedDict):
    """Store the state needed to replay the steps after a checkpoint."""

    stack: list[int]
    frames: dict[str, FrameState]
    objects: dict[str, ObjectState]


def open_trace(path: Path) -> sqlite3.Connection:
    """Open an existing trace for reading."""
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def state_at(trace: str | Path | sqlite3.Connection, step: int) -> State:
    """Reconstruct the visible state at the given recorded step."""
    if not 1 <= step < 2**63:
        raise ValueError(f"No recorded step {step}")
    if isinstance(trace, sqlite3.Connection):
        return _replay(trace, step)
    with closing(open_trace(Path(trace))) as connection:
        return _replay(connection, step)


def _replay(connection: sqlite3.Connection, step: int) -> State:
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        if (
            cursor.execute("SELECT 1 FROM steps WHERE step = ?", (step,)).fetchone()
            is None
        ):
            raise ValueError(f"No recorded step {step}")
    start, state = checkpoint_at(connection, step)
    for row in deltas_between(connection, start, step):
        state = apply_delta(state, row)
    return visible_state(state)


def checkpoint_at(connection: sqlite3.Connection, step: int) -> tuple[int, Checkpoint]:
    """Load the closest checkpoint at or before the requested step."""
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        row = cursor.execute(
            "SELECT step, state_json FROM checkpoints WHERE step <= ? ORDER BY step DESC LIMIT 1",
            (step,),
        ).fetchone()
    if row is None:
        return 0, {"stack": [], "frames": {}, "objects": {}}
    start, payload = row
    return start, cast("Checkpoint", ValueReader(connection).load(payload))


type DeltaRow = tuple[
    int, str | None, dict[str, FrameDelta] | None, ObjectDelta | None, Checkpoint | None
]


def deltas_between(
    connection: sqlite3.Connection, start: int, end: int
) -> Iterator[DeltaRow]:
    """Stream changes after start through end, including intervening checkpoints."""
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        values = ValueReader(connection)
        for step, stack, frames, objects, checkpoint in cursor.execute(
            """
            SELECT s.step, s.stack_json, s.locals_delta_json, s.object_delta_json, c.state_json
            FROM steps AS s LEFT JOIN checkpoints AS c ON c.step = s.step
            WHERE s.step > ? AND s.step <= ? ORDER BY s.step
            """,
            (start, end),
        ):
            if checkpoint is not None:
                yield (
                    step,
                    None,
                    None,
                    None,
                    cast("Checkpoint", values.load(checkpoint)),
                )
            else:
                yield (
                    step,
                    stack,
                    None
                    if frames is None
                    else cast("dict[str, FrameDelta]", values.load(frames)),
                    None
                    if objects is None
                    else cast("ObjectDelta", values.load(objects)),
                    None,
                )


def apply_delta(state: Checkpoint, row: DeltaRow) -> Checkpoint:
    """Apply one recorded step while leaving shared snapshot values intact."""
    _, stack, frames, objects, checkpoint = row
    if checkpoint is not None:
        return checkpoint
    if stack is not None:
        state["stack"] = json.loads(stack)
    if frames is not None:
        for frame_id, delta in frames.items():
            frame = state["frames"].get(frame_id)
            if frame is None:
                frame = {
                    "frame_id": int(frame_id),
                    "filename": delta["filename"],
                    "function_name": delta["function_name"],
                    "line_number": delta["line_number"],
                    "locals": {},
                }
            else:
                frame = {**frame, "locals": frame["locals"].copy()}
            state["frames"][frame_id] = frame
            if "line_number" in delta:
                frame["line_number"] = delta["line_number"]
            locals_ = frame["locals"]
            locals_.update(delta.get("added", {}))
            locals_.update(delta.get("rebound", {}))
            for name in delta.get("removed", []):
                del locals_[name]
    if objects is not None:
        state["objects"].update(objects.get("added", {}))
        state["objects"].update(objects.get("mutated", {}))
        for object_id in objects.get("removed", []):
            del state["objects"][object_id]
    return state


def visible_state(state: Checkpoint) -> State:
    """Project the visible stack and objects from replay state."""
    return {
        "stack": [state["frames"][str(frame_id)] for frame_id in state["stack"]],
        "objects": {int(key): value for key, value in state["objects"].items()},
    }
