import ast
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache, partial
from types import MethodDescriptorType
from typing import Literal, cast

from rewind.dataflow.source import Source, last_write_line, root_name, span, unpack
from rewind.navigation.expressions import EXPRESSION_ERRORS, parse_path, resolve_value
from rewind.query.history import RecordedValue, TraceQueries, WriteOrigin
from rewind.storage.history import SourceSpan, reachable_objects
from rewind.storage.reader import Step, TraceReader
from rewind.storage.state import (
    Locals,
    ReprValue,
    Value,
    state_at,
)
from rewind.storage.values import ValueReader

_SOURCE_ERRORS = (OSError, SyntaxError, UnicodeError, *EXPRESSION_ERRORS)
_ACCESS = (ast.Name, ast.Attribute, ast.Subscript)
_CONSTRUCTOR_METHODS = {"__call__", "__init__", "__new__"}


@dataclass(slots=True)
class Explanation:
    """Describe a value, its producer, and its recorded inputs."""

    id: int
    expression: str
    value: RecordedValue | None
    step: int
    filename: str
    line: int
    source: str | None
    function: str
    frame_id: int
    observed_step: int
    observed_frame: int
    status: str | None = None
    reason: str | None = None
    reference: int | None = None
    children: list["Explanation"] = field(default_factory=list)
    kind: Literal["input", "write", "call"] = "input"
    literal_size: int = 1
    context_only: bool = False

    @property
    def literal_count(self) -> int:
        """Count inputs when every child is a literal."""
        if all(child.status == "literal" for child in self.children):
            return sum(child.literal_size for child in self.children)
        return 0


@dataclass(frozen=True, slots=True)
class _Read:
    position: Step
    frame: int
    through: int


@dataclass(frozen=True, slots=True)
class _Invocation:
    frame: int
    entry: int
    exit: int | None
    arguments: Locals
    result: ReprValue | None
    caller: int | None
    coordinates: SourceSpan | None
    positional: int | None
    positional_only: int | None


class DataFlow:
    """Explain values using recorded writes, call sites, and source expressions."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._queries = TraceQueries(connection)
        self._reader = TraceReader(connection)

    def explain(
        self,
        name_or_path: str,
        step: int,
        depth: int | None = None,
        *,
        frame_id: int | None = None,
    ) -> Explanation:
        """Walk the recorded data dependencies of a local or path."""
        if depth is not None and depth < 0:
            raise ValueError("Depth must be nonnegative")
        if not 1 <= step < 2**63:
            raise ValueError(f"No recorded step {step}")
        walk = _Walk(self._connection, self._queries, self._reader)
        position = self._reader.position(step)
        return walk.run(
            name_or_path, _Read(position, frame_id or position.frame_id, step), depth
        )


class _Walk:
    def __init__(
        self, connection: sqlite3.Connection, queries: TraceQueries, reader: TraceReader
    ) -> None:
        self.db = connection
        self.queries = queries
        self.reader = reader
        self.values = ValueReader(connection)
        self.has_sites = (
            connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'call_sites'"
            ).fetchone()
            is not None
        )
        self.state = lru_cache(maxsize=32)(partial(state_at, connection))
        self.source = lru_cache(maxsize=32)(Source.read)
        self.pending: list[Callable[[], None]] = []
        self.seen: dict[tuple[int, int, str], int] = {}
        self.node_id = 0

    def run(self, expression: str, read: _Read, depth: int | None) -> Explanation:
        if expression.strip() == "return":
            position = read.position
            call = self.invocation(read.frame)
            if (
                call is None
                or position.event_type != "PY_RETURN"
                or call.exit != position.step
            ):
                raise ValueError("Select a recorded Python return step")
            result = self.return_node("return", call, read, depth)
        else:
            result = self.access(parse_path(expression)[1], read, depth)
        while self.pending:
            self.pending.pop()()
        return result

    def node(
        self,
        text: str,
        position: Step,
        read: _Read,
        value: RecordedValue | None = None,
        status: str | None = None,
        reason: str | None = None,
    ) -> Explanation:
        line = None
        try:
            lines = self.source(position.filename).lines
            if 1 <= position.line_number <= len(lines):
                line = lines[position.line_number - 1].strip()
        except _SOURCE_ERRORS:
            pass
        self.node_id += 1
        return Explanation(
            self.node_id,
            text,
            value,
            position.step,
            position.filename,
            position.line_number,
            line,
            position.function_name,
            position.frame_id,
            read.position.step,
            read.frame,
            status,
            reason,
        )

    def unresolved(self, text: str, read: _Read, reason: str) -> Explanation:
        return self.node(text, read.position, read, status="unresolved", reason=reason)

    def resolve(self, expression: ast.expr, read: _Read) -> RecordedValue:
        state = self.state(read.position.step)
        frame = next(
            (item for item in state["stack"] if item["frame_id"] == read.frame), None
        )
        if frame is None:
            raise ValueError("The frame is outside the recorded stack at this step")
        value = resolve_value(expression, frame["locals"], state["objects"])
        return RecordedValue(value, reachable_objects(value, state["objects"]))

    def concrete_path(self, expression: ast.expr, read: _Read) -> ast.expr:
        if isinstance(expression, ast.Attribute):
            return ast.Attribute(
                value=self.concrete_path(expression.value, read),
                attr=expression.attr,
                ctx=ast.Load(),
            )
        if isinstance(expression, ast.Subscript):
            item = self.resolve(expression.slice, read).value
            if "object_id" in item:
                raise TypeError("An object-identity index has no literal path")
            literal = ast.literal_eval(item["repr"])
            return ast.Subscript(
                value=self.concrete_path(expression.value, read),
                slice=ast.parse(repr(literal), mode="eval").body,
                ctx=ast.Load(),
            )
        return expression

    def access(
        self, expression: ast.expr, read: _Read, depth: int | None
    ) -> Explanation:
        name = ast.unparse(expression)
        try:
            value = self.resolve(expression, read)
        except (SyntaxError, *EXPRESSION_ERRORS) as error:
            return self.unresolved(name, read, str(error))
        try:
            path = self.concrete_path(expression, read)
            concrete = ast.unparse(path)
            origin = self.queries.write_origin(
                concrete, read.position.step, frame_id=read.frame
            )
        except (SyntaxError, *EXPRESSION_ERRORS) as error:
            return self.node(name, read.position, read, value, "unresolved", str(error))
        if origin is None:
            return self.node(
                name,
                read.position,
                read,
                value,
                "unresolved",
                "No recorded writer for this value",
            )
        observed = self.reader.position(origin.observed_step)
        parameter = (
            observed.event_type == "PY_START"
            and observed.frame_id == read.frame
            and not origin.mutation
        )
        position = observed if parameter else self.producer(origin, read.frame)
        node = self.node(name, position, read, value)
        key = read.frame, origin.observed_step, concrete
        if earlier := self.seen.get(key):
            node.status, node.reason, node.reference = (
                "cycle",
                "Previously visited dependency",
                earlier,
            )
        elif depth == 0:
            node.status, node.reason = "depth_limit", "Requested depth reached"
        else:
            self.seen[key] = node.id
            remaining = _next_depth(depth)
            self.pending.append(
                partial(
                    self.expand_access,
                    node,
                    path,
                    origin,
                    position,
                    parameter,
                    remaining,
                )
            )
        return node

    def producer(self, origin: WriteOrigin, frame: int) -> Step:
        position = origin.position
        observed = self.reader.position(origin.observed_step)
        if (
            not origin.mutation
            and position.frame_id != frame
            and observed.frame_id == frame
        ):
            caller = self.previous_line(frame, observed.step)
            if caller is not None:
                return caller
        return position

    def previous_line(self, frame: int, before: int) -> Step | None:
        row = self.db.execute(
            "SELECT MAX(step) FROM steps WHERE frame_id = ? AND event_type = 'LINE' AND step < ?",
            (frame, before),
        ).fetchone()
        return None if row[0] is None else self.reader.position(row[0])

    def expand_access(
        self,
        node: Explanation,
        expression: ast.expr,
        origin: WriteOrigin,
        position: Step,
        parameter: bool,
        depth: int | None,
    ) -> None:
        if parameter:
            self.parameter(node, expression, position, depth)
            return
        if position.line_number <= 0 or origin.observed_step <= position.step:
            node.status, node.reason = (
                "program_start",
                "Value was present at the first recorded event for its scope",
            )
            return
        read = _Read(position, position.frame_id, origin.observed_step)
        try:
            statement = self.source(position.filename).statement(position.line_number)
            read = self.before_statement(read, statement)
            self.write_inputs(node, expression, statement, read, origin, depth)
        except _SOURCE_ERRORS as error:
            node.children.append(self.unresolved(node.expression, read, str(error)))

    def before_statement(self, read: _Read, statement: ast.stmt) -> _Read:
        position = read.position
        end = last_write_line(statement)
        if end == statement.lineno:
            return read
        while True:
            previous = self.previous_line(read.frame, position.step)
            if (
                previous is None
                or not statement.lineno <= previous.line_number <= end
                or previous.line_number == position.line_number == statement.lineno
            ):
                break
            position = previous
        return _Read(position, read.frame, read.through)

    def write_inputs(
        self,
        node: Explanation,
        expression: ast.expr,
        statement: ast.stmt,
        read: _Read,
        origin: WriteOrigin,
        depth: int | None,
    ) -> None:
        root = root_name(expression)
        if (
            isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign))
            and statement.value is not None
        ):
            targets = (
                statement.targets
                if isinstance(statement, ast.Assign)
                else [statement.target]
            )
            if origin.mutation:
                candidates = [
                    target
                    for target in targets
                    if isinstance(target, (ast.Attribute, ast.Subscript, ast.Name))
                    and self.mutates(target, expression, read, node)
                ]
                if len(candidates) != 1:
                    raise ValueError(
                        "The mutated object could not be linked to a unique assignment target"
                    )
                target: ast.expr
                target, rhs = candidates[0], statement.value
                prior = (
                    target.value
                    if isinstance(target, (ast.Attribute, ast.Subscript))
                    else target
                )
                if not (
                    isinstance(target, ast.Attribute)
                    and isinstance(expression, ast.Attribute)
                    and target.attr == expression.attr
                    and not isinstance(statement, ast.AugAssign)
                    and self.same_object(target.value, expression.value, read, node)
                ):
                    node.children.extend(self.inputs(prior, read, depth))
                if isinstance(target, ast.Subscript):
                    node.children.extend(self.inputs(target.slice, read, depth))
            else:
                matches = [
                    part
                    for target in targets
                    if root is not None
                    and (part := unpack(target, statement.value, root))
                ]
                if len(matches) != 1:
                    raise ValueError(
                        "No unique assignment to this binding on the writer line"
                    )
                target, rhs = matches[0]
                if isinstance(statement, ast.AugAssign):
                    node.children.extend(self.inputs(target, read, depth))
                elif isinstance(target, ast.Name) and not isinstance(
                    expression, ast.Name
                ):
                    rhs = _replace_root(expression, rhs)
            whole_result = (
                node.value
                if rhs is statement.value
                and isinstance(expression, ast.Name)
                and any(
                    isinstance(item, ast.Name) and item is target for item in targets
                )
                and not origin.mutation
                and not isinstance(statement, ast.AugAssign)
                else None
            )
            if (
                not isinstance(rhs, ast.Name)
                or origin.mutation
                or isinstance(statement, ast.AugAssign)
            ):
                node.kind = "write"
            operands = self.inputs(rhs, read, depth, result=whole_result)
            if (
                isinstance(statement, ast.AugAssign)
                and isinstance(statement.op, ast.Add)
                and not origin.mutation
                and len(node.children) == len(operands) == 1
                and (prior_value := node.children[0].value) is not None
                and prior_value.value == {"type": "int", "repr": "0"}
                and (increment := operands[0].value) is not None
                and increment.value.get("type") == "int"
                and node.value is not None
                and node.value.value == increment.value
            ):
                node.children[0].context_only = True
            node.children.extend(operands)
        elif isinstance(statement, (ast.If, ast.While)) and not origin.mutation:
            assignments = [
                part.value
                for part in ast.walk(statement.test)
                if isinstance(part, ast.NamedExpr)
                and isinstance(part.target, ast.Name)
                and part.target.id == root
            ]
            if len(assignments) != 1:
                raise ValueError("No unique named expression on the writer line")
            rhs = _replace_root(expression, assignments[0])
            node.kind = "write"
            node.children.extend(
                self.inputs(
                    rhs,
                    read,
                    depth,
                    result=node.value if isinstance(expression, ast.Name) else None,
                )
            )
        elif (
            isinstance(statement, (ast.For, ast.AsyncFor))
            and root is not None
            and unpack(statement.target, statement.iter, root)
        ):
            node.children.extend(self.inputs(statement.iter, read, depth))
            node.children.append(
                self.loop_index(statement, read, origin.observed_step, depth)
            )
        elif isinstance(statement, (ast.With, ast.AsyncWith)) and root is not None:
            contexts = [
                item
                for item in statement.items
                if item.optional_vars is not None
                and unpack(item.optional_vars, item.context_expr, root)
            ]
            if len(contexts) != 1:
                raise ValueError(
                    "No unique context manager binds this value on the writer line"
                )
            context = contexts[0].context_expr
            node.children.extend(self.inputs(context, read, depth))
            hook = "__aenter__" if isinstance(statement, ast.AsyncWith) else "__enter__"
            invocations = self.direct_calls(read)
            entries = [
                call
                for call in invocations
                if self.reader.position(call.entry).function_name == hook
            ]
            if len(statement.items) == 1 and len(entries) == 1:
                node.children.append(
                    self.return_node(
                        f"{ast.unparse(context)}.{hook}()", entries[0], read, depth
                    )
                )
            else:
                node.children.append(
                    self.external(
                        f"{ast.unparse(context)}.{hook}()",
                        read,
                        [],
                        node.value
                        if isinstance(contexts[0].optional_vars, ast.Name)
                        else None,
                        depth,
                    )
                )
        elif (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and origin.mutation
        ):
            node.kind = "write"
            call = statement.value
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            if (
                receiver is not None
                and root_name(receiver) is not None
                and self.mutates(receiver, expression, read, node, receiver=True)
                and self.builtin_mutator(call, receiver, read)
            ):
                node.children.extend(self.inputs(receiver, read, depth))
                for argument in _arguments(call):
                    node.children.extend(self.inputs(argument, read, depth))
            else:
                node.children.append(self.call_node(call, read, depth, frozenset()))
        else:
            raise ValueError(
                "Recorded change cannot be attributed to a supported write on this line"
            )

    def builtin_mutator(self, call: ast.Call, receiver: ast.expr, read: _Read) -> bool:
        assert isinstance(call.func, ast.Attribute)
        value = self.resolve(receiver, read)
        object_id = value.value.get("object_id")
        if not isinstance(object_id, int):
            return False
        methods = {
            "list": {"append", "extend", "insert", "pop", "remove", "clear", "reverse"},
            "dict": {"update", "setdefault", "pop", "popitem", "clear"},
            "set": {
                "add",
                "update",
                "remove",
                "discard",
                "clear",
                "pop",
                "intersection_update",
                "difference_update",
                "symmetric_difference_update",
            },
        }
        return call.func.attr in methods.get(value.objects[object_id]["type"], set())

    def mutates(
        self,
        target: ast.expr,
        expression: ast.expr,
        read: _Read,
        node: Explanation,
        *,
        receiver: bool = False,
    ) -> bool:
        root = root_name(expression)
        if root is None:
            return False
        base = (
            target
            if receiver or not isinstance(target, (ast.Attribute, ast.Subscript))
            else target.value
        )
        try:
            aliased = self.resolve(base, read).value.get("object_id")
            observed = self.observed_value(ast.Name(id=root, ctx=ast.Load()), node)
        except EXPRESSION_ERRORS:
            return False
        return isinstance(aliased, int) and aliased in observed.objects

    def same_object(
        self, target: ast.expr, expression: ast.expr, read: _Read, node: Explanation
    ) -> bool:
        try:
            object_id = self.resolve(target, read).value.get("object_id")
            return isinstance(object_id, int) and (
                object_id
                == self.observed_value(expression, node).value.get("object_id")
            )
        except EXPRESSION_ERRORS:
            return False

    def observed_value(self, expression: ast.expr, node: Explanation) -> RecordedValue:
        return self.resolve(
            expression,
            _Read(
                self.reader.position(node.observed_step),
                node.observed_frame,
                node.observed_step,
            ),
        )

    def inputs(
        self,
        expr: ast.expr,
        read: _Read,
        depth: int | None,
        *,
        scoped: frozenset[str] = frozenset(),
        result: RecordedValue | None = None,
    ) -> list[Explanation]:
        if isinstance(expr, ast.Constant) or (
            isinstance(expr, ast.UnaryOp)
            and isinstance(expr.op, (ast.UAdd, ast.USub))
            and isinstance(expr.operand, ast.Constant)
            and type(expr.operand.value) in {int, float, complex}
        ):
            return [self.leaf(ast.unparse(expr), read, self.resolve(expr, read), depth)]
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            try:
                literal = ast.literal_eval(expr)
            except ValueError:
                pass
            else:
                description = repr(literal)
                node = self.leaf(
                    ast.unparse(expr),
                    read,
                    RecordedValue(
                        {
                            "type": type(literal).__name__,
                            "repr": description
                            if len(description) <= 200
                            else description[:197] + "...",
                        },
                        {},
                    ),
                    depth,
                )
                node.literal_size = (
                    sum(isinstance(item, ast.Constant) for item in ast.walk(expr)) or 1
                )
                return [node]
        if isinstance(expr, _ACCESS) and root_name(expr) is not None:
            if any(
                isinstance(item, ast.Name) and item.id in scoped
                for item in ast.walk(expr)
            ):
                return [
                    self.unresolved(
                        ast.unparse(expr),
                        read,
                        "Comprehension-local reads are unavailable before the write",
                    )
                ]
            if isinstance(expr, ast.Attribute) and hasattr(expr, "lineno"):
                calls = [
                    call
                    for call in self.direct_calls(read)
                    if call.coordinates == span(expr)
                    and self.reader.position(call.entry).function_name == expr.attr
                ]
                if len(calls) == 1:
                    return [self.return_node(ast.unparse(expr), calls[0], read, depth)]
            if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Slice):
                return [
                    node
                    for part in (
                        expr.value,
                        expr.slice.lower,
                        expr.slice.upper,
                        expr.slice.step,
                    )
                    if part is not None
                    for node in self.inputs(part, read, depth, scoped=scoped)
                ]
            inputs = [self.access(expr, read, depth)]
            path: ast.expr = expr
            while isinstance(path, (ast.Attribute, ast.Subscript)):
                if isinstance(path, ast.Subscript) and not isinstance(
                    path.slice, ast.Constant
                ):
                    inputs.extend(self.inputs(path.slice, read, depth, scoped=scoped))
                path = path.value
            return inputs
        if isinstance(expr, ast.Call):
            return [self.call_node(expr, read, depth, scoped, result)]
        if isinstance(expr, ast.BoolOp):
            return self.bool_inputs(expr, read, depth, scoped, result)
        if isinstance(
            expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            if isinstance(expr, ast.GeneratorExp):
                return [
                    *self.inputs(expr.generators[0].iter, read, depth, scoped=scoped),
                    self.unresolved(
                        ast.unparse(expr),
                        read,
                        "Generator body reads happen during iteration",
                    ),
                ]
            captured_id = None if result is None else result.value.get("object_id")
            empty = (
                result is not None
                and isinstance(captured_id, int)
                and not result.objects[captured_id]["items"]
            )
            inputs = []
            for generator in expr.generators:
                if empty and scoped:
                    inputs.append(
                        self.unresolved(
                            ast.unparse(generator.iter),
                            read,
                            "Execution of this nested iterable was not recorded",
                        )
                    )
                    continue
                inputs.extend(self.inputs(generator.iter, read, depth, scoped=scoped))
                scoped |= frozenset(
                    item.id
                    for item in ast.walk(generator.target)
                    if isinstance(item, ast.Name)
                )
            elements = (
                (expr.key, expr.value)
                if isinstance(expr, ast.DictComp)
                else (expr.elt,)
            )
            if empty:
                return inputs
            for element in elements:
                inputs.extend(self.inputs(element, read, depth, scoped=scoped))
            return inputs
        if isinstance(expr, (ast.IfExp, ast.Lambda, ast.NamedExpr)):
            return [
                self.unresolved(
                    ast.unparse(expr),
                    read,
                    "The executed reads of this expression are unavailable",
                )
            ]
        if isinstance(expr, (ast.Attribute, ast.Subscript)):
            dependencies = self.inputs(expr.value, read, depth, scoped=scoped)
            if isinstance(expr, ast.Subscript):
                dependencies.extend(self.inputs(expr.slice, read, depth, scoped=scoped))
            return dependencies
        inputs = [
            dependency
            for child in ast.iter_child_nodes(expr)
            if isinstance(child, ast.expr)
            for dependency in self.inputs(child, read, depth, scoped=scoped)
        ]
        return inputs or [
            self.unresolved(
                ast.unparse(expr), read, "No recorded inputs for this expression"
            )
        ]

    def bool_inputs(
        self,
        expr: ast.BoolOp,
        read: _Read,
        depth: int | None,
        scoped: frozenset[str],
        result: RecordedValue | None,
    ) -> list[Explanation]:
        nodes: list[Explanation] = []
        for index, operand in enumerate(expr.values):
            last = index == len(expr.values) - 1
            parts = self.inputs(
                operand, read, depth, scoped=scoped, result=result if last else None
            )
            nodes.extend(parts)
            if last:
                break
            value = parts[0].value if len(parts) == 1 else None
            truth = None if value is None else _recorded_truth(value)
            if truth is None:
                nodes.append(
                    self.unresolved(
                        ast.unparse(expr),
                        read,
                        "Cannot verify which remaining operands ran",
                    )
                )
                break
            if truth == isinstance(expr.op, ast.Or):
                break
            for part in parts:
                part.context_only = True
        return nodes

    def leaf(
        self, text: str, read: _Read, value: RecordedValue, depth: int | None
    ) -> Explanation:
        status = "depth_limit" if depth == 0 else "literal"
        return self.node(text, read.position, read, value, status)

    def loop_index(
        self,
        loop: ast.For | ast.AsyncFor,
        read: _Read,
        observed: int,
        depth: int | None,
    ) -> Explanation:
        first_body = loop.body[0].lineno
        if first_body <= loop.lineno:
            return self.unresolved(
                "element index", read, "The loop body has no separate recorded line"
            )
        rows = self.db.execute(
            "SELECT step, line_number FROM steps WHERE frame_id = ? AND event_type = 'LINE' AND step <= ? ORDER BY step DESC",
            (read.frame, observed),
        )
        if next(rows, None) != (observed, first_body):
            return self.unresolved(
                "element index",
                read,
                "This step cannot be matched to a loop-body entry",
            )
        entries = 0
        later = first_body
        end = loop.end_lineno or first_body
        for _, line in rows:
            if not loop.lineno <= line <= end:
                break
            if loop.lineno <= line < first_body and later == first_body:
                entries += 1
            later = line
        if not entries:
            return self.unresolved(
                "element index", read, "No recorded iteration boundary"
            )
        return self.leaf(
            "element index",
            read,
            RecordedValue({"type": "int", "repr": str(entries - 1)}, {}),
            depth,
        )

    def call_node(
        self,
        expr: ast.Call,
        read: _Read,
        depth: int | None,
        scoped: frozenset[str],
        result: RecordedValue | None = None,
    ) -> Explanation:
        text = ast.unparse(expr)
        calls = [
            call for call in self.direct_calls(read) if call.coordinates == span(expr)
        ]
        if self.recorded_class(expr.func, read):
            initializers = [
                call
                for call in calls
                if self.reader.position(call.entry).function_name
                in _CONSTRUCTOR_METHODS
            ]
            position = (
                self.reader.position(initializers[-1].entry)
                if initializers
                else read.position
            )
            node = self.node(
                text,
                position,
                read,
                result,
                "depth_limit" if depth == 0 else "constructor",
            )
            node.kind = "call"
            if result is not None:
                node.observed_step = read.through
            if depth != 0:
                node.children = [
                    child
                    for argument in _arguments(expr)
                    for child in self.inputs(
                        argument, read, _next_depth(depth), scoped=scoped
                    )
                ]
            return node
        calls = [call for call in calls if self.matches_callable(expr.func, call, read)]
        if len(calls) == 1 and (
            result is None
            or "object_id" in result.value
            or result.value == calls[0].result
        ):
            return self.return_node(text, calls[0], read, depth)
        reason = (
            "Multiple recorded invocations share this expression"
            if len(calls) > 1
            else None
        )
        args = self.argument_nodes(expr, read, depth, scoped=scoped)
        node = self.external(text, read, args, result, depth, reason)
        if not calls and self.dict_view(expr, read):
            node.kind = "input"
            if depth != 0:
                node.status, node.reason = None, None
        elif not calls and depth != 0 and self.native_method(expr, read):
            node.status, node.reason = "built-in", None
        return node

    def native_method(self, call: ast.Call, read: _Read) -> bool:
        method = call.func
        if not isinstance(method, ast.Attribute):
            return False
        try:
            receiver = self.resolve(method.value, read)
        except EXPRESSION_ERRORS:
            return False
        object_id = receiver.value.get("object_id")
        name = (
            receiver.objects[object_id]["type"]
            if isinstance(object_id, int)
            else receiver.value.get("type")
        )
        if not isinstance(name, str):
            return False
        builtin = {"str": str, "dict": dict}.get(name)
        return isinstance(getattr(builtin, method.attr, None), MethodDescriptorType)

    def dict_view(self, call: ast.Call, read: _Read) -> bool:
        method = call.func
        if (
            not isinstance(method, ast.Attribute)
            or method.attr not in {"keys", "values", "items"}
            or call.args
            or call.keywords
        ):
            return False
        try:
            receiver = self.resolve(method.value, read)
        except EXPRESSION_ERRORS:
            return False
        object_id = receiver.value.get("object_id")
        return (
            isinstance(object_id, int) and receiver.objects[object_id]["type"] == "dict"
        )

    def recorded_class(self, function: ast.expr, read: _Read) -> bool:
        qualified = self.class_qualname(function, read)
        if qualified is None:
            return False
        name = qualified.rsplit(".", maxsplit=1)[-1]
        # The class body records its namespace even when the initializer has no trace.
        for (step,) in self.db.execute(
            """SELECT step FROM steps
            WHERE event_type = 'PY_RETURN' AND function_name = ? AND step < ?""",
            (name, read.position.step),
        ):
            namespace = self.state(step)["stack"][-1]["locals"]
            match namespace:
                case {
                    "__module__": {"repr": str(module)},
                    "__qualname__": {"repr": str(qualname)},
                }:
                    if module[1:-1] + "." + qualname[1:-1] == qualified:
                        return True
        return False

    def class_qualname(self, function: ast.expr, read: _Read) -> str | None:
        value: Value | None
        attributes: list[str] = []
        while True:
            try:
                value = self.resolve(function, read).value
                break
            except EXPRESSION_ERRORS:
                if isinstance(function, ast.Attribute):
                    attributes.append(function.attr)
                    function = function.value
                    continue
            if not isinstance(function, ast.Name):
                return None
            value = next(
                (
                    frame["locals"][function.id]
                    for frame in self.state(read.position.step)["stack"]
                    if frame["function_name"] == "<module>"
                    and frame["filename"] == read.position.filename
                    and function.id in frame["locals"]
                ),
                None,
            )
            break
        if value is None:
            return None
        description = value.get("repr")
        if not isinstance(description, str):
            return None
        if description.startswith("<class '") and description.endswith("'>"):
            name = description.removeprefix("<class '").removesuffix("'>")
        elif (
            attributes
            and value.get("type") == "module"
            and description.startswith("<module '")
        ):
            name = description.split("'", maxsplit=2)[1]
        else:
            return None
        return ".".join([name, *reversed(attributes)])

    def argument_nodes(
        self,
        call: ast.Call,
        read: _Read,
        depth: int | None,
        *,
        scoped: frozenset[str] = frozenset(),
    ) -> list[Explanation]:
        if depth == 0:
            return []
        receiver = [call.func.value] if isinstance(call.func, ast.Attribute) else []
        remaining = _next_depth(depth)
        nodes = []
        for argument in [*receiver, *_arguments(call)]:
            if isinstance(argument, (*_ACCESS, ast.Constant, ast.Call)):
                nodes.extend(self.inputs(argument, read, remaining, scoped=scoped))
            else:
                node = self.unresolved(
                    ast.unparse(argument),
                    read,
                    "Intermediate argument value was not recorded",
                )
                if remaining != 0:
                    node.children = self.inputs(
                        argument, read, _next_depth(remaining), scoped=scoped
                    )
                nodes.append(node)
        return nodes

    def external(
        self,
        text: str,
        read: _Read,
        args: list[Explanation],
        value: RecordedValue | None,
        depth: int | None,
        reason: str | None = None,
    ) -> Explanation:
        node = self.node(
            text,
            read.position,
            read,
            value,
            "depth_limit" if depth == 0 else "unresolved",
            reason or "Call outside recorded code or no verified call boundary",
        )
        if depth != 0:
            node.children = args
        node.kind = "call"
        if value is not None:
            node.observed_step = read.through
        return node

    def invocation(self, frame: int) -> _Invocation | None:
        site = (
            """s.caller_step, s.line, s.end_line, s.column_number, s.end_column,
            s.positional_count, s.positional_only"""
            if self.has_sites
            else "NULL, NULL, NULL, NULL, NULL, NULL, NULL"
        )
        join = "LEFT JOIN call_sites AS s USING (frame_id)" if self.has_sites else ""
        row = self.db.execute(
            f"SELECT entry_step, exit_step, arguments_json, return_json, {site} FROM invocations {join} WHERE frame_id = ?",
            (frame,),
        ).fetchone()
        if row is None:
            return None
        (
            entry,
            exit_,
            arguments,
            result,
            caller,
            line,
            end,
            col,
            end_col,
            positional,
            only,
        ) = row
        return _Invocation(
            frame,
            entry,
            exit_,
            cast("Locals", self.values.load(arguments)),
            None if result is None else cast("ReprValue", self.values.load(result)),
            caller,
            None if line is None else (line, end, col, end_col),
            positional,
            only,
        )

    def direct_calls(self, read: _Read) -> list[_Invocation]:
        if not self.has_sites:
            return []
        return [
            call
            for (frame,) in self.db.execute(
                """SELECT s.frame_id FROM call_sites AS s JOIN invocations AS i USING (frame_id)
                JOIN steps AS caller ON caller.step = s.caller_step
                WHERE s.caller_step BETWEEN ? AND ? AND caller.frame_id = ? AND i.entry_step <= ?
                ORDER BY i.entry_step""",
                (read.position.step, read.through, read.frame, read.through),
            )
            if (call := self.invocation(frame)) is not None
        ]

    def matches_callable(
        self, function: ast.expr, call: _Invocation, read: _Read
    ) -> bool:
        name = self.reader.position(call.entry).function_name
        if isinstance(function, ast.Name):
            if function.id == name:
                return True
            try:
                value = self.resolve(function, read).value
            except EXPRESSION_ERRORS:
                return False
            if value.get("type") == "function" and isinstance(
                description := value.get("repr"), str
            ):
                qualified = description.removeprefix("<function ").partition(" at ")[0]
                return qualified.rsplit(".", maxsplit=1)[-1] == name
        return isinstance(function, ast.Attribute) and function.attr == name

    def return_node(
        self, text: str, call: _Invocation, read: _Read, depth: int | None
    ) -> Explanation:
        if call.result is None or call.exit is None or call.exit > read.through:
            node = self.unresolved(
                text, read, "No recorded return for this invocation within the write"
            )
            node.kind = "call"
            return node
        position = self.reader.position(call.exit)
        node = self.node(
            text,
            position,
            _Read(position, call.frame, call.exit),
            RecordedValue(call.result, {}),
        )
        node.kind = "call"
        if depth == 0:
            node.status, node.reason = "depth_limit", "Requested depth reached"
        else:
            self.pending.append(
                partial(self.expand_return, node, position, _next_depth(depth))
            )
        return node

    def expand_return(
        self, node: Explanation, position: Step, depth: int | None
    ) -> None:
        earlier = self.previous_line(position.frame_id, position.step)
        read = _Read(earlier or position, position.frame_id, position.step)
        try:
            statement = self.source(position.filename).statement(position.line_number)
            if not isinstance(statement, ast.Return):
                raise TypeError(
                    "Return is implicit or has no supported source statement"
                )
            if statement.value is None:
                node.children.append(
                    self.leaf(
                        "None",
                        read,
                        RecordedValue({"type": "NoneType", "repr": "None"}, {}),
                        depth,
                    )
                )
            elif earlier is None or not statement.lineno <= earlier.line_number <= (
                statement.end_lineno or statement.lineno
            ):
                raise ValueError(
                    "No recorded pre-return state on this source statement"
                )
            else:
                node.children.extend(
                    self.inputs(
                        statement.value,
                        self.before_statement(read, statement),
                        depth,
                        result=node.value,
                    )
                )
        except _SOURCE_ERRORS as error:
            node.children.append(self.unresolved("return inputs", read, str(error)))

    def parameter(
        self, node: Explanation, expression: ast.expr, position: Step, depth: int | None
    ) -> None:
        call = self.invocation(position.frame_id)
        name = root_name(expression)
        if call is None or call.caller is None or call.coordinates is None:
            node.status = (
                "program_start" if position.step == 1 else "recording_boundary"
            )
            node.reason = "No direct recorded caller for this frame"
            return
        caller = self.reader.position(call.caller)
        read = _Read(caller, caller.frame_id, call.entry)
        try:
            source = self.source(caller.filename)
            if name is None or name not in call.arguments:
                raise ValueError(
                    "The invocation has no matching recorded argument expression"
                )
            if call_expr := source.calls.get(call.coordinates):
                argument = self.argument(call_expr, name, call, read)
            elif (
                (attribute := source.attributes.get(call.coordinates)) is not None
                and position.function_name == attribute.attr
                and name == next(iter(call.arguments))
            ):
                argument = attribute.value
                if self.resolve(argument, read).value != call.arguments[name]:
                    raise ValueError(
                        "The recorded receiver differs from the attribute receiver"
                    )
            else:
                statement = source.statement(caller.line_number)
                if (
                    position.function_name not in {"__enter__", "__aenter__"}
                    or not isinstance(statement, (ast.With, ast.AsyncWith))
                    or len(statement.items) != 1
                    or name != next(iter(call.arguments))
                ):
                    raise ValueError(
                        "The invocation has no matching recorded argument expression"
                    )
                argument = statement.items[0].context_expr
                if self.resolve(argument, read).value != call.arguments[name]:
                    raise ValueError(
                        "The recorded receiver differs from the context expression"
                    )
            if not isinstance(expression, ast.Name):
                argument = _replace_root(expression, argument)
            node.children.extend(self.inputs(argument, read, depth))
        except _SOURCE_ERRORS as error:
            node.children.append(self.unresolved(node.expression, read, str(error)))

    def argument(
        self, source: ast.Call, name: str, call: _Invocation, read: _Read
    ) -> ast.expr:
        if any(isinstance(arg, ast.Starred) for arg in source.args) or any(
            kw.arg is None for kw in source.keywords
        ):
            raise ValueError("Expanded call arguments have no recorded binding map")
        names = list(call.arguments)
        index = names.index(name)
        if index >= (call.positional_only or 0):
            for keyword in source.keywords:
                if name == keyword.arg:
                    return keyword.value
        if call.positional is None or index >= call.positional:
            raise ValueError("No explicit caller expression for this parameter")
        shifts: list[tuple[int, ast.expr | None]] = [(0, None)]
        if self.reader.position(
            call.entry
        ).function_name in _CONSTRUCTOR_METHODS and self.recorded_class(
            source.func, read
        ):
            shifts = [(1, source.func)]
        elif isinstance(source.func, ast.Attribute) and names:
            try:
                receiver = self.resolve(source.func.value, read).value
            except EXPRESSION_ERRORS:
                receiver = None
            if (
                receiver is not None
                and ("object_id" in receiver or receiver.get("type") == "type")
                and receiver == call.arguments[names[0]]
            ):
                shifts.append((1, source.func.value))
        candidates: list[ast.expr | None] = []
        keywords = {keyword.arg for keyword in source.keywords}
        for offset, implicit in shifts:
            explicit = names[offset : min(offset + len(source.args), call.positional)]
            if keywords.intersection(explicit):
                continue
            mismatch = False
            for parameter, argument in zip(explicit, source.args, strict=False):
                if isinstance(argument, (*_ACCESS, ast.Constant)):
                    try:
                        if (
                            self.resolve(argument, read).value
                            != call.arguments[parameter]
                        ):
                            mismatch = True
                            break
                    except EXPRESSION_ERRORS:
                        pass
            if mismatch:
                continue
            if index < offset:
                candidates.append(implicit)
            elif index - offset < len(source.args):
                candidates.append(source.args[index - offset])
            else:
                candidates.append(None)
        if len(candidates) != 1:
            raise ValueError(
                "The recorded arguments do not identify a unique caller expression"
            )
        if candidates[0] is None:
            raise ValueError(
                "The parameter uses a default or has no explicit recorded argument"
            )
        return candidates[0]


def _arguments(call: ast.Call) -> list[ast.expr]:
    return [*call.args, *(keyword.value for keyword in call.keywords)]


def _recorded_truth(value: RecordedValue) -> bool | None:
    raw = value.value
    if "object_id" in raw:
        return None
    try:
        parsed = ast.literal_eval(raw["repr"])
    except (SyntaxError, ValueError):
        return None
    return bool(parsed) if type(parsed).__name__ == raw["type"] else None


def _replace_root(path: ast.expr, value: ast.expr) -> ast.expr:
    if isinstance(path, ast.Subscript):
        base = _replace_root(path.value, value)
        if isinstance(base, (ast.List, ast.Tuple)):
            try:
                index = ast.literal_eval(path.slice)
                if isinstance(index, int):
                    return base.elts[index]
            except (ValueError, IndexError):
                pass
        return ast.Subscript(value=base, slice=path.slice, ctx=ast.Load())
    if isinstance(path, ast.Attribute):
        return ast.Attribute(
            value=_replace_root(path.value, value), attr=path.attr, ctx=ast.Load()
        )
    return value


def _next_depth(depth: int | None) -> int | None:
    return None if depth is None else max(0, depth - 1)
