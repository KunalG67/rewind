import ast
import sqlite3
from collections.abc import Iterator
from itertools import count
from keyword import iskeyword
from typing import cast

from rewind.navigation.expressions import (
    EXPRESSION_ERRORS,
    parse_access,
    parse_path,
    resolve_value,
)
from rewind.storage.history import reachable_objects
from rewind.storage.state import (
    Locals,
    ObjectRef,
    ObjectState,
    Value,
    apply_delta,
    checkpoint_at,
    deltas_between,
    visible_state,
)
from rewind.storage.values import encode

_SUMMARY_LIMIT = 120
type _VariablePath = tuple[int, str]


class Variables:
    """Expose expandable recorded values for one stopped position."""

    def __init__(self) -> None:
        self._ids = count(1)
        self._references: dict[int, Locals | int] = {}
        self._objects: dict[tuple[int, _VariablePath | None], int] = {}
        self._paths: dict[int, _VariablePath] = {}

    def clear(self) -> None:
        """Invalidate references belonging to the previous stop."""
        self._references.clear()
        self._objects.clear()
        self._paths.clear()

    def scope(self, locals_: Locals, frame_id: int) -> int:
        """Allocate a reference to frame locals."""
        reference = next(self._ids)
        self._references[reference] = locals_
        self._paths[reference] = frame_id, ""
        return reference

    def frame_id(self, reference: int) -> int | None:
        """Find the frame owning an expandable variable."""
        path = self._paths.get(reference)
        return None if path is None else path[0]

    def describe(
        self,
        value: Value,
        objects: dict[int, ObjectState],
        path: _VariablePath | None = None,
    ) -> dict[str, object]:
        """Format a value and allocate an expandable object reference."""
        if "object_id" not in value:
            return {
                "value": value["repr"],
                "type": value["type"],
                "variablesReference": 0,
            }
        object_id = cast("ObjectRef", value)["object_id"]
        object_ = objects[object_id]
        key = object_id, path
        reference = self._objects.get(key)
        if reference is None:
            reference = next(self._ids)
            self._references[reference] = object_id
            self._objects[key] = reference
            if path is not None:
                self._paths[reference] = path
        size = len(object_["items"])
        return {
            "value": (
                _instance_summary(object_, objects)
                if object_["kind"] == "instance"
                else f"{object_['type']} #{object_id} ({size} items)"
            ),
            "type": object_["type"],
            "variablesReference": reference,
        }

    def expand(
        self,
        reference: int,
        objects: dict[int, ObjectState],
        start: int,
        size: int,
        filter_: str | None,
    ) -> list[dict[str, object]]:
        """Return a page of the variables at a live reference."""
        if (target := self._references.get(reference)) is None:
            raise ValueError(f"Unknown variablesReference {reference}")
        items = (
            [
                (name, value, name if name.isidentifier() else None)
                for name, value in target.items()
            ]
            if isinstance(target, dict) and filter_ != "indexed"
            else []
        )
        if isinstance(target, int):
            items = list(_members(objects[target], filter_))
        page = items[start:] if size == 0 else items[start : start + size]
        parent = self._paths.get(reference)
        variables = []
        for name, value, suffix in page:
            path = (
                None
                if parent is None or suffix is None
                else (parent[0], parent[1] + suffix)
            )
            variable = {"name": name, **self.describe(value, objects, path)}
            if path is not None:
                variable["evaluateName"] = path[1]
            variables.append(variable)
        return variables


def _instance_summary(value: ObjectState, objects: dict[int, ObjectState]) -> str:
    summary = f"{value['type']}("
    separator = ""
    for name, member, _ in _members(value, None):
        if "object_id" in member:
            reference = objects[cast("ObjectRef", member)["object_id"]]
            representation = f"{reference['type']}(...)"
        else:
            representation = member["repr"]
        attribute = f"{separator}{name}={representation}"
        if len(summary) + len(attribute) + 1 > _SUMMARY_LIMIT:
            break
        summary += attribute
        separator = ", "
    else:
        if len(summary) < _SUMMARY_LIMIT:
            return f"{summary})"
    return f"{(summary + separator)[: _SUMMARY_LIMIT - 4]}...)"


def _members(
    value: ObjectState, filter_: str | None
) -> Iterator[tuple[str, Value, str | None]]:
    indexed = value["kind"] in {"list", "set"}
    if filter_ != ("named" if indexed else "indexed"):
        for index, item in enumerate(value["items"]):
            if isinstance(item, list):
                key, member = item
                attribute = value["kind"] == "instance"
                name = _key(key, attribute=attribute)
                suffix = (
                    f".{name}"
                    if attribute and name.isidentifier() and not iskeyword(name)
                    else None
                )
                if not attribute and "object_id" not in key:
                    try:
                        parse_path(f"obj[{name}]")
                    except EXPRESSION_ERRORS:
                        pass
                    else:
                        suffix = f"[{name}]"
                yield name, member, suffix
            else:
                yield (
                    str(index),
                    item,
                    f"[{index}]" if value["kind"] == "list" else None,
                )
    if filter_ != "indexed":
        for key, member in value.get("attributes", []):
            name = _key(key, attribute=True)
            yield (
                name,
                member,
                f".{name}" if name.isidentifier() and not iskeyword(name) else None,
            )


def _key(value: Value, *, attribute: bool) -> str:
    if "object_id" in value:
        return f"#{cast('ObjectRef', value)['object_id']}"
    representation = value["repr"]
    if attribute and value["type"] == "str":
        try:
            name = ast.literal_eval(representation)
            if isinstance(name, str):
                return name
        except (SyntaxError, ValueError):
            pass
    return representation


type TimelineRun = tuple[int, int, str | None]


def timeline(
    connection: sqlite3.Connection, expression: str, frame_id: int, start: int, end: int
) -> list[TimelineRun]:
    """Read an invocation's value over a range as inclusive constant runs."""
    path = parse_access(expression)
    checkpoint, state = checkpoint_at(connection, start)
    runs: list[TimelineRun] = []

    def observe(step: int) -> None:
        label = None
        if frame_id in state["stack"]:
            objects = visible_state(state)["objects"]
            try:
                value = resolve_value(
                    path, state["frames"][str(frame_id)]["locals"], objects
                )
                if "object_id" in value:
                    label = encode(reachable_objects(value, objects))
                else:
                    label = value["repr"]
            except EXPRESSION_ERRORS:
                pass
        if runs and runs[-1][2] == label:
            runs[-1] = runs[-1][0], step, label
        else:
            runs.append((step, step, label))

    if checkpoint == start:
        observe(start)
    for row in deltas_between(connection, checkpoint, end):
        state = apply_delta(state, row)
        if row[0] >= start:
            observe(row[0])
    return runs
