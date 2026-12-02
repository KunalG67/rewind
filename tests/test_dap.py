import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from textwrap import dedent
from typing import Any, cast

import pytest

from rewind.cli import _record_script
from rewind.dap import serve
from rewind.dap.protocol import read_message, write_message
from rewind.storage.reader import TraceReader
from rewind.storage.state import open_trace
from rewind.storage.trace import TraceWriter

type Message = dict[str, Any]


def _requests(*requests: tuple[str, Message]) -> bytes:
    stream = BytesIO()
    for seq, (command, arguments) in enumerate(requests, 1):
        write_message(
            stream,
            {"seq": seq, "type": "request", "command": command, "arguments": arguments},
        )
    return stream.getvalue()


def _messages(data: bytes) -> list[Message]:
    stream = BytesIO(data)
    messages = []
    while stream.tell() < len(data):
        messages.append(cast("Message", read_message(stream)))
    assert [message["seq"] for message in messages] == list(range(1, len(messages) + 1))
    return messages


def _serve(*requests: tuple[str, Message]) -> list[Message]:
    sink = BytesIO()
    serve(BytesIO(_requests(*requests)), sink)
    return _messages(sink.getvalue())


def _response(messages: list[Message], command: str, occurrence: int = 0) -> Message:
    return [
        message
        for message in messages
        if message["type"] == "response" and message["command"] == command
    ][occurrence]


def _events(messages: list[Message], event: str) -> list[Message]:
    return [message["body"] for message in messages if message.get("event") == event]


@pytest.fixture
def recorded(tmp_path: Path) -> Iterator[tuple[Path, Path, TraceReader]]:
    script = (tmp_path / "target.py").resolve()
    script.write_text(
        dedent("""\
        class Box:
            pass

        def work():
            box = Box()
            items = [7, 8]
            data = {"items": items}
            box.data = data
            total = 0
            for index in range(4):
                total += index
            return total

        result = work()
        print(result)
        """),
        encoding="utf-8",
    )
    database = tmp_path / "trace.db"
    _record_script(
        script, [str(script)], TraceWriter(database, script, checkpoint_interval=3)
    )
    with closing(open_trace(database)) as connection:
        yield script, database, TraceReader(connection)


def test_navigation_and_breakpoints(recorded: tuple[Path, Path, TraceReader]) -> None:
    script, database, trace = recorded
    source = {"path": str(script)}
    loop = trace.line_steps(str(script), 11)
    (caller,) = trace.line_steps(str(script), 15)
    (call,) = trace.line_steps(str(script), 14)
    first, last = trace.bounds()
    messages = _serve(
        ("initialize", {"pathFormat": "path"}),
        ("launch", {"trace": str(database)}),
        (
            "setBreakpoints",
            {
                "source": source,
                "breakpoints": [
                    {"line": 11, "condition": "index % 2 == 0"},
                    {"line": 300},
                ],
            },
        ),
        ("configurationDone", {}),
        ("threads", {}),
        ("stepIn", {"threadId": 1}),
        ("stepBack", {"threadId": 1}),
        ("next", {}),
        ("continue", {}),
        ("continue", {}),
        ("reverseContinue", {}),
        ("gotoTargets", {"source": source, "line": 11}),
        ("goto", {"threadId": 1, "targetId": call}),
        ("stepIn", {}),
        ("stepOut", {}),
        ("continue", {}),
        ("disconnect", {}),
    )
    capabilities = _response(messages, "initialize")["body"]
    assert capabilities["supportsStepBack"]
    assert capabilities["supportsConfigurationDoneRequest"]
    assert _events(messages, "initialized") == [{}]
    launch = _response(messages, "launch")
    assert launch["seq"] < next(
        m["seq"] for m in messages if m.get("event") == "initialized"
    )
    assert _response(messages, "threads")["body"]["threads"][0]["id"] == 1
    points = _response(messages, "setBreakpoints")["body"]["breakpoints"]
    assert [point["verified"] for point in points] == [True, False]
    assert [event["reason"] for event in _events(messages, "stopped")] == [
        "entry",
        "step",
        "step",
        "step",
        "breakpoint",
        "breakpoint",
        "breakpoint",
        "goto",
        "step",
        "step",
    ]
    assert [
        event["hitBreakpointIds"]
        for event in _events(messages, "stopped")
        if event["reason"] == "breakpoint"
    ] == [[points[0]["id"]]] * 3
    positions = [event["step"] for event in _events(messages, "rewind/position")]
    assert positions[:3] == [first, first + 1, first]
    assert positions[4:] == [loop[0], loop[2], loop[0], call, call + 1, caller]
    targets = _response(messages, "gotoTargets")["body"]["targets"]
    assert [target["id"] for target in targets] == loop
    assert last > caller
    assert _events(messages, "terminated") == [{}]
    assert _response(messages, "disconnect")["success"]


def test_variables_evaluation_and_queries(
    recorded: tuple[Path, Path, TraceReader],
) -> None:
    script, database, trace = recorded
    loop = trace.line_steps(str(script), 11)
    target = loop[2]
    frame = trace.position(target).frame_id
    first, last = trace.bounds()
    messages = _serve(
        ("initialize", {}),
        ("launch", {"trace": str(database)}),
        ("configurationDone", {}),
        ("goto", {"targetId": target}),
        ("stackTrace", {"threadId": 1, "levels": 1}),
        ("scopes", {"frameId": frame}),
        ("variables", {"variablesReference": 1}),
        ("evaluate", {"expression": 'box.data["items"]', "frameId": frame}),
        ("variables", {"variablesReference": 2}),
        ("variables", {"variablesReference": 6, "filter": "named"}),
        (
            "variables",
            {"variablesReference": 3, "filter": "indexed", "start": 1, "count": 1},
        ),
        ("evaluate", {"expression": 'box.data["items"][0]'}),
        ("evaluate", {"expression": "__import__('os')"}),
        ("rewind/history", {"expression": "total", "function": "work"}),
        ("rewind/firstWhere", {"condition": "total == 1", "function": "work"}),
        ("rewind/why", {"expression": "total", "depth": 2}),
        ("rewind/timeline", {"expression": "total", "frameId": frame}),
        ("goto", {"targetId": loop[-1]}),
        ("rewind/why", {"expression": "index", "depth": 2, "serialized": True}),
        ("goto", {"targetId": last}),
        ("variables", {"variablesReference": 1}),
        ("disconnect", {}),
    )
    stack = _response(messages, "stackTrace")["body"]
    assert stack["totalFrames"] == 2
    assert stack["stackFrames"] == [
        {
            "id": frame,
            "name": "work",
            "line": 11,
            "column": 1,
            "source": {"name": script.name, "path": str(script)},
        },
    ]
    assert _response(messages, "scopes")["body"]["scopes"][0]["variablesReference"] == 1
    variables = _response(messages, "variables")["body"]["variables"]
    references = {
        variable["name"]: variable["variablesReference"] for variable in variables
    }
    box, items, data = references["box"], references["items"], references["data"]
    assert (box, items, data) == (2, 3, 4)
    assert next(var for var in variables if var["name"] == "box")["value"] == (
        "Box(data=dict(...))"
    )
    evaluated_items = _response(messages, "evaluate")["body"]["variablesReference"]
    assert evaluated_items != items
    (member,) = _response(messages, "variables", 1)["body"]["variables"]
    assert member["variablesReference"] == 6
    assert member["evaluateName"] == "box.data"
    (member,) = _response(messages, "variables", 2)["body"]["variables"]
    assert member["name"] == "'items'"
    assert member["evaluateName"] == "box.data['items']"
    assert member["variablesReference"] == evaluated_items
    (member,) = _response(messages, "variables", 3)["body"]["variables"]
    assert member == {
        "name": "1",
        "value": "8",
        "type": "int",
        "variablesReference": 0,
        "evaluateName": "items[1]",
    }
    assert _response(messages, "evaluate", 1)["body"]["result"] == "7"
    assert not _response(messages, "evaluate", 2)["success"]
    changes = _response(messages, "rewind/history")["body"]["changes"]
    assert len(changes) == 4
    assert _response(messages, "rewind/firstWhere")["body"]["match"]["step"] < target
    assert _response(messages, "rewind/why")["body"]["tree"]["expression"] == "total"
    latest = json.loads(_response(messages, "rewind/why", 1)["body"]["tree"])
    assert latest["expression"] == "index"
    assert latest["value"]["value"]["repr"] == "3"
    runs = _response(messages, "rewind/timeline")["body"]["runs"]
    assert runs[0][0] == first and runs[-1][1] == last
    assert [value for _, _, value in runs] == [None, "0", "1", "3", "6", None]
    assert all(left[1] + 1 == right[0] for left, right in pairwise(runs))
    assert not _response(messages, "variables", 4)["success"]


def test_dataclass_summary_is_bounded_and_expandable(tmp_path: Path) -> None:
    program = tmp_path / "target.py"
    program.write_text(
        dedent("""\
        from dataclasses import dataclass

        @dataclass
        class Item:
            plan: str
            quantity: int
            description: str

        item = Item("annual", 3, "x" * 300)
        """),
        encoding="utf-8",
    )
    database = tmp_path / "trace.db"
    _record_script(program, [str(program)], TraceWriter(database, program))
    with closing(open_trace(database)) as connection:
        _, last = TraceReader(connection).bounds()
    messages = _serve(
        ("initialize", {}),
        ("launch", {"trace": str(database)}),
        ("configurationDone", {}),
        ("goto", {"targetId": last}),
        ("evaluate", {"expression": "item"}),
        ("variables", {"variablesReference": 1}),
        ("disconnect", {}),
    )
    item = _response(messages, "evaluate")["body"]
    assert item["result"] == "Item(plan='annual', quantity=3, ...)"
    assert item["variablesReference"] == 1
    attributes = {
        attribute["name"]: attribute["value"]
        for attribute in _response(messages, "variables")["body"]["variables"]
    }
    assert attributes["plan"] == "'annual'"
    assert attributes["quantity"] == "3"
    assert attributes["description"].startswith("'xxx")


def test_why_can_explain_a_variable_from_the_selected_caller(tmp_path: Path) -> None:
    script = tmp_path / "target.py"
    script.write_text(
        "def inner():\n    value = 99\n    return value\nvalue = 4\ninner()\n",
        encoding="utf-8",
    )
    database = tmp_path / "trace.db"
    _record_script(script, [str(script)], TraceWriter(database, script))
    with closing(open_trace(database)) as connection:
        trace = TraceReader(connection)
        (step,) = trace.line_steps(str(script), 3)
        caller = trace.position(trace.bounds()[0]).frame_id
    messages = _serve(
        ("initialize", {}),
        ("launch", {"trace": str(database)}),
        ("goto", {"targetId": step}),
        ("scopes", {"frameId": caller}),
        ("variables", {"variablesReference": 1}),
        ("rewind/why", {"expression": "value", "variablesReference": 1}),
        ("rewind/why", {"expression": "value"}),
    )
    variable = next(
        item
        for item in _response(messages, "variables")["body"]["variables"]
        if item["name"] == "value"
    )
    assert variable["evaluateName"] == "value"
    tree = _response(messages, "rewind/why")["body"]["tree"]
    assert tree["observed_frame"] == caller
    assert tree["value"]["value"]["repr"] == "4"
    assert (
        _response(messages, "rewind/why", 1)["body"]["tree"]["value"]["value"]["repr"]
        == "99"
    )


def test_malformed_requests_and_program_launch_on_stdio(tmp_path: Path) -> None:
    program = tmp_path / "target.py"
    program.write_text(
        "import sys\nargument = sys.argv[1]\nprint(argument)\nraise SystemExit(7)\n",
        encoding="utf-8",
    )
    first = _requests(
        ("initialize", {}),
        ("launch", {"program": str(program), "args": 7}),
        (
            "launch",
            {"program": program.name, "cwd": str(tmp_path), "args": ["--argument"]},
        ),
        ("configurationDone", {}),
        ("disconnect", {}),
    )
    command = Path(sys.executable).with_name(
        "rewind.exe" if os.name == "nt" else "rewind"
    )
    result = subprocess.run(
        [str(command), "dap"],
        input=b"Content-Length: 1\r\n\r\n{" + first,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert not result.stderr
    messages = _messages(result.stdout)
    assert messages[0]["type"] == "response" and not messages[0]["success"]
    invalid = _response(messages, "launch")
    assert not invalid["success"] and invalid["request_seq"] == 2
    assert _response(messages, "launch", 1)["success"]
    assert _events(messages, "output") == [
        {"category": "stdout", "output": "--argument\n"}
    ]
    assert _events(messages, "stopped")[0]["reason"] == "entry"
