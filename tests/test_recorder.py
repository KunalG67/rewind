import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from textwrap import dedent
from typing import cast
from weakref import ref

import pytest

from rewind.cli import _record_script
from rewind.recorder import objects as object_tracking
from rewind.storage import state_at
from rewind.storage.state import FrameState, ObjectRef, ObjectState, Value
from rewind.storage.trace import TraceWriter
from rewind.storage.values import ValueReader

REWIND = Path(sys.executable).with_name("rewind.exe" if os.name == "nt" else "rewind")
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _record(
    tmp_path: Path, source: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    script = tmp_path / "target.py"
    script.write_text(dedent(source).lstrip("\n"), encoding="utf-8")
    database = tmp_path / "trace.db"
    result = subprocess.run(
        [REWIND, "record", script, "-o", database],
        capture_output=True,
        text=True,
        check=False,
    )
    return result, database


def _read(database: Path, sql: str) -> list[sqlite3.Row]:
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        return list(connection.execute(sql))


def test_record_line_events_and_metadata(tmp_path: Path) -> None:
    result, database = _record(tmp_path, "value = 4\nvalue += 2\nprint(value)\n")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "6\n"
    steps = _read(database, "SELECT * FROM steps ORDER BY step")
    assert [row["step"] for row in steps] == [1, 2, 3, 4, 5]
    assert [row["event_type"] for row in steps] == [
        "PY_START",
        "LINE",
        "LINE",
        "LINE",
        "PY_RETURN",
    ]
    lines = [row for row in steps if row["event_type"] == "LINE"]
    assert [row["line_number"] for row in lines] == [1, 2, 3]
    assert state_at(database, lines[-1]["step"])["stack"][-1]["locals"]["value"] == {
        "type": "int",
        "repr": "6",
    }
    assert {row["call_depth"] for row in steps} == {0}
    assert {row["function_name"] for row in steps} == {"<module>"}

    (metadata,) = _read(database, "SELECT * FROM run_metadata")
    assert metadata["script_path"] == str(tmp_path.resolve() / "target.py")
    assert metadata["python_version"] == sys.version.split()[0]
    assert datetime.fromisoformat(metadata["start_time"]).utcoffset() is not None
    assert metadata["exit_code"] == 0


def test_record_call_depth_with_recursion_and_unwind(tmp_path: Path) -> None:
    result, database = _record(
        tmp_path,
        """
        def outer():
            def recurse(count):
                if count:
                    return recurse(count - 1)
                raise ValueError("stop")

            try:
                recurse(2)
            except ValueError:
                pass
            return 42

        outer()
        """,
    )

    assert result.returncode == 0, result.stderr
    starts = _read(
        database, "SELECT * FROM steps WHERE event_type = 'PY_START' ORDER BY step"
    )
    assert [(row["function_name"], row["call_depth"]) for row in starts] == [
        ("<module>", 0),
        ("outer", 1),
        ("recurse", 2),
        ("recurse", 3),
        ("recurse", 4),
    ]
    returns = _read(
        database, "SELECT * FROM steps WHERE event_type = 'PY_RETURN' ORDER BY step"
    )
    assert [(row["function_name"], row["call_depth"]) for row in returns] == [
        ("outer", 1),
        ("<module>", 0),
    ]


def test_record_unhandled_exception_flushes_all_steps(tmp_path: Path) -> None:
    result, database = _record(
        tmp_path,
        "for index in range(300):\n    value = index\nraise ValueError('target failed')\n",
    )

    assert result.returncode == 1
    assert "ValueError: target failed" in result.stderr
    steps = _read(database, "SELECT * FROM steps ORDER BY step")
    assert [row["step"] for row in steps] == list(range(1, 605))
    assert steps[-1]["event_type"] == "RAISE"
    assert steps[-1]["line_number"] == 3
    (metadata,) = _read(database, "SELECT exit_code FROM run_metadata")
    assert metadata["exit_code"] == 1


@pytest.mark.parametrize("output_first", [False, True])
def test_record_passes_script_arguments_and_exit_code(
    tmp_path: Path, output_first: bool
) -> None:
    script = tmp_path / "exit with args.py"
    script.write_text(
        "import json\nimport sys\nprint(json.dumps(sys.argv))\nsys.exit(7)\n",
        encoding="utf-8",
    )
    database = tmp_path / "trace.db"
    script_args = [script.name, "--", "value with spaces", "-o", "script-option"]
    output_args = ["-o", str(database)]
    arguments = output_args + script_args if output_first else script_args + output_args

    result = subprocess.run(
        [REWIND, "record", *arguments],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 7, result.stderr
    assert json.loads(result.stdout) == script_args
    (metadata,) = _read(database, "SELECT exit_code FROM run_metadata")
    assert metadata["exit_code"] == 7
    assert _read(database, "SELECT step FROM steps WHERE event_type = 'RAISE'")


def test_record_handles_failing_and_large_reprs(tmp_path: Path) -> None:
    result, database = _record(
        tmp_path,
        """
        class Broken:
            __slots__ = ()

            def __repr__(self):
                raise RuntimeError("cannot represent")

        broken = Broken()
        large = "x" * 1000
        """,
    )

    assert result.returncode == 0, result.stderr
    (step,) = _read(
        database,
        "SELECT step FROM steps WHERE function_name = '<module>' AND event_type = 'PY_RETURN'",
    )
    snapshot = state_at(database, step["step"])["stack"][-1]["locals"]
    assert snapshot["broken"] == {"type": "Broken", "repr": "<repr failed>"}
    assert snapshot["large"] == {"type": "str", "repr": "'" + "x" * 196 + "..."}


def test_record_includes_sibling_module_and_excludes_stdlib(tmp_path: Path) -> None:
    helper = tmp_path / "helper.py"
    helper.write_text("def convert():\n    return 42\n", encoding="utf-8")
    result, database = _record(
        tmp_path,
        """
        import json
        from helper import convert

        try:
            json.loads("invalid json")
        except json.JSONDecodeError:
            print(convert())
        """,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "42\n"
    steps = _read(database, "SELECT * FROM steps")
    assert {row["filename"] for row in steps} == {
        str(tmp_path.resolve() / "target.py"),
        str(helper.resolve()),
    }
    assert any(row["function_name"] == "convert" for row in steps)
    assert any(row["event_type"] == "RAISE" for row in steps)


def test_record_buggy_sum_and_dump_filtered_steps(tmp_path: Path) -> None:
    database = tmp_path / "trace.db"
    result = subprocess.run(
        [REWIND, "record", PROJECT_ROOT / "examples" / "buggy_sum.py", "-o", database],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout == "10\n"
    (final_step,) = _read(
        database,
        "SELECT * FROM steps WHERE function_name = 'sum_through' AND event_type = 'PY_RETURN'",
    )
    assert state_at(database, final_step["step"])["stack"][-1]["locals"]["number"] == {
        "type": "int",
        "repr": "4",
    }

    dump = subprocess.run(
        [REWIND, "dump", database, "--function", "sum_through", "--limit", "2"],
        capture_output=True,
        text=True,
        check=True,
    )
    header, start, line = dump.stdout.splitlines()
    assert "FUNCTION | SOURCE | LOCAL CHANGES | OBJECT CHANGES" in header
    assert "PY_START" in start and "sum_through |" in start
    assert "LINE" in line and "sum_through |" in line


@pytest.mark.parametrize("example", ["hello.py", "buggy_sum.py", "nested.py"])
def test_deltas_match_full_snapshots_at_every_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, example: str
) -> None:
    script = PROJECT_ROOT / "examples" / example
    if example == "nested.py":
        script = tmp_path / example
        script.write_text(
            dedent(
                """\
                def outer():
                    value = 0
                    shared = []

                    def inner(count):
                        nonlocal value
                        value += 1
                        if count:
                            return inner(count - 1)
                        shared.append({"nested": {1, 2}})
                        shared.append(shared)

                    inner(2)
                    del shared

                outer()
                """
            ),
            encoding="utf-8",
        )
    database = tmp_path / "delta.db"
    reference = tmp_path / "full.db"
    delta = TraceWriter(database, script, checkpoint_interval=3)
    full = TraceWriter(reference, script, _full_snapshots=True)
    write_delta = delta.write_step
    discard_delta = delta.discard_frame

    def write_both(
        event_type: str, frames: list[FrameState], objects: dict[int, ObjectState]
    ) -> None:
        write_delta(event_type, frames, objects)
        full.write_step(event_type, frames, objects)

    def discard_both(frame_id: int) -> None:
        discard_delta(frame_id)
        full.discard_frame(frame_id)

    monkeypatch.setattr(delta, "write_step", write_both)
    monkeypatch.setattr(delta, "discard_frame", discard_both)
    try:
        _record_script(script, [str(script)], delta)
    finally:
        full.close(0)

    steps = [
        row["step"] for row in _read(database, "SELECT step FROM steps ORDER BY step")
    ]
    assert len(steps) > 3
    checkpoints = _read(database, "SELECT step FROM checkpoints ORDER BY step")
    assert [row["step"] for row in checkpoints] == list(range(3, len(steps) + 1, 3))
    for step in steps:
        assert state_at(database, step) == state_at(reference, step), f"step {step}"


def test_rebinding_mutation_and_aliasing(tmp_path: Path) -> None:
    result, database = _record(
        tmp_path,
        "value = [1]\nalias = value\nalias.append(2)\nvalue = [1, 2]\ndel alias\npass\n",
    )
    assert result.returncode == 0, result.stderr
    mutation, rebinding, removal = _read(
        database,
        """
        SELECT * FROM steps WHERE event_type = 'LINE' AND line_number >= 4 ORDER BY step
        """,
    )
    shared = state_at(database, mutation["step"])
    locals_ = shared["stack"][-1]["locals"]
    assert locals_["value"] == locals_["alias"]
    first_id = cast("ObjectRef", locals_["value"])["object_id"]
    with closing(sqlite3.connect(database)) as connection:
        assert ValueReader(connection).load(mutation["object_delta_json"]) == {
            "mutated": {str(first_id): shared["objects"][first_id]}
        }
    assert (
        "rebound"
        not in json.loads(mutation["locals_delta_json"])[str(mutation["frame_id"])]
    )

    split = state_at(database, rebinding["step"])
    split_locals = split["stack"][-1]["locals"]
    assert split_locals["value"] != split_locals["alias"]
    second_id = cast("ObjectRef", split_locals["value"])["object_id"]
    assert json.loads(rebinding["locals_delta_json"])[str(rebinding["frame_id"])][
        "rebound"
    ] == {"value": {"object_id": second_id}}
    with closing(sqlite3.connect(database)) as connection:
        assert ValueReader(connection).load(rebinding["object_delta_json"]) == {
            "added": {str(second_id): split["objects"][second_id]}
        }
    assert json.loads(removal["locals_delta_json"])[str(removal["frame_id"])][
        "removed"
    ] == ["alias"]
    assert state_at(database, removal["step"])["objects"].keys() == {second_id}


def test_nested_objects_and_aliases_across_frames(tmp_path: Path) -> None:
    result, database = _record(
        tmp_path,
        """
        from types import SimpleNamespace

        def change(other):
            other[0].items["numbers"].add(2)
            return other

        box = SimpleNamespace()
        box.items = {"numbers": {1}}
        links = [box]
        change(links)
        """,
    )
    assert result.returncode == 0, result.stderr
    (row,) = _read(
        database,
        "SELECT * FROM steps WHERE function_name = 'change' AND line_number = 5"
        " AND event_type = 'LINE'",
    )
    state = state_at(database, row["step"])
    outer, inner = state["stack"]
    assert outer["locals"]["links"] == inner["locals"]["other"]
    assert len(state["objects"]) == 4
    ((set_id, numbers),) = [
        (key, value)
        for key, value in state["objects"].items()
        if value["kind"] == "set"
    ]
    assert numbers["items"] == [
        {"type": "int", "repr": "1"},
        {"type": "int", "repr": "2"},
    ]
    with closing(sqlite3.connect(database)) as connection:
        assert ValueReader(connection).load(row["object_delta_json"]) == {
            "mutated": {str(set_id): numbers}
        }
    box_id = next(
        key for key, value in state["objects"].items() if value["kind"] == "instance"
    )
    links = next(
        value for value in state["objects"].values() if value["kind"] == "list"
    )
    assert links["items"] == [{"object_id": box_id}]


def test_recursive_frame_ids_and_state_command(tmp_path: Path) -> None:
    script = tmp_path / "recursive.py"
    script.write_text(
        "def descend(value):\n    if value:\n        descend(value - 1)\n\ndescend(3)\n",
        encoding="utf-8",
    )
    database = tmp_path / "trace.db"
    subprocess.run(
        [REWIND, "record", "--checkpoint-interval", "2", script, "-o", database],
        check=True,
    )
    (last_call,) = _read(
        database,
        "SELECT step FROM steps WHERE event_type = 'PY_START' AND call_depth = 4",
    )
    state = state_at(database, last_call["step"])
    recursive = state["stack"][1:]
    assert len({frame["frame_id"] for frame in recursive}) == 4
    assert [frame["locals"]["value"] for frame in recursive] == [
        {"type": "int", "repr": str(value)} for value in (3, 2, 1, 0)
    ]
    result = subprocess.run(
        [REWIND, "state", database, "--step", str(last_call["step"])],
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout) == json.loads(json.dumps(state))
    with pytest.raises(ValueError, match="No recorded step 1000"):
        state_at(database, 1000)


def test_object_identity_survives_address_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Tracked:
        pass

    tracker = object_tracking.ObjectTracker()
    original = Tracked()
    address = id(original)
    # Force address reuse so the test does not depend on the allocator's state.
    monkeypatch.setattr(object_tracking, "id", lambda _: address, raising=False)
    original_id = tracker.object_id(original)
    weak = ref(original)
    del original
    assert weak() is None

    replacement = Tracked()
    replacement_id = tracker.object_id(replacement)
    assert replacement_id != original_id
    assert tracker.object_id(replacement) == replacement_id


def test_unchanged_bindings_reuse_their_representation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (tmp_path / "reuse.py").resolve()
    script.write_text(
        "stable = 'recorded once'\nalias = stable\nfor index in range(8):\n    current = index\n",
        encoding="utf-8",
    )
    database = tmp_path / "trace.db"
    observed: list[str] = []
    binding = object_tracking.ObjectTracker.binding

    def capture(
        tracker: object_tracking.ObjectTracker, name: str, value: object
    ) -> Value:
        if name in {"stable", "alias"}:
            observed.append(name)
        return binding(tracker, name, value)

    monkeypatch.setattr(object_tracking.ObjectTracker, "binding", capture)
    _record_script(script, [str(script)], TraceWriter(database, script))

    assert observed == ["stable", "alias"]
    (stored,) = _read(
        database,
        """SELECT count(*) AS copies FROM trace_values WHERE representation = "'recorded once'" """,
    )
    assert stored["copies"] == 1


@pytest.mark.parametrize(
    ("filters", "files"),
    [
        (["--include", "pkg/leaf.py"], {"leaf.py"}),
        (["--include", "pkg"], {"bridge.py", "leaf.py"}),
        (["--include", "pkg", "--exclude", "pkg/bridge.py"], {"leaf.py"}),
        (
            [
                "--include",
                "driver.py",
                "--include",
                "pkg/**/*.py",
                "--exclude",
                "**/bridge.py",
            ],
            {"driver.py", "leaf.py"},
        ),
        (["--exclude", "pkg"], {"driver.py"}),
    ],
)
def test_record_path_filters(
    tmp_path: Path, filters: list[str], files: set[str]
) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "leaf.py").write_text("def leaf():\n    return 42\n", encoding="utf-8")
    (package / "bridge.py").write_text(
        "from .leaf import leaf\n\ndef bridge():\n    return leaf()\n", encoding="utf-8"
    )
    (tmp_path / "driver.py").write_text(
        "from pkg.bridge import bridge\n\ndef outer():\n    value = bridge()\n    return value\n\nprint(outer())\n",
        encoding="utf-8",
    )
    database = tmp_path / "trace.db"
    result = subprocess.run(
        [REWIND, "record", *filters, "driver.py", "-o", database],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == "42\n"
    steps = _read(database, "SELECT * FROM steps ORDER BY step")
    assert {Path(row["filename"]).name for row in steps} == files
    if files == {"driver.py", "leaf.py"}:
        calls = [
            (
                row["event_type"],
                row["function_name"],
                row["call_depth"],
                row["frame_id"],
            )
            for row in steps
            if row["function_name"] in {"outer", "leaf"} and row["event_type"] != "LINE"
        ]
        assert [call[:3] for call in calls] == [
            ("PY_START", "outer", 1),
            ("PY_START", "leaf", 2),
            ("PY_RETURN", "leaf", 2),
            ("PY_RETURN", "outer", 1),
        ]
        assert calls[0][3] == calls[-1][3]
        state = state_at(
            database,
            next(row["step"] for row in steps if row["function_name"] == "leaf"),
        )
        assert [frame["function_name"] for frame in state["stack"]] == [
            "<module>",
            "outer",
            "leaf",
        ]
