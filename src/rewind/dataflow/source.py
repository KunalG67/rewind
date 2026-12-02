import ast
import tokenize
from dataclasses import dataclass

from rewind.storage.history import SourceSpan

type WriteStatement = (
    ast.Assign
    | ast.AnnAssign
    | ast.AugAssign
    | ast.For
    | ast.AsyncFor
    | ast.With
    | ast.AsyncWith
    | ast.Expr
    | ast.Return
    | ast.If
    | ast.While
)
_WRITES = (
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
    ast.For,
    ast.AsyncFor,
    ast.With,
    ast.AsyncWith,
    ast.Expr,
    ast.Return,
    ast.If,
    ast.While,
)


@dataclass(frozen=True, slots=True)
class Source:
    """Index parsed statements and calls in a recorded source file."""

    lines: list[str]
    writes: list[WriteStatement]
    calls: dict[SourceSpan, ast.Call]
    attributes: dict[SourceSpan, ast.Attribute]

    @classmethod
    def read(cls, filename: str) -> "Source":
        """Parse source without executing any code."""
        with tokenize.open(filename) as file:
            text = file.read()
        nodes = list(ast.walk(ast.parse(text, filename=filename)))
        return cls(
            text.splitlines(),
            [
                node
                for node in nodes
                if isinstance(node, _WRITES)
                and (
                    not isinstance(node, (ast.If, ast.While))
                    or any(
                        isinstance(part, ast.NamedExpr) for part in ast.walk(node.test)
                    )
                )
            ],
            {span(node): node for node in nodes if isinstance(node, ast.Call)},
            {span(node): node for node in nodes if isinstance(node, ast.Attribute)},
        )

    def statement(self, line: int) -> WriteStatement:
        """Find the single relevant statement covering a recorded line."""
        candidates = [
            node for node in self.writes if node.lineno <= line <= last_write_line(node)
        ]
        if len(candidates) != 1:
            raise ValueError(
                "Source line has multiple possible statements"
                if candidates
                else "No supported write on this source line"
            )
        return candidates[0]


def last_write_line(node: ast.stmt) -> int:
    """Return the end of a write statement or a compound statement's header."""
    if isinstance(node, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
        return max(node.lineno, node.body[0].lineno - 1)
    if isinstance(node, (ast.If, ast.While)):
        return node.test.end_lineno or node.lineno
    return node.end_lineno or node.lineno


def span(node: ast.expr) -> SourceSpan:
    """Return the source coordinates used by Python's call instructions."""
    return (
        node.lineno,
        node.end_lineno or node.lineno,
        node.col_offset,
        node.end_col_offset or 0,
    )


def root_name(expression: ast.expr) -> str | None:
    """Find the local at the root of an access expression."""
    while isinstance(expression, (ast.Attribute, ast.Subscript)):
        expression = expression.value
    return expression.id if isinstance(expression, ast.Name) else None


def unpack(
    target: ast.expr, expression: ast.expr, name: str
) -> tuple[ast.expr, ast.expr] | None:
    """Select the assignment target and its matching input."""
    if isinstance(target, ast.Starred):
        return unpack(target.value, expression, name)
    if isinstance(target, (ast.Tuple, ast.List)):
        fixed = not any(isinstance(item, ast.Starred) for item in target.elts)
        for index, item in enumerate(target.elts):
            if (
                fixed
                and isinstance(expression, (ast.Tuple, ast.List))
                and len(expression.elts) == len(target.elts)
            ):
                part = expression.elts[index]
            elif fixed and root_name(expression) is not None:
                part = ast.Subscript(
                    value=expression, slice=ast.Constant(index), ctx=ast.Load()
                )
            else:
                part = expression
            if result := unpack(item, part, name):
                return result
        return None
    return (target, expression) if root_name(target) == name else None
