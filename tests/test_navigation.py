import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from random import Random

import pytest

from rewind.cli import _record_script
from rewind.navigation import Navigator
from rewind.storage import state_at
from rewind.storage.reader import Step, TraceReader
from rewind.storage.state import open_trace
from rewind.storage.trace import TraceWriter

_SCRIPT = """\
class Box:
    pass

def recurse(depth, box):
    if depth:
        recurse(depth - 1, box)
    return depth

def outer(box):
    recurse(2, box)
    return box.data['items'][0]

box = Box()
box.data = {'items': [0]}
outer(box)
for index in range(48):
    box.data['items'][0] = index
    marker = index
result = marker
"""
_LOOP_LINE = 18
_REWIND = Path(sys.executable).with_name("rewind.exe" if os.name == "nt" else "rewind")


@pytest.fixture
def recorded(
    tmp_path: Path,
) -> Iterator[tuple[Navigator, sqlite3.Connection, Path, Path]]:
    script = (tmp_path / "target with spaces.py").resolve()
    script.write_text(_SCRIPT, encoding="utf-8")
    database = tmp_path / "trace.db"
    _record_script(
        script, [str(script)], TraceWriter(database, script, checkpoint_interval=7)
    )
    with closing(open_trace(database)) as connection:
        yield Navigator(TraceReader(connection)), connection, script, database


def _line_steps(connection: sqlite3.Connection, line: int) -> list[int]:
    return [
        step
        for (step,) in connection.execute(
            "SELECT step FROM steps WHERE event_type = 'LINE' AND line_number = ? ORDER BY step",
            (line,),
        )
    ]


def test_step_goto_and_trace_boundaries(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    navigation, _, _, _ = recorded
    first, last = navigation.first_step, navigation.last_step

    assert navigation.position.step == first
    assert navigation.step_back().step == first
    assert navigation.prev().step == first
    assert navigation.reverse_continue().step == first
    assert navigation.step().step == first + 1
    assert navigation.step_back().step == first
    assert navigation.goto(last - 1).step == last - 1
    assert navigation.step().step == last
    assert navigation.step().step == last
    assert navigation.next().step == last
    assert navigation.continue_().step == last
    with pytest.raises(ValueError, match="No recorded step"):
        navigation.goto(last + 1)
    assert navigation.position.step == last
    assert navigation.reverse_continue().step == first
    assert navigation.continue_().step == last


def test_next_and_prev_skip_nested_and_recursive_calls(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    navigation, connection, _, _ = recorded
    pairs = [
        (_line_steps(connection, 15)[0], _line_steps(connection, 16)[0]),
        (_line_steps(connection, 10)[0], _line_steps(connection, 11)[0]),
        *connection.execute(
            """
            SELECT MIN(CASE WHEN line_number = 6 THEN step END),
                MIN(CASE WHEN line_number = 7 THEN step END)
            FROM steps WHERE function_name = 'recurse' AND event_type = 'LINE'
            GROUP BY frame_id HAVING SUM(line_number = 6) > 0
            """
        ),
    ]
    assert len(pairs) == 4
    for call, after in pairs:
        navigation.goto(call)
        assert after > call + 1
        assert navigation.next().step == after
        assert navigation.prev().step == call


def test_finish_and_reverse_finish_use_invocation_ids(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    navigation, connection, _, _ = recorded
    boundaries = list(
        connection.execute(
            """
        SELECT MIN(CASE WHEN event_type = 'PY_START' THEN step END),
            MAX(CASE WHEN event_type = 'PY_RETURN' THEN step END), frame_id
        FROM steps WHERE function_name = 'recurse' GROUP BY frame_id
        """
        )
    )
    assert len(boundaries) == 3
    for start, end, frame_id in boundaries:
        assert navigation.goto(start + 1).frame_id == frame_id
        assert navigation.finish().step == end
        assert navigation.finish().step == end
        assert navigation.reverse_finish().step == start
        assert navigation.reverse_finish().step == start


def test_line_breakpoints_in_both_directions(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    navigation, connection, script, _ = recorded
    later = navigation.add_breakpoint(script, _LOOP_LINE)
    earlier = navigation.add_breakpoint(script, 7)
    hits = _line_steps(connection, 7) + _line_steps(connection, _LOOP_LINE)
    assert navigation.breakpoints == (later, earlier)

    for hit in hits:
        assert navigation.continue_().step == hit
    assert navigation.continue_().step == navigation.last_step
    for hit in reversed(hits):
        assert navigation.reverse_continue().step == hit
    assert navigation.reverse_continue().step == navigation.first_step
    navigation.delete_breakpoint(earlier.id)
    assert [breakpoint.id for breakpoint in navigation.breakpoints] == [later.id]
    assert navigation.continue_().step == _line_steps(connection, _LOOP_LINE)[0]


def test_conditional_breakpoints_and_errors_in_both_directions(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    navigation, connection, script, _ = recorded
    hits = _line_steps(connection, _LOOP_LINE)
    invalid = navigation.add_breakpoint(
        script, _LOOP_LINE, "False and box.data.clear()"
    )
    assert navigation.take_errors() == (
        f"Breakpoint {invalid.id}: Unsupported expression: Call",
    )
    failing = navigation.add_breakpoint(script, _LOOP_LINE, "index == 0 and 1 / index")
    navigation.add_breakpoint(
        script,
        _LOOP_LINE,
        "box is box and index in (1, 4) and box.data['items'][-1] == index",
    )

    assert navigation.continue_().step == hits[1]
    assert navigation.take_errors() == (f"Breakpoint {failing.id}: division by zero",)
    assert navigation.continue_().step == hits[4]
    assert navigation.inspect("box.data['items'][0]") == "4"
    with pytest.raises(ValueError, match="Unsupported expression: Call"):
        navigation.inspect("box.data.clear()")
    with pytest.raises(ValueError, match="Unsupported expression: BinOp"):
        navigation.inspect("index + 2")
    assert navigation.continue_().step == navigation.last_step
    assert navigation.reverse_continue().step == hits[4]
    assert navigation.reverse_continue().step == hits[1]
    assert navigation.reverse_continue().step == navigation.first_step
    assert navigation.take_errors() == ()


def test_navigation_state_matches_reconstruction_across_checkpoints(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    navigation, connection, script, _ = recorded
    navigation.add_breakpoint(script, _LOOP_LINE, "index % 5 == 3")
    for position in range(navigation.first_step, navigation.last_step + 1):
        assert navigation.position.step == position
        assert navigation.state == state_at(connection, position)
        navigation.step()
    for position in range(navigation.last_step, navigation.first_step - 1, -1):
        assert navigation.position.step == position
        assert navigation.state == state_at(connection, position)
        navigation.step_back()

    rng = Random(42)
    operations: list[Callable[[], Step]] = [
        navigation.step,
        navigation.step_back,
        navigation.next,
        navigation.prev,
        navigation.finish,
        navigation.reverse_finish,
        navigation.continue_,
        navigation.reverse_continue,
        lambda: navigation.goto(
            rng.randint(navigation.first_step, navigation.last_step)
        ),
    ]
    for _ in range(150):
        target = rng.choice(operations)()
        assert navigation.state == state_at(connection, target.step)


def test_forward_replays_deltas_and_backward_reuses_cached_state(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    navigation, connection, _, _ = recorded
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        navigation.step()
        assert any("LEFT JOIN checkpoints" in sql for sql in statements)
        assert not any("FROM checkpoints WHERE" in sql for sql in statements)

        (checkpoint,) = connection.execute(
            "SELECT MAX(step) FROM checkpoints WHERE step <= ?",
            (navigation.last_step - 3,),
        ).fetchone()
        navigation.goto(checkpoint + 3)
        statements.clear()
        navigation.step_back()
        assert any("FROM checkpoints WHERE" in sql for sql in statements)
        statements.clear()
        navigation.step_back()
        assert not any("checkpoints" in sql for sql in statements)
        navigation.state["stack"][-1]["locals"].clear()
        assert navigation.state == state_at(connection, navigation.position.step)
    finally:
        connection.set_trace_callback(None)


def test_replay_prompt_with_scripted_input(
    recorded: tuple[Navigator, sqlite3.Connection, Path, Path],
) -> None:
    _, connection, script, database = recorded
    hit = _line_steps(connection, _LOOP_LINE)[2]
    commands = (
        f"b {script}:{_LOOP_LINE} if index == 2\nbl\nc\n"
        "print box.data['items'][0]\nstack\nlist\nsb\ngoto 1\nbd 1\nq\n"
    )
    result = subprocess.run(
        [_REWIND, "replay", database],
        input=commands,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Breakpoint 1 at" in result.stdout
    assert "if index == 2" in result.stdout
    assert f"Step {hit} LINE" in result.stdout
    assert "rewind> 2\n" in result.stdout
    assert "marker = index" in result.stdout
    assert f"Step {hit - 1} LINE" in result.stdout
    assert result.stdout.count("Step 1 PY_START") == 2
