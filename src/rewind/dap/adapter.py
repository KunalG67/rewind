import ast
import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import asdict
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from rewind.dap.protocol import read_message, write_message
from rewind.dap.values import Variables, timeline
from rewind.dataflow import DataFlow
from rewind.dataflow.render import render_tree
from rewind.navigation import Navigator
from rewind.navigation.expressions import EXPRESSION_ERRORS, parse_access, resolve_value
from rewind.query.history import TraceQueries
from rewind.storage.reader import TraceReader
from rewind.storage.state import FrameState, State, open_trace

type _Fields = dict[str, object]
_THREAD = 1


def serve(source: BinaryIO, sink: BinaryIO) -> None:
    """Serve a single DAP client until disconnect or EOF."""
    with ExitStack() as resources:
        adapter = _Adapter(resources)
        sequence = count(1)

        def send(message: _Fields) -> None:
            write_message(sink, {"seq": next(sequence), **message})

        while not adapter.disconnected:
            response: _Fields = {"type": "response", "request_seq": 0, "command": ""}
            try:
                request = _object(read_message(source), "request")
                if type(request.get("seq")) is int:
                    response["request_seq"] = request["seq"]
                if isinstance(request.get("command"), str):
                    response["command"] = request["command"]
                _integer(request, "seq", minimum=1)
                command = _text(request, "command")
                if request.get("type") != "request":
                    raise ValueError("Expected a DAP request")
                arguments = _object(request.get("arguments", {}), "arguments")
                body = adapter.request(command, arguments)
            except EOFError:
                return
            except (OSError, sqlite3.Error, *EXPRESSION_ERRORS) as error:
                adapter.events.clear()
                send({**response, "success": False, "message": str(error)})
            else:
                send({**response, "success": True, "body": body})
                for event in adapter.events:
                    send(event)
                adapter.events.clear()


class _Adapter:
    def __init__(self, resources: ExitStack) -> None:
        self._resources = resources
        self._initialized = False
        self._configured = False
        self._terminated = False
        self.disconnected = False
        self.events: list[_Fields] = []
        self._navigator: Navigator | None = None
        self._reader: TraceReader | None = None
        self._connection: sqlite3.Connection | None = None
        self._variables = Variables()
        self._snapshot: State | None = None
        self._line_offset = 0
        self._column = 1
        self._dispatch: dict[str, Callable[[_Fields], _Fields]] = {
            "initialize": self._initialize,
            "launch": self._launch,
            "disconnect": self._disconnect,
            "configurationDone": self._configuration_done,
            "setBreakpoints": self._breakpoints,
            "threads": self._threads,
            "stackTrace": self._stack,
            "scopes": self._scopes,
            "variables": self._expand,
            "evaluate": self._evaluate,
            "goto": self._goto,
            "gotoTargets": self._targets,
            "rewind/history": self._history,
            "rewind/why": self._why,
            "rewind/firstWhere": self._first_where,
            "rewind/timeline": self._timeline,
            "rewind/position": lambda _: self._position(),
        }

    def request(self, command: str, args: _Fields) -> _Fields:
        if command in {"initialize", "launch", "disconnect"}:
            return self._dispatch[command](args)
        if self._navigator is None or self._terminated:
            raise ValueError("No active trace")
        if command in {
            "next",
            "stepIn",
            "stepOut",
            "stepBack",
            "continue",
            "reverseContinue",
        }:
            return self._move(command, args)
        if command not in self._dispatch:
            raise ValueError(f"Unsupported request {command!r}")
        return self._dispatch[command](args)

    @property
    def nav(self) -> Navigator:
        assert self._navigator is not None
        return self._navigator

    @property
    def reader(self) -> TraceReader:
        assert self._reader is not None
        return self._reader

    @property
    def connection(self) -> sqlite3.Connection:
        assert self._connection is not None
        return self._connection

    @property
    def state(self) -> State:
        if self._snapshot is None:
            self._snapshot = self.nav.state
        return self._snapshot

    def _event(self, event: str, body: _Fields) -> None:
        self.events.append({"type": "event", "event": event, "body": body})

    def _stop(self, reason: str, *, hit: int | None = None) -> None:
        self._variables.clear()
        self._snapshot = None
        body: _Fields = {
            "reason": reason,
            "threadId": _THREAD,
            "allThreadsStopped": True,
        }
        if hit is not None:
            body["hitBreakpointIds"] = [hit]
        self._event("stopped", body)
        self._event("rewind/position", self._position())

    def _position(self) -> _Fields:
        return {
            "step": self.nav.position.step,
            "frameId": self.nav.position.frame_id,
            "firstStep": self.nav.first_step,
            "lastStep": self.nav.last_step,
        }

    def _terminate(self) -> None:
        if self._navigator is not None and not self._terminated:
            self._terminated = True
            self._event("terminated", {})

    def _initialize(self, args: _Fields) -> _Fields:
        if self._initialized:
            raise ValueError("Adapter is already initialized")
        if args.get("pathFormat", "path") != "path":
            raise ValueError("Rewind requires native source paths")
        self._line_offset = 0 if _boolean(args, "linesStartAt1", default=True) else 1
        self._column = 1 if _boolean(args, "columnsStartAt1", default=True) else 0
        self._initialized = True
        return {
            "supportsConfigurationDoneRequest": True,
            "supportsConditionalBreakpoints": True,
            "supportsStepBack": True,
            "supportsGotoTargetsRequest": True,
            "supportsEvaluateForHovers": True,
        }

    def _launch(self, args: _Fields) -> _Fields:
        if not self._initialized or self._navigator is not None:
            raise ValueError(
                "Launch requires an initialized adapter without an active trace"
            )
        if ("trace" in args) == ("program" in args):
            raise ValueError("Specify exactly one of trace or program")
        cwd = Path(_text(args, "cwd") if "cwd" in args else Path.cwd()).resolve()
        with ExitStack() as launch:
            result = None
            if "trace" in args:
                path = cwd / _text(args, "trace")
            else:
                program = (cwd / _text(args, "program")).resolve()
                script_args = args.get("args", [])
                if not isinstance(script_args, list) or not all(
                    isinstance(arg, str) for arg in script_args
                ):
                    raise ValueError("args must be an array of strings")
                path = (
                    Path(launch.enter_context(TemporaryDirectory(prefix="rewind-dap-")))
                    / "trace.db"
                )
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "from rewind.cli import main; main()",
                        "record",
                        "-o",
                        str(path),
                        str(program),
                        *script_args,
                    ],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                )
            try:
                connection = launch.enter_context(closing(open_trace(path)))
                reader = TraceReader(connection)
                navigator = Navigator(reader)
            except (sqlite3.Error, ValueError) as error:
                if result is not None and result.stderr.strip():
                    raise ValueError(result.stderr.strip()) from error
                raise
            self._resources.enter_context(launch.pop_all())
        self._connection, self._reader, self._navigator = connection, reader, navigator
        if result is not None:
            for category, output in (
                ("stdout", result.stdout),
                ("stderr", result.stderr),
            ):
                if output:
                    self._event("output", {"category": category, "output": output})
        self._event("initialized", {})
        return {}

    def _configuration_done(self, args: _Fields) -> _Fields:
        if self._configured:
            raise ValueError("Configuration has already completed")
        self._configured = True
        self._stop("entry")
        return {}

    def _disconnect(self, args: _Fields) -> _Fields:
        self._terminate()
        self.disconnected = True
        return {}

    def _threads(self, args: _Fields) -> _Fields:
        return {"threads": [{"id": _THREAD, "name": "Recorded execution"}]}

    def _stack(self, args: _Fields) -> _Fields:
        _thread(args)
        start = _integer(args, "startFrame", default=0)
        levels = _integer(args, "levels", default=0)
        stack = list(reversed(self.state["stack"]))
        page = stack[start:] if levels == 0 else stack[start : start + levels]
        return {
            "totalFrames": len(stack),
            "stackFrames": [
                {
                    "id": frame["frame_id"],
                    "name": frame["function_name"],
                    "source": {
                        "name": Path(frame["filename"]).name,
                        "path": frame["filename"],
                    },
                    "line": max(1, frame["line_number"]) - self._line_offset,
                    "column": self._column,
                }
                for frame in page
            ],
        }

    def _frame(self, args: _Fields) -> FrameState:
        frame_id = _integer(
            args, "frameId", default=self.nav.position.frame_id, minimum=1
        )
        for frame in self.state["stack"]:
            if frame["frame_id"] == frame_id:
                return frame
        raise ValueError(f"No active frame {frame_id}")

    def _scopes(self, args: _Fields) -> _Fields:
        frame = self._frame(args)
        return {
            "scopes": [
                {
                    "name": "Locals",
                    "presentationHint": "locals",
                    "variablesReference": self._variables.scope(
                        frame["locals"], frame["frame_id"]
                    ),
                    "expensive": False,
                }
            ]
        }

    def _expand(self, args: _Fields) -> _Fields:
        filter_ = _text(args, "filter") if "filter" in args else None
        if filter_ not in {None, "indexed", "named"}:
            raise ValueError("filter must be indexed or named")
        return {
            "variables": self._variables.expand(
                _integer(args, "variablesReference", minimum=1),
                self.state["objects"],
                _integer(args, "start", default=0),
                _integer(args, "count", default=0),
                filter_,
            )
        }

    def _evaluate(self, args: _Fields) -> _Fields:
        expression = parse_access(_text(args, "expression"))
        objects = self.state["objects"]
        frame = self._frame(args)
        value = resolve_value(expression, frame["locals"], objects)
        result = self._variables.describe(
            value, objects, (frame["frame_id"], ast.unparse(expression))
        )
        result["result"] = result.pop("value")
        return result

    def _source(self, args: _Fields) -> str:
        return str(Path(_text(_object(args.get("source"), "source"), "path")).resolve())

    def _line(self, args: _Fields) -> int:
        return _integer(args, "line", minimum=1 - self._line_offset) + self._line_offset

    def _breakpoints(self, args: _Fields) -> _Fields:
        filename = self._source(args)
        requested = args.get("breakpoints", [])
        if not isinstance(requested, list):
            raise TypeError("breakpoints must be an array")
        entries = []
        for request in requested:
            entry = _object(request, "breakpoint")
            condition = _text(entry, "condition") if "condition" in entry else None
            entries.append(
                (
                    self._line(entry),
                    condition,
                    "hitCondition" in entry or "logMessage" in entry,
                )
            )
        for existing in self.nav.breakpoints:
            if existing.filename == filename:
                self.nav.delete_breakpoint(existing.id)
        breakpoints = []
        for line, condition, unsupported in entries:
            reply: _Fields = {"verified": False, "line": line - self._line_offset}
            if unsupported:
                reply["message"] = "Only line and conditional breakpoints are supported"
            elif not self.reader.line_steps(filename, line, limit=1):
                reply["message"] = "No recorded event on this line"
            else:
                installed = self.nav.add_breakpoint(filename, line, condition)
                errors = self.nav.take_errors()
                reply.update(id=installed.id, verified=not errors)
                if errors:
                    reply["message"] = errors[0]
                    self.nav.delete_breakpoint(installed.id)
            breakpoints.append(reply)
        return {"breakpoints": breakpoints}

    def _move(self, command: str, args: _Fields) -> _Fields:
        _thread(args)
        nav = self.nav
        motion = {
            "next": nav.next,
            "stepIn": nav.step,
            "stepOut": nav.step_out,
            "stepBack": nav.step_back,
            "continue": nav.continue_,
            "reverseContinue": nav.reverse_continue,
        }
        position = motion[command]()
        for error in nav.take_errors():
            self._event("output", {"category": "stderr", "output": error + "\n"})
        if nav.hit_breakpoint_id is not None:
            self._stop("breakpoint", hit=nav.hit_breakpoint_id)
        elif (
            command in {"next", "stepIn", "stepOut", "continue"}
            and position.step == nav.last_step
        ):
            self._terminate()
        else:
            self._stop("entry" if command == "reverseContinue" else "step")
        return {"allThreadsContinued": True} if command == "continue" else {}

    def _goto(self, args: _Fields) -> _Fields:
        _thread(args)
        self.nav.goto(_integer(args, "targetId", minimum=1))
        self._stop("goto")
        return {}

    def _targets(self, args: _Fields) -> _Fields:
        line = self._line(args)
        return {
            "targets": [
                {"id": step, "label": f"Step {step}", "line": line - self._line_offset}
                for step in self.reader.line_steps(self._source(args), line)
            ]
        }

    def _history(self, args: _Fields) -> _Fields:
        function = _text(args, "function") if "function" in args else None
        changes = TraceQueries(self.connection).history(
            _text(args, "expression"), function
        )
        return {"changes": [asdict(change) for change in changes]}

    def _why(self, args: _Fields) -> _Fields:
        step = _integer(args, "step", default=self.nav.position.step, minimum=1)
        depth = _integer(args, "depth") if "depth" in args else None
        serialized = _boolean(args, "serialized", default=False)
        frame_id = None
        if "variablesReference" in args:
            reference = _integer(args, "variablesReference", minimum=1)
            frame_id = self._variables.frame_id(reference)
            if frame_id is None:
                raise ValueError("Select a variable at the current stop")
        tree = DataFlow(self.connection).explain(
            _text(args, "expression"), step, depth, frame_id=frame_id
        )
        payload = render_tree(tree, as_json=True)
        # The webview can parse trees deeper than Python's JSON recursion limit.
        return {"tree": payload if serialized else json.loads(payload)}

    def _first_where(self, args: _Fields) -> _Fields:
        function = _text(args, "function") if "function" in args else None
        hit = TraceQueries(self.connection).first(_text(args, "condition"), function)
        return {"match": None if hit is None else asdict(hit)}

    def _timeline(self, args: _Fields) -> _Fields:
        frame_id = _integer(
            args, "frameId", default=self.nav.position.frame_id, minimum=1
        )
        start = _integer(
            args, "startStep", default=self.nav.first_step, minimum=self.nav.first_step
        )
        end = _integer(args, "endStep", default=self.nav.last_step, minimum=start)
        if end > self.nav.last_step:
            raise ValueError("Timeline range exceeds the recorded trace")
        runs = timeline(
            self.connection, _text(args, "expression"), frame_id, start, end
        )
        return {**self._position(), "frameId": frame_id, "runs": runs}


def _object(value: object, name: str) -> _Fields:
    if not isinstance(value, dict):
        raise TypeError(f"{name} must be an object")
    return value


def _text(args: _Fields, key: str) -> str:
    if not isinstance(value := args.get(key), str) or not value.strip():
        raise ValueError(f"{key} must be a nonempty string")
    return value


def _boolean(args: _Fields, key: str, *, default: bool) -> bool:
    if not isinstance(value := args.get(key, default), bool):
        raise TypeError(f"{key} must be a boolean")
    return value


def _integer(
    args: _Fields, key: str, *, default: int | None = None, minimum: int = 0
) -> int:
    value = args.get(key, default)
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"{key} must be an integer between {minimum} and {2**63 - 1}")
    return value


def _thread(args: _Fields) -> None:
    if _integer(args, "threadId", default=_THREAD, minimum=1) != _THREAD:
        raise ValueError("Unknown thread")
