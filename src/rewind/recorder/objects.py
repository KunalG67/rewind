import builtins
import json
from collections.abc import Callable
from functools import lru_cache
from itertools import chain, count
from threading import Lock
from types import FunctionType, GetSetDescriptorType, MemberDescriptorType, ModuleType
from typing import Literal, cast
from weakref import ref

from rewind.storage.state import ObjectState, ReprValue, Value

_REPR_LIMIT = 200
type _Kind = Literal["list", "dict", "set", "instance"]
type _Root = tuple[int, object]
type _Fingerprint = tuple[int, tuple[int, ...], tuple[int, ...], tuple[int, ...]]
type _ObjectSnapshot = tuple[_Fingerprint, tuple[object, ...], ObjectState, list[_Root]]


class ObjectTracker:
    """Assign stable IDs and capture reachable mutable objects."""

    def __init__(self) -> None:
        self._identities: dict[int, tuple[int, Callable[[], object]]] = {}
        self._next_id = count(1)
        self._lock = Lock()
        self._builtins = describe_value(vars(builtins))
        self._snapshots: dict[int, _ObjectSnapshot] = {}

    def object_id(self, value: object) -> int:
        """Return the same trace ID for each observation of a live object."""
        address = id(value)
        with self._lock:
            previous = self._identities.get(address)
            if previous is not None and previous[1]() is value:
                return previous[0]
            object_id = next(self._next_id)
            try:
                reference: Callable[[], object] = ref(value)
            except TypeError:
                # Built-in lists and dicts need a strong reference to prevent address reuse.
                def retain() -> object:
                    return value

                reference = retain

            self._identities[address] = (object_id, reference)
            return object_id

    def binding(self, name: str, value: object) -> Value:
        """Capture a new binding without traversing its object graph."""
        if name == "__builtins__" and value is vars(builtins):
            return self._builtins
        if _mutable_shape(value) is not None:
            return {"object_id": self.object_id(value)}
        return describe_value(value)

    def snapshot(self, roots: list[_Root]) -> dict[int, ObjectState]:
        """Fingerprint reachable objects and capture only changed contents."""
        if not roots:
            self._snapshots = {}
            return {}
        pending: list[_Root] = []
        seen: set[int] = set()
        objects: dict[int, ObjectState] = {}
        snapshots: dict[int, _ObjectSnapshot] = {}
        previous = self._snapshots

        def visit(object_id: int, value: object) -> None:
            if object_id not in seen:
                seen.add(object_id)
                pending.append((object_id, value))

        for root in roots:
            visit(*root)
        while pending:
            object_id, value = pending.pop()
            shape = _mutable_shape(value)
            if shape is None:
                continue
            kind, attributes = shape
            fields = tuple(dict.items(attributes)) if attributes else ()
            members: tuple[object, ...] = ()
            pairs: tuple[tuple[object, object], ...] = ()
            if kind == "list":
                members = tuple(list.__iter__(cast("list[object]", value)))
            elif kind == "set":
                members = tuple(set.__iter__(cast("set[object]", value)))
            elif kind == "dict":
                pairs = tuple(dict.items(cast("dict[object, object]", value)))
            # Keep the direct references alive with the fingerprint so a freed address
            # cannot compare equal. Opaque children that change repr in place cannot be
            # detected by these identities. Tracked children are checked independently.
            fingerprint = (
                id(type(value)),
                tuple(map(id, members)),
                tuple(map(id, chain.from_iterable(pairs))),
                tuple(map(id, chain.from_iterable(fields))),
            )
            old = previous.get(object_id)
            if old is not None and old[0] == fingerprint:
                snapshot = old
                state, children = old[2:]
            else:
                state, children = _object_state(
                    kind, value, members, pairs, fields, self
                )
                snapshot = (
                    fingerprint,
                    (type(value), members, pairs, fields),
                    state,
                    children,
                )
            snapshots[object_id] = snapshot
            objects[object_id] = state
            for child in children:
                visit(*child)
        self._snapshots = snapshots
        return objects


def _object_state(
    kind: _Kind,
    value: object,
    members: tuple[object, ...],
    pairs: tuple[tuple[object, object], ...],
    fields: tuple[tuple[object, object], ...],
    tracker: ObjectTracker,
) -> tuple[ObjectState, list[_Root]]:
    children: list[_Root] = []

    def encode(item: object) -> Value:
        encoded = tracker.binding("", item)
        if isinstance(object_id := encoded.get("object_id"), int):
            children.append((object_id, item))
        return encoded

    items: list[Value] | list[list[Value]]
    if kind in ("list", "set"):
        items = [encode(item) for item in members]
        if kind == "set":
            items.sort(key=json.dumps)
    else:
        items = [
            [encode(key), encode(item)]
            for key, item in (fields if kind == "instance" else pairs)
        ]
    state: ObjectState = {"kind": kind, "type": _type_name(value), "items": items}
    if kind != "instance" and fields:
        state["attributes"] = [[encode(key), encode(item)] for key, item in fields]
    return state, children


def stable_repr(value: object) -> bool:
    """Check whether a binding's representation is fixed for its identity."""
    kind = type(value)
    if type(value) is tuple or type(value) is frozenset:
        try:
            return all(stable_repr(item) for item in value)
        except RecursionError:
            return False
    return (
        value is None
        or value is Ellipsis
        or value is NotImplemented
        or kind is int
        or kind is bool
        or kind is float
        or kind is complex
        or kind is str
        or kind is bytes
    )


def _mutable_shape(value: object) -> tuple[_Kind, dict[object, object] | None] | None:
    value_type = type(value)
    if (
        value_type is int
        or value_type is str
        or value_type is type(None)
        or value_type is float
        or value_type is bool
        or value_type is bytes
        or value_type is tuple
    ):
        return None
    kind: _Kind
    if issubclass(value_type, list):
        kind = "list"
    elif issubclass(value_type, dict):
        kind = "dict"
    elif issubclass(value_type, set):
        kind = "set"
    elif issubclass(value_type, (type, ModuleType, FunctionType)):
        return None
    else:
        kind = "instance"
    attributes = _instance_fields(value)
    if kind == "instance" and attributes is None:
        return None
    return kind, attributes


def _instance_fields(value: object) -> dict[object, object] | None:
    # Inspect actual storage without invoking a user-defined property or __getattribute__.
    fields: dict[object, object] | None = None
    slots: set[str] = set()
    for cls in type.__getattribute__(type(value), "__mro__"):
        namespace = type.__getattribute__(cls, "__dict__")
        if "__slots__" in namespace:
            for name, member in namespace.items():
                if not isinstance(member, MemberDescriptorType) or name in slots | {
                    "__dict__",
                    "__weakref__",
                }:
                    continue
                slots.add(name)
                if fields is None:
                    fields = {}
                try:
                    fields[name] = member.__get__(value)
                except AttributeError:
                    pass
        descriptor = namespace.get("__dict__")
        if isinstance(descriptor, (GetSetDescriptorType, MemberDescriptorType)):
            try:
                dictionary = descriptor.__get__(value)
            except AttributeError:
                continue
            if isinstance(dictionary, dict):
                if fields is None:
                    fields = dictionary
                else:
                    fields = {**dictionary, **fields}
    return fields


def _type_name(value: object) -> str:
    return cast("str", type.__getattribute__(type(value), "__name__"))


def describe_value(value: object) -> ReprValue:
    """Capture a safe, bounded representation of a value."""
    if type(value) is int and value.bit_length() <= _REPR_LIMIT * 4:
        return _cached_repr(value)
    if (type(value) is str or type(value) is bytes) and len(value) <= _REPR_LIMIT:
        return _cached_repr(value)
    if value is None or type(value) is bool:
        return _cached_repr(value)
    return _describe(value)


def _describe(value: object) -> ReprValue:
    # User repr code can raise SystemExit or KeyboardInterrupt.
    try:
        representation = str.__str__(repr(value))
    except BaseException:  # noqa: BLE001
        representation = "<repr failed>"
    if len(representation) > _REPR_LIMIT:
        representation = representation[: _REPR_LIMIT - 3] + "..."
    return {"type": _type_name(value), "repr": representation}


_cached_repr = lru_cache(maxsize=4096, typed=True)(_describe)
