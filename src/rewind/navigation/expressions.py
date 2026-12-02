import ast
import json
import operator
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from rewind.storage.state import Locals, ObjectState, ReprValue, State, Value

EXPRESSION_ERRORS = (
    ArithmeticError,
    LookupError,
    RecursionError,
    TypeError,
    ValueError,
)

_BINARY: dict[type[ast.operator], Callable[..., object]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_COMPARE: dict[type[ast.cmpop], Callable[..., object]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda item, container: operator.contains(container, item),
    ast.NotIn: lambda item, container: not operator.contains(container, item),
}
_ACCESS = (
    ast.Name,
    ast.Attribute,
    ast.Subscript,
    ast.Load,
    ast.Constant,
    ast.UnaryOp,
    ast.USub,
    ast.UAdd,
)
_CONDITION = _ACCESS + (
    ast.BinOp,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.Not,
    ast.Compare,
    ast.Is,
    ast.IsNot,
    ast.Tuple,
    ast.List,
    ast.Set,
    ast.Dict,
    *_BINARY,
    *_COMPARE,
)


def parse_condition(source: str) -> ast.expr:
    """Parse a condition composed only of supported expressions."""
    return _parse(source, _CONDITION)


def matches(condition: ast.expr, state: State) -> bool:
    """Evaluate a breakpoint condition against recorded locals."""
    return matches_locals(condition, state["stack"][-1]["locals"], state["objects"])


def matches_locals(
    condition: ast.expr, locals_: Locals, objects: dict[int, ObjectState]
) -> bool:
    """Evaluate a condition over a recorded local and object projection."""
    evaluator = _Evaluator(locals_, objects)
    return evaluator.truth(evaluator.evaluate(condition))


def inspect_value(source: str, state: State) -> str:
    """Render a local or an attribute or item of a recorded value."""
    expression = parse_access(source)
    evaluator = _Evaluator(state["stack"][-1]["locals"], state["objects"])
    value = evaluator.evaluate(expression)
    if isinstance(value, _Recorded):
        if "repr" in value.value:
            return cast("ReprValue", value.value)["repr"]
        object_id = value.value["object_id"]
        return (
            f"#{object_id} {json.dumps(state['objects'][object_id], ensure_ascii=True)}"
        )
    return repr(value)


def parse_path(source: str) -> tuple[str, ast.expr]:
    """Parse a local path with fixed attributes and literal indices."""
    expression = parse_access(source)
    root = expression
    while isinstance(root, (ast.Attribute, ast.Subscript)):
        if isinstance(root, ast.Subscript):
            try:
                ast.literal_eval(root.slice)
            except ValueError as error:
                raise ValueError("History paths require literal indices") from error
        root = root.value
    if not isinstance(root, ast.Name):
        raise TypeError("History paths must start at a local name")
    return root.id, expression


def resolve_value(
    path: ast.expr, locals_: Locals, objects: dict[int, ObjectState]
) -> Value:
    """Resolve a path through recorded values and object references."""
    value = _Evaluator(locals_, objects).evaluate(path)
    if isinstance(value, _Recorded):
        return value.value
    description = repr(value)
    return {
        "type": type(value).__name__,
        "repr": description if len(description) <= 200 else description[:197] + "...",
    }


def parse_access(source: str) -> ast.expr:
    """Parse a safe access to a recorded local or member."""
    expression = _parse(source, _ACCESS)
    if not isinstance(expression, (ast.Name, ast.Attribute, ast.Subscript)):
        raise TypeError("Expected a local name, attribute, or index")
    return expression


def _parse(source: str, allowed: tuple[type[ast.AST], ...]) -> ast.expr:
    if len(source) > 1024:
        raise ValueError("Expression is too long")
    try:
        expression = ast.parse(source.strip(), mode="eval").body
    except SyntaxError as error:
        raise ValueError(error.msg) from error
    for node in ast.walk(expression):
        if type(node) not in allowed:
            raise ValueError(f"Unsupported expression: {type(node).__name__}")
    return expression


@dataclass(frozen=True, slots=True)
class _Recorded:
    value: Value


class _Evaluator:
    def __init__(self, locals_: Locals, objects: dict[int, ObjectState]) -> None:
        self._locals = locals_
        self._objects = objects
        self._decoded: dict[int, object] = {}

    def evaluate(self, node: ast.expr) -> object:
        if isinstance(node, ast.Name):
            if node.id not in self._locals:
                raise ValueError(f"No recorded local {node.id!r}")
            return _Recorded(self._locals[node.id])
        if isinstance(node, ast.Attribute):
            stored = self._stored(self.evaluate(node.value))
            if stored is None:
                raise ValueError(f"No recorded attribute {node.attr!r}")
            fields = (
                stored["items"]
                if stored["kind"] == "instance"
                else stored.get("attributes", [])
            )
            return self._lookup(fields, node.attr)
        if isinstance(node, ast.Subscript):
            return self._subscript(self.evaluate(node.value), self.evaluate(node.slice))
        if isinstance(node, (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict)):
            return ast.literal_eval(node)
        if isinstance(node, ast.UnaryOp):
            value = self.evaluate(node.operand)
            if isinstance(node.op, ast.Not):
                return not self.truth(value)
            number = self._number(value)
            return -number if isinstance(node.op, ast.USub) else +number
        if isinstance(node, ast.BinOp):
            left_number = self._number(self.evaluate(node.left))
            right_number = self._number(self.evaluate(node.right))
            return _BINARY[type(node.op)](left_number, right_number)
        if isinstance(node, ast.BoolOp):
            value = self.evaluate(node.values[0])
            for child in node.values[1:]:
                if self.truth(value) != isinstance(node.op, ast.And):
                    break
                value = self.evaluate(child)
            return value
        if isinstance(node, ast.Compare):
            left = self.evaluate(node.left)
            for operation, child in zip(node.ops, node.comparators, strict=True):
                right = self.evaluate(child)
                if isinstance(operation, (ast.Is, ast.IsNot)):
                    matches = self._same_identity(left, right) == isinstance(
                        operation, ast.Is
                    )
                else:
                    matches = bool(
                        _COMPARE[type(operation)](self._plain(left), self._plain(right))
                    )
                if not matches:
                    return False
                left = right
            return True
        raise ValueError(f"Unsupported expression: {type(node).__name__}")

    def truth(self, value: object) -> bool:
        stored = self._stored(value)
        if stored is not None:
            return stored["kind"] == "instance" or bool(stored["items"])
        return bool(self._plain(value))

    def _stored(self, value: object) -> ObjectState | None:
        if (object_id := _object_id(value)) is not None:
            return self._objects[object_id]
        return None

    def _same_identity(self, left: object, right: object) -> bool:
        left_id, right_id = _object_id(left), _object_id(right)
        if left_id is not None or right_id is not None:
            return left_id == right_id
        left, right = self._plain(left), self._plain(right)
        if any(
            value is None or value is Ellipsis or isinstance(value, bool)
            for value in (left, right)
        ):
            return left is right
        raise ValueError("Identity requires a tracked object or a singleton")

    def _subscript(self, value: object, index: object) -> object:
        stored = self._stored(value)
        if stored is not None:
            if stored["kind"] == "dict":
                return self._lookup(stored["items"], index)
            if stored["kind"] != "list":
                raise TypeError("Recorded value is not indexable")
            items = stored["items"]
            item = items[self._index(index)]
            assert isinstance(item, dict)
            return _Recorded(item)
        plain = self._plain(value)
        if isinstance(plain, (str, bytes, tuple, list)):
            return plain[self._index(index)]
        if isinstance(plain, dict):
            return plain[self._plain(index)]
        raise TypeError("Recorded value is not indexable")

    def _index(self, index: object) -> int:
        plain = self._plain(index)
        if not isinstance(plain, int):
            raise TypeError("Expected an integer index")
        return plain

    def _lookup(self, items: list[Value] | list[list[Value]], key: object) -> _Recorded:
        plain = self._plain(key)
        for pair in items:
            assert isinstance(pair, list)
            stored_key, value = pair
            try:
                candidate = self._plain(_Recorded(stored_key))
            except ValueError:
                continue
            if candidate == plain:
                return _Recorded(value)
        raise LookupError(f"No recorded key {plain!r}")

    def _number(self, value: object) -> int | float | complex:
        plain = self._plain(value)
        if not isinstance(plain, (int, float, complex)):
            raise TypeError("Expected a recorded number")
        return plain

    def _plain(self, value: object) -> object:
        if not isinstance(value, _Recorded):
            return value
        recorded = value.value
        if "repr" in recorded:
            described = cast("ReprValue", recorded)
            representation = described["repr"]
            if len(representation) <= 200:
                try:
                    literal = ast.literal_eval(representation)
                    if type(literal).__name__ == described["type"]:
                        return literal
                except (SyntaxError, ValueError):
                    pass
            raise ValueError(f"Recorded {described['type']} has no literal value")

        object_id = recorded["object_id"]
        if object_id in self._decoded:
            return self._decoded[object_id]
        stored = self._objects[object_id]
        if stored["kind"] == "instance":
            result = object()
            self._decoded[object_id] = result
            return result
        if stored["kind"] == "dict":
            mapping: dict[object, object] = {}
            self._decoded[object_id] = mapping
            for pair in stored["items"]:
                assert isinstance(pair, list)
                key, entry = pair
                mapping[self._plain(_Recorded(key))] = self._plain(_Recorded(entry))
            return mapping

        items: list[object] = []
        self._decoded[object_id] = items
        for item in stored["items"]:
            assert isinstance(item, dict)
            items.append(self._plain(_Recorded(item)))
        if stored["kind"] == "set":
            self._decoded[object_id] = result = set(items)
            return result
        return items


def _object_id(value: object) -> int | None:
    if isinstance(value, _Recorded) and isinstance(
        object_id := value.value.get("object_id"), int
    ):
        return object_id
    return None
