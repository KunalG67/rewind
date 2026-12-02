import argparse
import json
import runpy
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

from rewind.dap import serve
from rewind.dataflow import DataFlow
from rewind.dataflow.render import render_tree
from rewind.navigation.expressions import EXPRESSION_ERRORS
from rewind.query.commands import configure_query, query_trace
from rewind.query.dump import dump_steps
from rewind.query.replay import replay
from rewind.recorder.monitor import record_events
from rewind.storage import state_at
from rewind.storage.state import open_trace
from rewind.storage.trace import DEFAULT_CHECKPOINT_INTERVAL, TraceWriter


def main(argv: Sequence[str] | None = None) -> None:
    """Run the rewind command line interface."""
    parser = argparse.ArgumentParser(prog="rewind")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('rewind')}"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("dap", help="Serve the Debug Adapter Protocol on stdio")
    run = commands.add_parser(
        "run", help="Execute a Python script", usage="%(prog)s [-h] script [args ...]"
    )
    run.add_argument("script_and_args", nargs=argparse.REMAINDER, metavar="script")
    record = commands.add_parser(
        "record",
        help="Record a Python script",
        usage="%(prog)s [--include PATH] [--exclude PATH] [--checkpoint-interval N] script [args ...] -o trace.db",
    )
    record.add_argument("-o", dest="output", type=Path, metavar="trace.db")
    record.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="PATH",
        help="Record matching files, directories, or globs",
    )
    record.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATH",
        help="Skip matching files, directories, or globs",
    )
    record.add_argument(
        "--checkpoint-interval", type=int, default=DEFAULT_CHECKPOINT_INTERVAL
    )
    record.add_argument("script_and_args", nargs=argparse.REMAINDER, metavar="script")
    dump = commands.add_parser("dump", help="Print recorded steps")
    dump.add_argument("database", type=Path, metavar="trace.db")
    dump.add_argument("--limit", type=int, help="Maximum number of steps to print")
    dump.add_argument("--function", help="Exact function name to match")
    state = commands.add_parser("state", help="Show the reconstructed state at a step")
    state.add_argument("database", type=Path, metavar="trace.db")
    state.add_argument("--step", type=int, required=True)
    replay_parser = commands.add_parser(
        "replay", help="Navigate a recorded trace interactively"
    )
    replay_parser.add_argument("database", type=Path, metavar="trace.db")
    query_parser = commands.add_parser("query", help="Search a recorded trace")
    configure_query(query_parser)
    why = commands.add_parser(
        "why", help="Explain a value's recorded data dependencies"
    )
    why.add_argument("database", type=Path, metavar="trace.db")
    why.add_argument(
        "expression", help="Local name, path, or 'return' at a return step"
    )
    why.add_argument("--step", type=int, required=True)
    why.add_argument("--depth", type=int)
    why.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "dap":
        serve(sys.stdin.buffer, sys.stdout.buffer)
        return

    if args.command == "dump":
        if args.limit is not None and args.limit < 0:
            dump.error("--limit must be nonnegative")
        try:
            dump_steps(args.database, args.limit, args.function)
        except sqlite3.Error as error:
            dump.error(str(error))
        return

    if args.command == "state":
        try:
            print(json.dumps(state_at(args.database, args.step), indent=2))
        except (sqlite3.Error, ValueError) as error:
            state.error(str(error))
        return

    if args.command == "replay":
        try:
            replay(args.database)
        except (sqlite3.Error, ValueError) as error:
            replay_parser.error(str(error))
        return

    if args.command == "query":
        try:
            query_trace(args)
        except (sqlite3.Error, *EXPRESSION_ERRORS) as error:
            query_parser.error(str(error))
        return

    if args.command == "why":
        try:
            with closing(open_trace(args.database)) as connection:
                tree = DataFlow(connection).explain(
                    args.expression, args.step, args.depth
                )
                print(render_tree(tree, as_json=args.json))
        except (sqlite3.Error, *EXPRESSION_ERRORS) as error:
            why.error(str(error))
        return

    script_argv: list[str] = args.script_and_args
    if script_argv[:1] == ["--"]:
        script_argv = script_argv[1:]
    script_parser = record if args.command == "record" else run
    if not script_argv:
        script_parser.error("the following arguments are required: script")

    if args.command == "run":
        _run_script(script_argv)
        return

    output: Path | None = args.output
    if output is None and len(script_argv) >= 3 and script_argv[-2] == "-o":
        output = Path(script_argv[-1])
        script_argv = script_argv[:-2]
    if output is None:
        record.error("-o trace.db is required")
    if args.checkpoint_interval < 1:
        record.error("--checkpoint-interval must be positive")
    script = Path(script_argv[0]).resolve()
    try:
        trace = TraceWriter(
            output, script, checkpoint_interval=args.checkpoint_interval
        )
    except sqlite3.Error as error:
        record.error(str(error))
    _record_script(
        script, script_argv, trace, include=args.include, exclude=args.exclude
    )


def _run_script(script_argv: list[str]) -> None:
    script = Path(script_argv[0])
    original_argv = sys.argv
    original_path = sys.path
    if not sys.flags.safe_path and script.is_file():
        sys.path = [str(script.resolve().parent), *original_path]
    sys.argv = script_argv
    try:
        runpy.run_path(script_argv[0], run_name="__main__")
    finally:
        sys.argv = original_argv
        sys.path = original_path


def _record_script(
    script: Path,
    script_argv: list[str],
    trace: TraceWriter,
    *,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> None:
    exit_code = 1
    try:
        with record_events(script, trace, include=include, exclude=exclude):
            _run_script(script_argv)
    except SystemExit as error:
        code = error.code
        if isinstance(code, int):
            exit_code = int.__int__(code)
            if not -(2**63) <= exit_code < 2**63:
                exit_code = -1
        elif code is None:
            exit_code = 0
        raise
    else:
        exit_code = 0
    finally:
        trace.close(exit_code)
