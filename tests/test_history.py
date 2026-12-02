import ast
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from textwrap import dedent
from typing import cast

import pytest

from rewind.cli import _record_script
from rewind.navigation.expressions import (
    EXPRESSION_ERRORS,
    matches,
    matches_locals,
    parse_condition,
)
from rewind.query import RecordedValue, TraceQueries
from rewind.query import history as history_module
from rewind.storage import state_at
from rewind.storage.history import children, object_ids
from rewind.storage.state import Locals, ObjectState, ReprValue, Value, open_trace
from rewind.storage.trace import TraceWriter

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
_REWIND = Path(sys.executable).with_name("rewind.exe" if os.name == "nt" else "rewind")


@contextmanager
def _record(
    folder: Path, source: str | Path
) -> Iterator[tuple[TraceQueries, sqlite3.Connection, Path]]:
    if isinstance(source, str):
        script = (folder / "target.py").resolve()
        script.write_text(dedent(source).lstrip("\n"), encoding="utf-8")
    else:
        script = source.resolve()
    database = folder / "trace.db"
    _record_script(
        script, [str(script)], TraceWriter(database, script, checkpoint_interval=5)
    )
    with closing(open_trace(database)) as connection:
        yield TraceQueries(connection), connection, database


def _repr(value: RecordedValue | None) -> str | None:
    return None if value is None else cast("ReprValue", value.value)["repr"]


def test_history_and_writer_for_rebinding_and_alias_mutation(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        values = [1]
        alias = values
        alias.append(2)
        values = [9]
        alias[0] = 3
        """,
    ) as (queries, _, _):
        bound, mutated, rebound = queries.history("values")
        assert [event.kind for event in (bound, mutated, rebound)] == [
            "bound",
            "mutated",
            "rebound",
        ]
        assert bound.old is None
        assert mutated.old == bound.new
        assert rebound.old == mutated.new
        assert mutated.new is not None
        (original_id,) = mutated.new.objects
        assert mutated.new.objects[original_id]["items"] == [
            {"type": "int", "repr": "1"},
            {"type": "int", "repr": "2"},
        ]
        assert [
            change.writer.line_number for change in queries.object_history(original_id)
        ] == [1, 3, 5]

        last_writer = queries.writer("values", mutated.step)
        assert last_writer is not None and last_writer.line_number == 3
        index_writer = queries.writer("values[0]", mutated.step)
        assert index_writer is not None and index_writer.line_number == 1
        rebind_writer = queries.writer("values", rebound.step)
        assert rebind_writer is not None and rebind_writer.line_number == 4
        assert queries.writer("missing", rebound.step) is None

        path = queries.object_history("values[0]")
        assert [(_repr(change.old), _repr(change.new)) for change in path] == [
            (None, "1"),
            ("1", "9"),
            ("1", "3"),
        ]


def test_attribute_paths_follow_objects_across_frames(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        class Account:
            pass

        def deposit(other):
            other.balance += 5
            other.items[0] = "paid"

        user = Account()
        user.balance = 10
        user.items = ["due"]
        account = user
        del user
        deposit(account)
        """,
    ) as (queries, _, _):
        balance = queries.history("user.balance")
        assert [(_repr(change.old), _repr(change.new)) for change in balance] == [
            (None, "10"),
            ("10", "15"),
        ]
        assert balance[-1].writer.function_name == "deposit"
        assert balance[-1].writer.line_number == 5
        items = queries.history("user.items[0]")
        assert [_repr(change.new) for change in items] == ["'due'", "'paid'"]
        assert queries.history("user.balance", function="deposit") == []
        found = queries.first("other.balance == 15", function="deposit")
        assert found is not None
        writer = queries.writer("other.balance", found.step)
        assert writer is not None and writer.line_number == 5


def test_calls_distinguish_recursive_frames_returns_and_escaping_exceptions(
    tmp_path: Path,
) -> None:
    with _record(
        tmp_path,
        """
        def recur(depth, /, *samples, bias=1, **options):
            value = depth + bias
            if depth:
                return recur(depth - 1, *samples, bias=bias, **options)
            if options.get("fail"):
                raise ValueError("bad value")
            return value

        recur(2, "sample", bias=3)
        try:
            recur(1, fail=True)
        except ValueError:
            pass
        """,
    ) as (queries, connection, _):
        calls = queries.calls("recur")
        assert len({call.frame_id for call in calls}) == 5
        assert [
            cast("ReprValue", call.arguments["depth"])["repr"] for call in calls
        ] == ["2", "1", "0", "1", "0"]
        assert all(
            set(call.arguments) == {"depth", "samples", "bias", "options"}
            for call in calls
        )
        assert [call.return_value for call in calls[:3]] == [
            {"type": "int", "repr": "3"}
        ] * 3
        assert all(call.exception is None for call in calls[:3])
        for call in calls[3:]:
            assert call.return_value is None
            assert call.exception == {
                "type": "ValueError",
                "repr": "ValueError('bad value')",
            }
        for call in calls:
            assert call.exit_step is not None and call.entry_step < call.exit_step
            assert (
                state_at(connection, call.exit_step)["stack"][-1]["frame_id"]
                == call.frame_id
            )
        assert queries.calls("recur", where="depth == 1 and bias == 3") == [calls[1]]
        assert queries.calls("recur", where="options['fail'] is True") == calls[3:]
        assert queries.calls("recur", where="value > 0") == []
        history = queries.history("value", function="recur")
        assert [change.frame_id for change in history] == [
            call.frame_id for call in calls
        ]
        assert all(change.kind == "bound" and change.old is None for change in history)


def test_first_last_handle_resumed_frames_and_unchanged_intervals(
    tmp_path: Path,
) -> None:
    with _record(
        tmp_path,
        """
        def work():
            total = 2
            def bump():
                nonlocal total
                total = 5
            bump()
            marker = 1
            marker = 2
            return total
        work()
        """,
    ) as (queries, connection, _):
        first = queries.first("total == 5", function="work")
        last = queries.last("total == 5", function="work")
        assert first is not None and first.line_number == 7
        assert last is not None and last.event_type == "PY_RETURN"
        assert queries.first("total == 5", function="missing") is None
        assert queries.last("total == 500", function="work") is None
        assert queries.first("total / 0") is None
        assert queries.first("True") is not None
        assert queries.last("True") is not None
        with pytest.raises(ValueError, match="Unsupported expression: Call"):
            queries.first("open('target.py')")
        writer = queries.writer("total", last.step)
        assert (
            writer is not None
            and writer.function_name == "bump"
            and writer.line_number == 5
        )
        assert first.step < last.step
        assert state_at(connection, last.step)["stack"][-1]["function_name"] == "work"


def test_conditions_evaluate_only_changed_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Value | None] = []

    def evaluate(
        condition: ast.expr, locals_: Locals, objects: dict[int, ObjectState]
    ) -> bool:
        attempts.append(locals_.get("signal"))
        return matches_locals(condition, locals_, objects)

    monkeypatch.setattr(history_module, "matches_locals", evaluate)
    source = """
        signal = 1
        for other in range(70):
            unrelated = other * 2
        signal = 2
        marker = True
    """
    with _record(tmp_path, source) as (queries, _, _):
        expected = [None, {"type": "int", "repr": "1"}, {"type": "int", "repr": "2"}]
        assert queries.first("signal > 2") is None
        assert attempts == expected
        attempts.clear()
        assert queries.last("signal > 2") is None
        assert attempts == list(reversed(expected))


@pytest.mark.parametrize(
    ("source", "name", "condition", "function"),
    [
        (_EXAMPLES / "hello.py", "missing", "True", None),
        (
            _EXAMPLES / "buggy_sum.py",
            "total",
            "total >= 3 and number < 4",
            "sum_through",
        ),
        (
            """
            def add(other):
                other.append(4)
            values = [1]
            add(values)
            values.append(9)
            marker = True
            """,
            "values",
            "values[-1] >= 4",
            None,
        ),
    ],
)
def test_indexed_results_match_state_at(
    tmp_path: Path, source: str | Path, name: str, condition: str, function: str | None
) -> None:
    with _record(tmp_path, source) as (queries, connection, _):
        expected: list[tuple[int, int, RecordedValue | None, RecordedValue]] = []
        previous: dict[int, RecordedValue | None] = {}
        hits: list[int] = []
        expression = parse_condition(condition)
        for (step,) in connection.execute("SELECT step FROM steps ORDER BY step"):
            state = state_at(connection, step)
            top = state["stack"][-1]
            if function is None or top["function_name"] == function:
                try:
                    if matches(expression, state):
                        hits.append(step)
                except EXPRESSION_ERRORS:
                    pass
            for frame in state["stack"]:
                if function is not None and frame["function_name"] != function:
                    continue
                frame_id = frame["frame_id"]
                value = frame["locals"].get(name)
                snapshot = _visible_value(value, state["objects"])
                if snapshot is not None and snapshot != previous.get(frame_id):
                    expected.append((step, frame_id, previous.get(frame_id), snapshot))
                previous[frame_id] = snapshot

        changes = queries.history(name, function=function)
        assert [
            (item.step, item.frame_id, item.old, item.new) for item in changes
        ] == expected
        first = queries.first(condition, function=function)
        last = queries.last(condition, function=function)
        assert (first.step if first else None) == (hits[0] if hits else None)
        assert (last.step if last else None) == (hits[-1] if hits else None)


def _visible_value(
    value: Value | None, objects: dict[int, ObjectState]
) -> RecordedValue | None:
    if value is None:
        return None
    pending = object_ids([value])
    visible: dict[int, ObjectState] = {}
    while pending:
        object_id = pending.pop()
        visible[object_id] = objects[object_id]
        pending.update(children(objects[object_id]) - visible.keys())
    return RecordedValue(value, visible)


def test_cli_and_replay_query_commands(tmp_path: Path) -> None:
    with _record(
        tmp_path, "def work(value):\n    x = value + 1\n    return x\nwork(2)\n"
    ) as (queries, _, database):
        expected = queries.first("x == 3", function="work")
        assert expected is not None
        result = subprocess.run(
            [_REWIND, "query", database, "calls", "work", "--where", "value == 2"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "value=2 | return 3" in result.stdout
        result = subprocess.run(
            [_REWIND, "replay", database],
            input="first x == 3 --jump\nwhen x\nwriter x --jump\nlast x > 99\nq\n",
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"Step {expected.step} " in result.stdout
        assert "bound" in result.stdout and "No matches" in result.stdout
        writer = queries.writer("x", expected.step)
        assert writer is not None
        assert f"Step {writer.step} " in result.stdout
