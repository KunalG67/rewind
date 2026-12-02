import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from rewind.cli import _record_script
from rewind.navigation import Navigator
from rewind.storage.reader import TraceReader
from rewind.storage.state import open_trace
from rewind.storage.trace import TraceWriter

_LOOP = """\
def sum_numbers():
    numbers = list(range(32))
    total = 0
    for _ in range(50):
        for number in numbers:
            total += number
    return total

sum_numbers()
"""


def main() -> None:
    """Measure trace sizes and navigation times for a loop."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        script = root / "loop.py"
        script.write_text(_LOOP, encoding="utf-8")
        print(f"{'Mode':<16} {'Steps':>8} {'Bytes':>12}")
        for label, full in (("full snapshots", True), ("deltas", False)):
            database = root / f"{label}.db"
            _record_script(
                script,
                [str(script)],
                TraceWriter(database, script, _full_snapshots=full),
            )
            with closing(sqlite3.connect(database)) as connection:
                (steps,) = connection.execute("SELECT count(*) FROM steps").fetchone()
            print(f"{label:<16} {steps:8,d} {database.stat().st_size:12,d}")

        with closing(open_trace(root / "deltas.db")) as connection:
            navigator = Navigator(TraceReader(connection))
            navigator.goto(navigator.last_step)
            moves = navigator.last_step - navigator.first_step
            start = perf_counter()
            for _ in range(moves):
                navigator.step_back()
            print(f"step_back  {(perf_counter() - start) / moves * 1e6:9.1f} us/move")

            jumps = 300
            start = perf_counter()
            for index in range(1, jumps + 1):
                navigator.goto(navigator.first_step + index * 7919 % (moves + 1))
            print(f"goto       {(perf_counter() - start) / jumps * 1e6:9.1f} us/move")


if __name__ == "__main__":
    main()
