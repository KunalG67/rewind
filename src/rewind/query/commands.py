from argparse import ArgumentParser, Namespace
from contextlib import closing
from pathlib import Path
from typing import cast

from rewind.query.history import RecordedValue, TraceQueries
from rewind.storage.state import ObjectState, ReprValue, Value, open_trace
from rewind.storage.values import encode


def configure_query(parser: ArgumentParser) -> None:
    """Register command-line history queries."""
    parser.add_argument("database", type=Path, metavar="trace.db")
    commands = parser.add_subparsers(dest="query_command", required=True)
    for command in ("history", "first", "last"):
        query = commands.add_parser(command)
        query.add_argument("expression")
        query.add_argument("--function")
    objects = commands.add_parser("object-history", aliases=["object_history"])
    objects.add_argument("expression", metavar="OBJECT_ID_OR_PATH")
    calls = commands.add_parser("calls")
    calls.add_argument("expression", metavar="FUNCTION")
    calls.add_argument("--where")
    writer = commands.add_parser("writer")
    writer.add_argument("expression")
    writer.add_argument("--step", type=int, required=True)


def query_trace(args: Namespace) -> None:
    """Print one command-line query against a recorded trace."""
    with closing(open_trace(args.database)) as connection:
        show_query(
            TraceQueries(connection),
            args.query_command,
            args.expression,
            function=getattr(args, "function", None),
            condition=getattr(args, "where", None),
            step=getattr(args, "step", None),
        )


def show_query(
    queries: TraceQueries,
    command: str,
    expression: str,
    *,
    function: str | None = None,
    condition: str | None = None,
    step: int | None = None,
) -> int | None:
    """Print query results and return the default jump destination."""
    if command in {"history", "when", "object-history", "object_history"}:
        if command in {"object-history", "object_history"} or (
            command == "when" and expression.isdecimal()
        ):
            changes = queries.object_history(
                int(expression) if expression.isdecimal() else expression
            )
        else:
            changes = queries.history(expression, function=function)
        if changes:
            print("  STEP  FRAME  CHANGE   OLD -> NEW | WRITER")
            for change in changes:
                frame = "-" if change.frame_id is None else str(change.frame_id)
                print(
                    f"{change.step:6}  {frame:>5}  {change.kind:7}  "
                    f"{_snapshot(change.old)} -> {_snapshot(change.new)} | "
                    f"{change.writer.filename}:{change.writer.line_number}"
                )
            return changes[-1].step
    elif command == "calls":
        calls = queries.calls(expression, where=condition)
        if calls:
            print(" ENTRY   EXIT  FRAME  ARGUMENTS | OUTCOME")
            for call in calls:
                exit_ = "-" if call.exit_step is None else str(call.exit_step)
                arguments = ", ".join(
                    f"{name}={_value(value, call.objects)}"
                    for name, value in call.arguments.items()
                )
                if call.exception is not None:
                    outcome = f"raise {call.exception['repr']}"
                elif call.return_value is not None:
                    outcome = f"return {call.return_value['repr']}"
                else:
                    outcome = "-"
                print(
                    f"{call.entry_step:6} {exit_:>6}  {call.frame_id:5}  {arguments} | {outcome}"
                )
            return calls[0].entry_step
    else:
        if command == "first":
            position = queries.first(expression, function=function)
        elif command == "last":
            position = queries.last(expression, function=function)
        else:
            assert command == "writer" and step is not None
            position = queries.writer(expression, step)
        if position is not None:
            print("  STEP  FUNCTION | SOURCE")
            print(
                f"{position.step:6}  {position.function_name} | {position.filename}:{position.line_number}"
            )
            return position.step
    print("No matches")
    return None


def _snapshot(value: RecordedValue | None) -> str:
    return "-" if value is None else _value(value.value, value.objects)


def _value(value: Value, objects: dict[int, ObjectState]) -> str:
    if "repr" in value:
        text = cast("ReprValue", value)["repr"]
    else:
        object_id = value["object_id"]
        text = f"#{object_id} {encode(objects[object_id])}"
    return text if len(text) <= 100 else text[:97] + "..."
