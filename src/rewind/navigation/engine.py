import ast
import os
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from rewind.navigation.expressions import (
    EXPRESSION_ERRORS,
    inspect_value,
    matches,
    parse_condition,
)
from rewind.storage.reader import Step, TraceReader
from rewind.storage.state import Checkpoint, State, apply_delta, visible_state

_CACHE_SIZE = 64
_REVERSE_WINDOW = 32


@dataclass(frozen=True, slots=True)
class Breakpoint:
    """Identify a line breakpoint and its optional condition."""

    id: int
    filename: str
    line_number: int
    condition: str | None


class Navigator:
    """Hold a position and navigate an open recorded trace."""

    def __init__(self, trace: TraceReader) -> None:
        self._trace = trace
        self.first_step, self.last_step = trace.bounds()
        self._position = trace.position(self.first_step)
        self._cache: OrderedDict[int, Checkpoint] = OrderedDict()
        self._state = self._rebuild(self.first_step, backfill=False)
        self._remember(self.first_step, self._state)
        self._breakpoints: dict[int, tuple[Breakpoint, ast.expr | None]] = {}
        self._next_breakpoint_id = count(1)
        self._reported_errors: set[int] = set()
        self._errors: list[str] = []
        self.hit_breakpoint_id: int | None = None

    @property
    def position(self) -> Step:
        """Return the current recorded location."""
        return self._position

    @property
    def state(self) -> State:
        """Return a copy of the reconstructed state at the current step."""
        return deepcopy(visible_state(self._state))

    @property
    def breakpoints(self) -> tuple[Breakpoint, ...]:
        """Return breakpoints in insertion order."""
        return tuple(breakpoint for breakpoint, _ in self._breakpoints.values())

    def step(self) -> Step:
        """Advance by one recorded step."""
        return self.goto(min(self.position.step + 1, self.last_step))

    def step_back(self) -> Step:
        """Move back by one recorded step."""
        return self.goto(max(self.position.step - 1, self.first_step))

    def next(self) -> Step:
        """Advance to the next step at the current depth or shallower."""
        target = self._trace.at_depth(self.position, reverse=False)
        return self.goto(self.last_step if target is None else target)

    def prev(self) -> Step:
        """Move back to the previous step at the current depth or shallower."""
        target = self._trace.at_depth(self.position, reverse=True)
        return self.goto(self.first_step if target is None else target)

    def finish(self) -> Step:
        """Move to the current frame's return or final recorded step."""
        return self.goto(self._trace.frame_edge(self.position.frame_id, reverse=False))

    def step_out(self) -> Step:
        """Advance to the caller's next recorded step."""
        target = self._trace.at_depth(self.position, reverse=False, shallower=True)
        return self.goto(self.last_step if target is None else target)

    def reverse_finish(self) -> Step:
        """Move to the current frame's start or first recorded step."""
        return self.goto(self._trace.frame_edge(self.position.frame_id, reverse=True))

    def continue_(self) -> Step:
        """Advance to the next breakpoint or the end of the trace."""
        return self._continue(reverse=False)

    def reverse_continue(self) -> Step:
        """Move back to the previous breakpoint or the start of the trace."""
        return self._continue(reverse=True)

    def goto(self, step: int) -> Step:
        """Jump to a recorded step."""
        self.hit_breakpoint_id = None
        previous = self.position.step
        if step == previous:
            return self.position
        if not self.first_step <= step <= self.last_step:
            raise ValueError(f"No recorded step {step}")
        position = self._trace.position(step)
        if step in self._cache:
            state = _fork(self._cache[step])
        elif step < previous:
            state = self._rebuild(step, backfill=True)
        else:
            start, state = previous, _fork(self._state)
            if step - previous > _CACHE_SIZE:
                checkpoint_step, checkpoint = self._trace.checkpoint(step)
                if checkpoint_step > start:
                    start, state = checkpoint_step, checkpoint
            for row in self._trace.deltas(start, step):
                state = apply_delta(state, row)
        self._position, self._state = position, state
        self._remember(step, state)
        return position

    def add_breakpoint(
        self, filename: str | Path, line_number: int, condition: str | None = None
    ) -> Breakpoint:
        """Add a line breakpoint with an optional recorded-value condition."""
        if not 1 <= line_number < 2**63:
            raise ValueError("Breakpoint line must be a positive SQLite integer")
        breakpoint = Breakpoint(
            next(self._next_breakpoint_id),
            os.path.normpath(filename),
            line_number,
            condition,
        )
        expression = None
        if condition is not None:
            try:
                expression = parse_condition(condition)
            except EXPRESSION_ERRORS as error:
                self._report_error(breakpoint, error)
        self._breakpoints[breakpoint.id] = breakpoint, expression
        return breakpoint

    def delete_breakpoint(self, breakpoint_id: int) -> None:
        """Remove the breakpoint with the given ID."""
        if breakpoint_id not in self._breakpoints:
            raise ValueError(f"No breakpoint {breakpoint_id}")
        del self._breakpoints[breakpoint_id]
        self._reported_errors.discard(breakpoint_id)

    def take_errors(self) -> tuple[str, ...]:
        """Return and clear newly reported breakpoint errors."""
        errors = tuple(self._errors)
        self._errors.clear()
        return errors

    def inspect(self, expression: str) -> str:
        """Render a local or an attribute or item at the current step."""
        return inspect_value(expression, visible_state(self._state))

    def _continue(self, *, reverse: bool) -> Step:
        by_location: dict[
            tuple[str, int], list[tuple[Breakpoint, ast.expr | None]]
        ] = {}
        for breakpoint, expression in self._breakpoints.values():
            if breakpoint.condition is None or expression is not None:
                key = (breakpoint.filename, breakpoint.line_number)
                by_location.setdefault(key, []).append((breakpoint, expression))
        while (
            step := self._trace.at_breakpoint(
                by_location.keys(), self.position.step, reverse=reverse
            )
        ) is not None:
            position = self.goto(step)
            for breakpoint, expression in by_location[
                (position.filename, position.line_number)
            ]:
                if expression is None:
                    self.hit_breakpoint_id = breakpoint.id
                    return position
                try:
                    if matches(expression, visible_state(self._state)):
                        self.hit_breakpoint_id = breakpoint.id
                        return position
                except EXPRESSION_ERRORS as error:
                    self._report_error(breakpoint, error)
        return self.goto(self.first_step if reverse else self.last_step)

    def _report_error(self, breakpoint: Breakpoint, error: BaseException) -> None:
        if breakpoint.id not in self._reported_errors:
            self._reported_errors.add(breakpoint.id)
            self._errors.append(f"Breakpoint {breakpoint.id}: {error}")

    def _rebuild(self, step: int, *, backfill: bool) -> Checkpoint:
        start, state = self._trace.checkpoint(step)
        if backfill:
            anchor = max(
                (key for key in self._cache if start < key < step), default=start
            )
            if anchor != start:
                start, state = anchor, _fork(self._cache[anchor])
            if start >= max(self.first_step, step - _REVERSE_WINDOW):
                self._remember(start, state)
        for row in self._trace.deltas(start, step):
            state = apply_delta(state, row)
            if backfill and row[0] >= step - _REVERSE_WINDOW:
                self._remember(row[0], state)
        return state

    def _remember(self, step: int, state: Checkpoint) -> None:
        self._cache[step] = _fork(state)
        self._cache.move_to_end(step)
        if len(self._cache) > _CACHE_SIZE:
            self._cache.popitem(last=False)


def _fork(state: Checkpoint) -> Checkpoint:
    return {
        **state,
        "frames": state["frames"].copy(),
        "objects": state["objects"].copy(),
    }
