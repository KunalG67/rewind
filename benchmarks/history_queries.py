import argparse
import json
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import FrameType

from rewind.cli import _record_script, _run_script
from rewind.query import TraceQueries
from rewind.recorder.monitor import FrameRecorder
from rewind.recorder.objects import describe_value
from rewind.storage.state import open_trace
from rewind.storage.trace import TraceWriter

_LOOP = """\
def adjust(value):
    return value + 1

def loop():
    pulse = 0
    total = 0
    for index in range({iterations:_}):
        total += index
        if index == {signal:_}:
            pulse = adjust(total)
    return total

loop()
"""

type _TraceCallback = Callable[[FrameType, str, object], _TraceCallback | None]


@dataclass(frozen=True)
class Measurement:
    """Hold the workload and recording measurements for one run."""

    plain_seconds: float
    record_seconds: float
    steps: int
    trace_bytes: int


def main() -> None:
    """Measure recording overhead, trace size, and indexed query latency."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument(
        "--before", type=Path, help="Compare with a saved before measurement"
    )
    parser.add_argument(
        "--save", type=Path, help="Save measurements from both workloads"
    )
    parser.add_argument(
        "--csv-only", action="store_true", help="Run only the CSV comparison"
    )
    args = parser.parse_args()
    before = (
        json.loads(args.before.read_text(encoding="utf-8"))
        if args.before is not None
        else {}
    )
    if "plain_seconds" in before:
        before = {"loop": before}
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        if args.csv_only:
            csv = _measure_csv(root, before.get("csv"))
            if args.save is not None:
                args.save.write_text(
                    json.dumps({"csv": asdict(csv)}, indent=2) + "\n", encoding="utf-8"
                )
            return
        script = root / "loop.py"
        database = root / "trace.db"
        script.write_text(
            _LOOP.format(iterations=333_334, signal=320_000), encoding="utf-8"
        )
        measurement = _measure(script, database, _plain_time(script))
        assert measurement.steps >= 1_000_000
        print("Million-step workload", flush=True)
        _report_comparison(measurement, before.get("loop"))
        _report_queries(database)

        csv = _measure_csv(root, before.get("csv"))
        if args.save is not None:
            args.save.write_text(
                json.dumps({"loop": asdict(measurement), "csv": asdict(csv)}, indent=2)
                + "\n",
                encoding="utf-8",
            )

        script.write_text(
            _LOOP.format(iterations=33_334, signal=32_000), encoding="utf-8"
        )
        plain = _plain_time(script)
        monitored = root / "monitoring.db"
        full = root / "full.db"
        traced = root / "settrace.db"
        monitoring = _measure(script, monitored, plain)
        full_monitoring = _measure(script, full, plain, full_snapshots=True)
        settrace = _measure(script, traced, plain, full_snapshots=True, settrace=True)
        _compare_steps(monitored, full)
        _compare_steps(full, traced)
        print("\n100k-step workload", flush=True)
        _report(
            {
                "sys.monitoring deltas": monitoring,
                "sys.monitoring full": full_monitoring,
                "sys.settrace full": settrace,
            }
        )


def _measure_csv(root: Path, before: dict[str, float | int] | None) -> Measurement:
    script = root / "csv_report.py"
    module = root / "csv_input.py"
    for file in (script, module):
        file.write_bytes(Path(__file__).with_name(file.name).read_bytes())
    plain = _plain_time(script)
    full = _measure(script, root / "csv.db", plain)
    print("\nGenerated CSV workload", flush=True)
    if before is not None:
        _report_comparison(full, before)
    else:
        _report({"full": full})
    filtered = _measure(script, root / "csv-filtered.db", plain, include=(str(module),))
    assert 0 < filtered.steps < full.steps
    _report({"csv_input.py only": filtered})
    return full


def _plain_time(script: Path) -> float:
    samples = []
    for _ in range(7):
        started = perf_counter()
        _run_script([str(script)])
        samples.append(perf_counter() - started)
    return median(samples)


def _measure(
    script: Path,
    database: Path,
    plain: float,
    *,
    full_snapshots: bool = False,
    settrace: bool = False,
    include: tuple[str, ...] = (),
) -> Measurement:
    started = perf_counter()
    writer = TraceWriter(database, script, _full_snapshots=full_snapshots)
    if settrace:
        _record_with_settrace(script, writer)
    else:
        _record_script(script, [str(script)], writer, include=include)
    elapsed = perf_counter() - started
    with closing(open_trace(database)) as connection:
        (steps,) = connection.execute("SELECT MAX(step) FROM steps").fetchone()
    return Measurement(plain, elapsed, steps, database.stat().st_size)


def _record_with_settrace(script: Path, writer: TraceWriter) -> None:
    recorder = FrameRecorder(script, writer)
    events = {
        "call": "PY_START",
        "line": "LINE",
        "return": "PY_RETURN",
        "exception": "RAISE",
    }

    def on_event(frame: FrameType, event: str, value: object) -> _TraceCallback | None:
        if (path := recorder.code_path(frame.f_code)) is None:
            return None
        if event in events:
            result = describe_value(value) if event == "return" else None
            recorder.capture(events[event], frame, path, frame.f_lineno, result)
        return on_event

    previous = sys.gettrace()
    exit_code = 1
    try:
        sys.settrace(on_event)
        _run_script([str(script)])
        exit_code = 0
    finally:
        sys.settrace(previous)
        recorder.stop()
        writer.close(exit_code)


def _compare_steps(monitored: Path, traced: Path) -> None:
    sql = """
        SELECT step, event_type, filename, line_number, function_name, call_depth, frame_id
        FROM steps ORDER BY step
    """
    with closing(open_trace(monitored)) as left, closing(open_trace(traced)) as right:
        for expected, actual in zip(left.execute(sql), right.execute(sql), strict=True):
            assert expected == actual, (expected, actual)


def _report(runs: dict[str, Measurement]) -> None:
    print(
        f"{'Recorder':<22} {'Plain s':>9} {'Record s':>9} {'Slowdown':>10} "
        f"{'Steps':>10} {'Steps/s':>10} {'Trace bytes':>13} {'Bytes/step':>11}"
    )
    for label, run in runs.items():
        print(
            f"{label:<22} {run.plain_seconds:9.5f} {run.record_seconds:9.2f} "
            f"{run.record_seconds / run.plain_seconds:9,.2f}x "
            f"{run.steps:10,d} {run.steps / run.record_seconds:10,.0f} "
            f"{run.trace_bytes:13,d} {run.trace_bytes / run.steps:11.1f}",
            flush=True,
        )


def _report_comparison(
    current: Measurement, before: dict[str, float | int] | None
) -> None:
    rows = {}
    if before is not None:
        rows["before"] = Measurement(
            float(before["plain_seconds"]),
            float(before["record_seconds"]),
            int(before["steps"]),
            int(before["trace_bytes"]),
        )
    rows["after"] = current
    _report(rows)


def _report_queries(database: Path) -> None:
    with closing(open_trace(database)) as connection:
        queries = TraceQueries(connection)
        (step,) = connection.execute(
            "SELECT exit_step FROM invocations WHERE function_name = 'loop'"
        ).fetchone()
        operations: dict[str, Callable[[], object]] = {
            "history pulse": lambda: queries.history("pulse"),
            "first pulse > 0": lambda: queries.first("pulse > 0", function="loop"),
            "calls adjust": lambda: queries.calls("adjust"),
            "writer total": lambda: queries.writer("total", step),
        }
        for label, query in operations.items():
            started = perf_counter()
            result = query()
            elapsed = perf_counter() - started
            assert result
            print(f"{label:<18} {elapsed * 1000:9.2f} ms", flush=True)


if __name__ == "__main__":
    main()
