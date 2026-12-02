import re
import sqlite3
import tokenize
from contextlib import closing
from functools import cache
from pathlib import Path

from rewind.dataflow import DataFlow
from rewind.dataflow.render import render_tree, walk_tree
from rewind.navigation import Navigator
from rewind.navigation.expressions import EXPRESSION_ERRORS
from rewind.query.commands import show_query
from rewind.query.history import TraceQueries
from rewind.storage.reader import TraceReader
from rewind.storage.state import open_trace

_BREAKPOINT = re.compile(r"(.+?):([0-9]+)(?:\s+if\s+(.+))?")
_HELP = """\
s/step, sb/back        step forward or back
n/next, p/prev         step over calls
f/finish, rf           go to the frame return or start
c/continue, rc         continue to a breakpoint forward or back
goto N                 jump to a step
b file:line [if cond]  add a breakpoint
bl, bd N               list or delete breakpoints
print expr             inspect a local, attribute, or item
when x, writer x       find value changes or the last writer
first cond, last cond  find the earliest or latest matching step
calls fn               list invocations of a function
                       append --jump to a query to move to its result
why expr [--jump N]    explain a value and optionally jump to node N
stack, list, where     show the stack, nearby source, or current location
help, q                show help or quit"""


def replay(database: Path) -> None:
    """Run the interactive prompt for a recorded trace."""
    with closing(open_trace(database)) as connection:
        _prompt(Navigator(TraceReader(connection)), connection)


def _prompt(navigator: Navigator, connection: sqlite3.Connection) -> None:
    moves = {
        "s": navigator.step,
        "step": navigator.step,
        "sb": navigator.step_back,
        "back": navigator.step_back,
        "n": navigator.next,
        "next": navigator.next,
        "p": navigator.prev,
        "prev": navigator.prev,
        "f": navigator.finish,
        "finish": navigator.finish,
        "rf": navigator.reverse_finish,
        "c": navigator.continue_,
        "continue": navigator.continue_,
        "rc": navigator.reverse_continue,
    }
    queries: TraceQueries | None = None
    dataflow: DataFlow | None = None

    @cache
    def source(filename: str) -> list[str]:
        try:
            with tokenize.open(filename) as file:
                return file.read().splitlines()
        except (OSError, SyntaxError, UnicodeError):
            return []

    def where() -> None:
        position = navigator.position
        print(
            f"Step {position.step} {position.event_type} "
            f"{position.filename}:{position.line_number} in {position.function_name}"
        )
        lines = source(position.filename)
        if 1 <= position.line_number <= len(lines):
            print(f"  {lines[position.line_number - 1]}")
        else:
            print("  <source line unavailable>")

    where()
    while True:
        try:
            parts = input("rewind> ").split(maxsplit=1)
        except (EOFError, KeyboardInterrupt):
            return
        if not parts:
            continue
        command = parts[0]
        argument = parts[1] if len(parts) == 2 else ""
        try:
            if command == "q":
                return
            if command in moves:
                moves[command]()
                where()
            elif command == "goto":
                navigator.goto(int(argument))
                where()
            elif command == "b":
                match = _BREAKPOINT.fullmatch(argument)
                if match is None:
                    raise ValueError("Expected b file:line [if cond]")
                filename, line, condition = match.groups()
                breakpoint = navigator.add_breakpoint(
                    Path(filename).resolve(), int(line), condition
                )
                print(
                    f"Breakpoint {breakpoint.id} at {breakpoint.filename}:{breakpoint.line_number}"
                )
            elif command == "bl":
                for breakpoint in navigator.breakpoints:
                    condition = (
                        f" if {breakpoint.condition}"
                        if breakpoint.condition is not None
                        else ""
                    )
                    print(
                        f"{breakpoint.id} {breakpoint.filename}:{breakpoint.line_number}{condition}"
                    )
            elif command == "bd":
                navigator.delete_breakpoint(int(argument))
            elif command == "print":
                print(navigator.inspect(argument))
            elif command == "why":
                if dataflow is None:
                    dataflow = DataFlow(connection)
                jump_match = re.search(r"\s+--jump\s+([0-9]+)$", argument)
                path = (
                    argument if jump_match is None else argument[: jump_match.start()]
                )
                tree = dataflow.explain(path, navigator.position.step)
                print(render_tree(tree))
                if jump_match is not None:
                    node_id = int(jump_match[1])
                    target_node = next(
                        (node for _, node in walk_tree(tree) if node.id == node_id),
                        None,
                    )
                    if target_node is None:
                        raise ValueError(f"No explanation node {node_id}")
                    navigator.goto(target_node.step)
                    where()
            elif command in {"when", "first", "last", "calls", "writer"}:
                if queries is None:
                    queries = TraceQueries(connection)
                jump = argument.endswith(" --jump")
                expression = (
                    argument.removesuffix(" --jump").rstrip() if jump else argument
                )
                target = show_query(
                    queries, command, expression, step=navigator.position.step
                )
                if jump and target is not None:
                    navigator.goto(target)
                    where()
            elif command == "stack":
                for frame in navigator.state["stack"]:
                    print(
                        f"#{frame['frame_id']} {frame['function_name']} "
                        f"{frame['filename']}:{frame['line_number']}"
                    )
            elif command == "list":
                position = navigator.position
                lines = source(position.filename)
                if not lines:
                    print("Source unavailable")
                for number in range(
                    max(1, position.line_number - 3),
                    min(len(lines), position.line_number + 3) + 1,
                ):
                    pointer = ">" if number == position.line_number else " "
                    print(f"{pointer} {number:4}  {lines[number - 1]}")
            elif command == "where":
                where()
            elif command == "help":
                print(_HELP)
            else:
                print(f"Unknown command {command!r}. Type help for commands.")
        except (sqlite3.Error, *EXPRESSION_ERRORS) as error:
            print(f"Error: {error}")
        for error_message in navigator.take_errors():
            print(error_message)
