import builtins
import site
import sys
import sysconfig
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from fnmatch import fnmatch
from functools import cache
from inspect import CO_VARARGS, CO_VARKEYWORDS
from itertools import count
from pathlib import Path
from threading import Lock
from types import CodeType, FrameType, FunctionType

from rewind.recorder.objects import ObjectTracker, describe_value, stable_repr
from rewind.storage.history import CallSite
from rewind.storage.state import FrameState, Locals, ReprValue
from rewind.storage.trace import TraceWriter

_MONITORING = sys.monitoring
_EVENTS = _MONITORING.events
_LOCAL_EVENTS = _EVENTS.LINE | _EVENTS.PY_RETURN
_MISSING = object()


def _claim_tool() -> int:
    for tool_id in (3, 4):
        try:
            _MONITORING.use_tool_id(tool_id, "rewind")
        except ValueError:
            continue
        return tool_id
    raise RuntimeError("No sys.monitoring tool ID available for rewind")


def _path_matcher(cwd: Path, pattern: str) -> Callable[[Path], bool]:
    path = cwd / pattern
    if not any(char in pattern for char in "*?[") or path.exists():
        resolved = path.resolve()
        return lambda candidate: candidate.is_relative_to(resolved)

    parts = path.parts
    first_glob = next(
        index for index, part in enumerate(parts) if any(char in part for char in "*?[")
    )
    root = Path(*parts[:first_glob]).resolve()
    tail = parts[first_glob:]

    def matches(candidate: Path) -> bool:
        if not candidate.is_relative_to(root):
            return False
        relative = candidate.relative_to(root).parts

        @cache
        def match(index: int, offset: int) -> bool:
            if index == len(tail):
                return True
            if tail[index] == "**":
                return match(index + 1, offset) or (
                    offset < len(relative) and match(index, offset + 1)
                )
            return (
                offset < len(relative)
                and fnmatch(relative[offset], tail[index])
                and match(index + 1, offset + 1)
            )

        return match(0, 0)

    return matches


class FrameRecorder:
    """Capture the visible frames for a trace event."""

    def __init__(
        self,
        script: Path,
        trace: TraceWriter,
        *,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
    ) -> None:
        self._trace = trace
        self._frames: dict[FrameType, _FrameBindings] = {}
        self._stack_cache: (
            tuple[FrameType, FrameType | None, list[tuple[FrameType, _FrameBindings]]]
            | None
        ) = None
        self._next_frame_id = count(1)
        self._positions: dict[
            int,
            tuple[
                CodeType, list[tuple[int | None, int | None, int | None, int | None]]
            ],
        ] = {}
        self._objects = ObjectTracker()
        self._lock = Lock()
        self._stopped = False
        cwd = Path.cwd()
        included = tuple(_path_matcher(cwd, pattern) for pattern in include)
        excluded_patterns = tuple(_path_matcher(cwd, pattern) for pattern in exclude)
        script_directory = script.parent
        excluded = (
            Path(__file__).resolve().parents[1],
            Path(site.getusersitepackages()).resolve(),
            *(
                Path(sysconfig.get_path(key)).resolve()
                for key in ("stdlib", "platstdlib", "purelib", "platlib")
            ),
        )

        @cache
        def source_path(filename: str) -> str | None:
            if filename.startswith("<"):
                return None
            try:
                path = (cwd / filename).resolve()
            except (OSError, RuntimeError, ValueError):
                return None
            if any(matches(path) for matches in excluded_patterns):
                return None
            if included:
                return str(path) if any(matches(path) for matches in included) else None
            if path == script or (
                path.is_relative_to(script_directory)
                and not any(path.is_relative_to(root) for root in excluded)
            ):
                return str(path)
            return None

        self._source_path = source_path
        self._code_paths: dict[int, tuple[CodeType, str | None]] = {}

    def code_path(self, code: CodeType) -> str | None:
        """Return the cached recording path for this code object."""
        key = id(code)
        if (entry := self._code_paths.get(key)) is None:
            entry = code, self._source_path(code.co_filename)
            self._code_paths[key] = entry
        return entry[1]

    def capture(
        self,
        event_type: str,
        frame: FrameType,
        path: str,
        line: int,
        result: ReprValue | None = None,
    ) -> None:
        """Snapshot the in-scope call stack and queue its event."""
        back = frame.f_back
        cached = self._stack_cache
        if cached is not None and cached[0] is frame and cached[1] is back:
            stack = cached[2]
        else:
            stack = [(frame, self._bindings(frame, path))]
            caller = back
            while caller is not None:
                caller_path = self.code_path(caller.f_code)
                if caller_path is not None:
                    stack.append((caller, self._bindings(caller, caller_path)))
                caller = caller.f_back
            stack.reverse()
            self._stack_cache = frame, back, stack

        frames: list[FrameState] = []
        roots: list[tuple[int, object]] = []
        for item, bindings in stack:
            frames.append(
                bindings.observe(
                    item, line if item is frame else item.f_lineno, self._objects
                )
            )
            if bindings.roots:
                roots.extend(bindings.roots.values())
        # A callee can mutate a caller's local through a global, closure, or alias.
        visible_objects = self._objects.snapshot(roots)
        with self._lock:
            if self._stopped:
                return
            self._trace.write_step(event_type, frames, visible_objects)
            captured = frames[-1]
            frame_id = captured["frame_id"]
            if event_type == "PY_START":
                code = frame.f_code
                argument_count = (
                    code.co_argcount
                    + code.co_kwonlyargcount
                    + bool(code.co_flags & CO_VARARGS)
                    + bool(code.co_flags & CO_VARKEYWORDS)
                )
                self._trace.enter_frame(
                    frame_id,
                    captured["function_name"],
                    {
                        name: captured["locals"][name]
                        for name in code.co_varnames[:argument_count]
                        if name in captured["locals"]
                    },
                    self._call_site(frame, stack),
                )
            elif result is not None:
                self._trace.leave_frame(frame_id, result, raised=False)
                self._trace.discard_frame(frame_id)
                del self._frames[frame]
                self._stack_cache = None

    def _call_site(
        self, frame: FrameType, stack: list[tuple[FrameType, "_FrameBindings"]]
    ) -> CallSite | None:
        back = frame.f_back
        if (
            back is None
            or len(stack) < 2
            or stack[-2][0] is not back
            or back.f_lasti < 0
        ):
            return None
        caller_code = back.f_code
        key = id(caller_code)
        if (entry := self._positions.get(key)) is None:
            entry = caller_code, list(caller_code.co_positions())
            self._positions[key] = entry
        # CPython stores source positions per two-byte code unit, including call caches.
        line, end_line, column, end_column = entry[1][back.f_lasti // 2]
        if line is None or end_line is None or column is None or end_column is None:
            return None
        code = frame.f_code
        return (
            stack[-2][1].frame_id,
            (line, end_line, column, end_column),
            code.co_argcount,
            code.co_posonlyargcount,
        )

    def _bindings(self, frame: FrameType, path: str) -> "_FrameBindings":
        with self._lock:
            bindings = self._frames.get(frame)
            if bindings is None:
                bindings = _FrameBindings(
                    next(self._next_frame_id), path, frame.f_code.co_name
                )
                self._frames[frame] = bindings
            return bindings

    def unwind(self, frame: FrameType, exception: BaseException) -> None:
        """Save an escaping exception and release its frame."""
        result = describe_value(exception)
        with self._lock:
            if (bindings := self._frames.pop(frame, None)) is not None:
                frame_id = bindings.frame_id
                self._trace.leave_frame(frame_id, result, raised=True)
                self._trace.discard_frame(frame_id)
                self._stack_cache = None

    def stop(self) -> None:
        """Stop accepting events and release live-frame references."""
        with self._lock:
            self._stopped = True
            self._frames.clear()
            self._stack_cache = None


class _FrameBindings:
    def __init__(self, frame_id: int, filename: str, function: str) -> None:
        self.frame_id = frame_id
        self.roots: dict[str, tuple[int, object]] = {}
        self._raw: dict[str, object] = {}
        self._opaque: set[str] = set()
        self._functions: dict[str, tuple[FunctionType, str]] = {}
        self._snapshot: FrameState = {
            "frame_id": frame_id,
            "filename": filename,
            "function_name": function,
            "line_number": -1,
            "locals": {},
        }

    def observe(
        self, frame: FrameType, line: int, objects: ObjectTracker
    ) -> FrameState:
        live = dict(frame.f_locals)
        before = self._raw
        recorded = self._snapshot["locals"]
        changes = [
            (name, value)
            for name, value in live.items()
            if before.get(name, _MISSING) is not value
        ]
        removed = (
            before.keys() - live.keys() if changes or len(live) != len(before) else ()
        )
        updated: Locals | None = None
        for name in removed:
            del before[name]
            self.roots.pop(name, None)
            self._functions.pop(name, None)
            self._opaque.discard(name)
            if updated is None:
                updated = recorded.copy()
            del updated[name]

        for name, value in changes:
            before[name] = value
            self._functions.pop(name, None)
            self._opaque.discard(name)
            represented = objects.binding(name, value)
            if isinstance(object_id := represented.get("object_id"), int):
                self.roots[name] = object_id, value
            else:
                self.roots.pop(name, None)
                if type(value) is FunctionType:
                    self._functions[name] = value, value.__qualname__
                elif not stable_repr(value) and not (
                    name == "__builtins__" and value is vars(builtins)
                ):
                    self._opaque.add(name)
            if represented != recorded.get(name):
                if updated is None:
                    updated = recorded.copy()
                updated[name] = represented

        # Arbitrary repr methods have no reliable identity-based stability check.
        changed_functions = [
            name
            for name, (function, qualname) in self._functions.items()
            if function.__qualname__ != qualname
        ]
        changed_names = {name for name, _ in changes} if self._opaque else ()
        for name in (*self._opaque, *changed_functions):
            if name in changed_names:
                continue
            value = before[name]
            if type(value) is FunctionType:
                self._functions[name] = value, value.__qualname__
            represented = describe_value(value)
            if represented != (recorded if updated is None else updated).get(name):
                if updated is None:
                    updated = recorded.copy()
                updated[name] = represented
        if updated is not None or line != self._snapshot["line_number"]:
            self._snapshot = {
                **self._snapshot,
                "line_number": line,
                "locals": recorded if updated is None else updated,
            }
        return self._snapshot


@contextmanager
def record_events(
    script: Path,
    trace: TraceWriter,
    *,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> Iterator[None]:
    """Record Python execution events within the script directory."""
    recorder = FrameRecorder(script, trace, include=include, exclude=exclude)
    code_path = recorder.code_path
    capture = recorder.capture
    active_code: dict[int, CodeType] = {}
    lock = Lock()
    stopped = False

    def on_start(code: CodeType, offset: int) -> object:
        path = code_path(code)
        if path is None:
            return _MONITORING.DISABLE
        with lock:
            if stopped:
                return None
            if id(code) not in active_code:
                _MONITORING.set_local_events(tool_id, code, _LOCAL_EVENTS)
                active_code[id(code)] = code
        frame = sys._getframe(1)
        capture("PY_START", frame, path, frame.f_lineno)
        return None

    def on_line(code: CodeType, line: int) -> None:
        path = code_path(code)
        if path is not None:
            capture("LINE", sys._getframe(1), path, line)

    def on_return(code: CodeType, offset: int, value: object) -> None:
        path = code_path(code)
        if path is not None:
            frame = sys._getframe(1)
            capture("PY_RETURN", frame, path, frame.f_lineno, describe_value(value))

    def on_raise(code: CodeType, offset: int, exception: BaseException) -> None:
        # RAISE does not support DISABLE, even when the source is out of scope.
        path = code_path(code)
        if path is not None:
            frame = sys._getframe(1)
            capture("RAISE", frame, path, frame.f_lineno)

    def on_unwind(code: CodeType, offset: int, exception: BaseException) -> None:
        if code_path(code) is not None:
            recorder.unwind(sys._getframe(1), exception)

    callbacks: dict[int, Callable[..., object]] = {
        _EVENTS.PY_START: on_start,
        _EVENTS.LINE: on_line,
        _EVENTS.PY_RETURN: on_return,
        _EVENTS.RAISE: on_raise,
        _EVENTS.PY_UNWIND: on_unwind,
    }
    tool_id = _claim_tool()
    try:
        for event, callback in callbacks.items():
            _MONITORING.register_callback(tool_id, event, callback)
        # A previous run may have disabled locations that this run needs.
        _MONITORING.restart_events()
        _MONITORING.set_events(
            tool_id, _EVENTS.PY_START | _EVENTS.RAISE | _EVENTS.PY_UNWIND
        )
        yield
    finally:
        _MONITORING.set_events(tool_id, 0)
        with lock:
            stopped = True
            recorder.stop()
            for code in active_code.values():
                _MONITORING.set_local_events(tool_id, code, 0)
        for event in callbacks:
            _MONITORING.register_callback(tool_id, event, None)
        _MONITORING.free_tool_id(tool_id)
