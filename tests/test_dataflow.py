import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from textwrap import dedent

import pytest

from rewind.cli import _record_script
from rewind.dataflow import DataFlow, Explanation
from rewind.dataflow.render import render_tree, walk_tree
from rewind.navigation.expressions import EXPRESSION_ERRORS, parse_path, resolve_value
from rewind.storage import state_at
from rewind.storage.state import open_trace
from rewind.storage.trace import TraceWriter

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
_INVOICE = Path(__file__).with_name("fixtures") / "invoice.py"
_REWIND = Path(sys.executable).with_name("rewind.exe" if os.name == "nt" else "rewind")


@contextmanager
def _record(
    folder: Path, source: str | Path, *, exclude: tuple[str, ...] = ()
) -> Iterator[tuple[DataFlow, Path, int]]:
    if isinstance(source, str):
        script = (folder / "target.py").resolve()
        script.write_text(dedent(source).lstrip("\n"), encoding="utf-8")
    else:
        script = source.resolve()
    database = folder / "trace.db"
    _record_script(
        script, [str(script)], TraceWriter(database, script), exclude=exclude
    )
    with closing(open_trace(database)) as connection:
        (step,) = connection.execute("SELECT MAX(step) FROM steps").fetchone()
        yield DataFlow(connection), database, step


def _nodes(tree: Explanation) -> list[Explanation]:
    return [node for _, node in walk_tree(tree)]


def _repr(node: Explanation) -> object:
    return node.value.value.get("repr") if node.value is not None else None


def test_assignment_chain_and_depth_limit(tmp_path: Path) -> None:
    with _record(tmp_path, "a = 2\nb = a + 1\nc = b * 2\nd = c - 1\ne = d\n") as (
        flow,
        _,
        step,
    ):
        tree = flow.explain("e", step)
        chain = [node for node in _nodes(tree) if node.expression.isidentifier()]
        assert [(node.expression, node.line) for node in chain] == [
            ("e", 5),
            ("d", 4),
            ("c", 3),
            ("b", 2),
            ("a", 1),
        ]
        assert _repr(tree) == "5"
        assert flow.explain("__name__", step).status == "program_start"
        assert flow.explain("e", step, depth=0).status == "depth_limit"
        limited = flow.explain("e", step, depth=2)
        assert limited.children[0].children[0].status == "depth_limit"
        assert not limited.children[0].children[0].children
        with pytest.raises(ValueError, match="nonnegative"):
            flow.explain("e", step, depth=-1)


def test_augmented_assignment_unpacking_and_repeated_dependency(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        "source = 2\nunused = 7\nfirst, second = (source, unused)\nfirst += source\n",
    ) as (flow, _, step):
        tree = flow.explain("first", step)
        prior, increment = tree.children
        assert (tree.line, prior.line, increment.line) == (4, 3, 1)
        assert [item.expression for item in prior.children] == ["source"]
        assert "unused" not in [node.expression for node in _nodes(tree)]
        (reuse,) = [node for node in _nodes(tree) if node.status == "cycle"]
        original = next(node for node in _nodes(tree) if node.id == reuse.reference)
        assert (reuse.expression, reuse.step) == (original.expression, original.step)
        assert not reuse.children


def test_comprehension_and_for_target(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        scale = 3
        truth = True
        values = [2, 4, 6]
        scaled = [item * scale for item in values if truth]
        for element in scaled:
            last = element
        """,
    ) as (flow, _, step):
        scaled = flow.explain("scaled", step)
        assert {node.expression for node in scaled.children} == {
            "values",
            "item",
            "scale",
        }
        assert (
            next(node for node in scaled.children if node.expression == "item").status
            == "unresolved"
        )
        last = flow.explain("last", step)
        (element,) = last.children
        assert (element.expression, element.line, _repr(element)) == (
            "element",
            5,
            "18",
        )
        assert [node.expression for node in element.children] == [
            "scaled",
            "element index",
        ]
        assert _repr(element.children[-1]) == "2"


def test_with_target_and_stdlib_call(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        from contextlib import nullcontext
        values = [3, 4]
        total = sum(values)
        with nullcontext(total) as value:
            answer = value
        """,
    ) as (flow, _, step):
        value = flow.explain("value", step)
        assert value.line == 4 and _repr(value) == "7"
        context, enter = value.children
        assert context.expression == "nullcontext(total)"
        assert enter.status == "unresolved" and _repr(enter) == "7"
        (call,) = flow.explain("total", step).children
        assert call.expression == "sum(values)" and call.status == "unresolved"
        assert "outside recorded code" in (call.reason or "")
        assert _repr(call) == "7"
        assert [node.expression for node in call.children] == ["values"]
        assert call.children[0].value is not None


def test_assignment_and_mutation_through_aliases(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        first = 3
        second = 9
        items = [first]
        alias = items
        alias.append(first)
        index = 0
        alias[index] = second
        """,
    ) as (flow, _, step):
        tree = flow.explain("items[0]", step)
        assert (tree.line, _repr(tree)) == (7, "9")
        prior, index, rhs = tree.children
        assert [node.expression for node in (prior, index, rhs)] == [
            "alias",
            "index",
            "second",
        ]
        assert prior.line == 5
        assert [node.expression for node in prior.children] == ["alias", "first"]
        assert prior.value is not None
        (snapshot,) = prior.value.objects.values()
        assert len(snapshot["items"]) == 2


def test_recursive_return_and_argument_links(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        def visit(n):
            if n:
                return visit(n - 1)
            return n
        depth = 3
        total = visit(depth)
        """,
    ) as (flow, _, step):
        nodes = _nodes(flow.explain("total", step))
        entries = [
            node
            for node in nodes
            if node.function == "visit" and node.expression == "n"
        ]
        assert len({node.frame_id for node in entries}) == 4
        assert any(node.expression == "depth" and node.line == 5 for node in nodes)
        assert all(node.status != "unresolved" for node in nodes)


def test_wrong_total_reaches_fault_three_calls_deep(tmp_path: Path) -> None:
    with _record(tmp_path, _EXAMPLES / "wrong_total.py") as (flow, _, step):
        tree = flow.explain("total", step)
        assert _repr(tree) == "48"
        (checkout,) = tree.children
        (item,) = checkout.children
        (price,) = item.children
        (faulty,) = price.children
        assert [node.function for node in (checkout, item, price)] == [
            "checkout",
            "line_item",
            "extended_price",
        ]
        assert faulty.source == "subtotal = (units - 1) * price"
        assert faulty.line == 3
        assert not any(node.status == "unresolved" for node in _nodes(tree))


def test_invoice_explanation_marks_key_steps_and_collapses_literals(
    tmp_path: Path,
) -> None:
    with _record(tmp_path, _INVOICE) as (flow, database, _):
        tree = flow.explain("units", 40)
        assert [node.expression for node in _nodes(tree) if node.kind != "input"] == [
            "units",
            "accounts",
            "Item('annual', 3, 1200)",
            "Item('monthly', 1, 500)",
            "Item('monthly', 2, 250)",
        ]
        assert any(node.expression == "accounts.values()" for node in _nodes(tree))
        assert any(node.source == "for item in items:" for node in _nodes(tree))
        constructors = [node for node in _nodes(tree) if node.status == "constructor"]
        assert len(constructors) == 3
        assert all(node.reason is None for node in constructors)
        annual = constructors[0]
        assert [node.expression for node in annual.children] == [
            "'annual'",
            "3",
            "1200",
        ]
        assert annual.literal_count == 3
        rendered = render_tree(tree)
        assert "Item('annual', 3, 1200) · 3 literals" in rendered
        assert all(f"#{node.id} step" not in rendered for node in annual.children)
        raw = json.loads(render_tree(annual, as_json=True))
        assert [node["expression"] for node in raw["children"]] == [
            "'annual'",
            "3",
            "1200",
        ]

        assignment = "units = item.quantity - 1"
        lines = _INVOICE.read_text(encoding="utf-8").splitlines()
        number = next(
            index
            for index, source in enumerate(lines, 1)
            if source.strip() == assignment
        )
        with closing(open_trace(database)) as connection:
            (before,) = connection.execute(
                "SELECT step FROM steps WHERE line_number = ? AND function_name = 'line_amount'",
                (number,),
            ).fetchone()
        computed = flow.explain("units", before + 1)
        assert (computed.source, computed.kind, _repr(computed)) == (
            assignment,
            "write",
            "2",
        )


@pytest.mark.parametrize(
    ("library", "function", "stop_line", "expression", "output", "cause"),
    [
        (
            "click",
            "get_short_help_str",
            1261,
            "text",
            "weigh  Weigh apples vs.",
            'return " ".join(words[: i + 1])',
        ),
        (
            "packaging",
            "filename",
            431,
            "filename",
            "is not consistent with package name",
            'return path.rsplit("/", 1)[-1]',
        ),
        ("dateutil", "__add__", 385, "days", "2024-12-30", "self.leapdays = -1"),
    ],
)
def test_real_demo_explains_the_root_cause(
    tmp_path: Path,
    library: str,
    function: str,
    stop_line: int,
    expression: str,
    output: str,
    cause: str,
) -> None:
    folder = _EXAMPLES / "real" / library
    package = folder / library
    database = tmp_path / f"{library}.db"
    result = subprocess.run(
        [
            _REWIND,
            "record",
            "--include",
            package,
            folder / f"demo_{library}.py",
            "-o",
            database,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert output in result.stdout
    with closing(open_trace(database)) as connection:
        assert all(
            Path(filename).is_relative_to(package)
            for (filename,) in connection.execute("SELECT DISTINCT filename FROM steps")
        )
        (step,) = connection.execute(
            """SELECT MIN(step) FROM steps
            WHERE function_name = ? AND line_number = ? AND event_type = 'LINE'""",
            (function, stop_line),
        ).fetchone()
        flow = DataFlow(connection)
        tree = flow.explain(expression, step)
        producer = next(child for child in tree.children if child.source == cause)
        assert producer.kind in {"call", "write"}
        assert producer.status is None
        assert {node.reason for node in _nodes(producer)}.isdisjoint(
            {
                "Unsupported expression: Slice",
                "The receiver is a computed value with no recorded binding",
                "The mutated object could not be linked to a unique assignment target",
            }
        )
        if library == "packaging":
            assert tree.children[0].context_only
            assert not any(
                node.expression == "_url_name(self.url)" for node in _nodes(tree)
            )
            assert {
                node.expression for node in _nodes(tree) if node.status == "unresolved"
            } <= {"NormalizedName(name)"}
            (consumer,) = connection.execute(
                "SELECT MIN(step) FROM steps WHERE function_name = '_from_dict' AND line_number = 547"
            ).fetchone()
            assert any(
                node.source == cause for node in _nodes(flow.explain("name", consumer))
            )
        if library == "dateutil":
            assert tree.children[0].context_only
            (returned,) = connection.execute(
                "SELECT MAX(step) FROM steps WHERE function_name = '__radd__' AND event_type = 'PY_RETURN'"
            ).fetchone()
            returned_tree = flow.explain("return", returned)
            assert _repr(returned_tree) == "datetime.date(2024, 12, 30)"
            assert any(node.source == cause for node in _nodes(returned_tree))


def test_constructor_links_recorded_initializer_and_its_arguments(
    tmp_path: Path,
) -> None:
    module = tmp_path / "products.py"
    module.write_text(
        "class Item:\n    def __init__(self, quantity):\n        self.quantity = quantity - 1\n",
        encoding="utf-8",
    )
    with _record(
        tmp_path,
        """
        import products
        quantity = 3
        item = products.Item(quantity)
        """,
    ) as (flow, _, step):
        (constructor,) = flow.explain("item", step).children
        assert (constructor.status, constructor.function, constructor.line) == (
            "constructor",
            "__init__",
            2,
        )
        assert Path(constructor.filename) == module
        assert constructor.reason is None
        (argument,) = constructor.children
        assert (argument.expression, argument.line, _repr(argument)) == (
            "quantity",
            2,
            "3",
        )


def test_literal_collection_keeps_raw_inputs(tmp_path: Path) -> None:
    with _record(tmp_path, "accounts = {'alpha': [1, 2], 'beta': [3, 4]}\n") as (
        flow,
        _,
        step,
    ):
        tree = flow.explain("accounts", step)
        assert tree.literal_count == 6
        assert "· 6 literals" in render_tree(tree)
        assert len(render_tree(tree).splitlines()) == 1
        (literal,) = json.loads(render_tree(tree, as_json=True))["children"]
        assert literal["expression"] == "{'alpha': [1, 2], 'beta': [3, 4]}"


def test_call_sites_distinguish_calls_on_one_line_and_excluded_bridges(
    tmp_path: Path,
) -> None:
    with _record(
        tmp_path,
        """
        def observed(x):
            return x
        first = 1
        second = 2
        total = observed(first) + observed(second)
        """,
    ) as (flow, _, step):
        left, right = flow.explain("total", step).children
        assert (left.expression, right.expression) == (
            "observed(first)",
            "observed(second)",
        )
        assert [_repr(node) for node in (left, right)] == ["1", "2"]
        assert left.frame_id != right.frame_id
    other = tmp_path / "excluded"
    other.mkdir()
    bridge = other / "bridge.py"
    bridge.write_text(
        "def invoke(callback, x):\n    return callback(x)\n", encoding="utf-8"
    )
    with _record(
        other,
        """
        from bridge import invoke
        def observed(x):
            return x
        first = 1
        total = invoke(observed, first)
        """,
        exclude=(str(bridge),),
    ) as (flow, _, step):
        (call,) = flow.explain("total", step).children
        assert call.expression == "invoke(observed, first)"
        assert call.status == "unresolved" and _repr(call) == "1"
        assert all(node.function != "observed" for node in _nodes(call))


def test_stdlib_callback_is_not_the_call_result(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        def key(value):
            return value
        values = [1]
        result = sorted(values, key=key)
        """,
    ) as (flow, _, step):
        (call,) = flow.explain("result", step).children
        assert call.status == "unresolved"
        assert call.value is not None and "object_id" in call.value.value
        assert [child.expression for child in call.children] == ["values", "key"]


def test_recorded_context_manager_and_multiline_call(tmp_path: Path) -> None:
    with _record(
        tmp_path,
        """
        class Manager:
            def __enter__(self):
                return self.amount
            def __exit__(self, *exc):
                pass
        def add(number, *, offset):
            return number + offset
        offset = 3
        manager = Manager()
        manager.amount = 4
        with manager as amount:
            total = add(
                amount,
                offset=offset,
            )
        """,
    ) as (flow, _, step):
        tree = flow.explain("total", step)
        assert _repr(tree) == "7"
        nodes = _nodes(tree)
        assert any(
            node.function == "__enter__" and _repr(node) == "4" for node in nodes
        )
        assert any(node.source == "manager.amount = 4" for node in nodes)
        assert any(node.source == "offset = 3" for node in nodes)


@pytest.mark.parametrize(
    ("script", "name"), [("wrong_total.py", "total"), ("buggy_sum.py", "limit")]
)
def test_tree_locations_and_values_match_brute_force_states(
    tmp_path: Path,
    script: str,
    name: str,
) -> None:
    with _record(tmp_path, _EXAMPLES / script) as (flow, database, last):
        states = {step: state_at(database, step) for step in range(1, last + 1)}
        examples = [
            step
            for step, state in states.items()
            if name in state["stack"][-1]["locals"]
        ]
        assert examples
        for step in examples:
            for node in _nodes(flow.explain(name, step, depth=5)):
                producer = states[node.step]["stack"][-1]
                assert (
                    producer["filename"],
                    producer["line_number"],
                    producer["frame_id"],
                    producer["function_name"],
                ) == (
                    node.filename,
                    node.line,
                    node.frame_id,
                    node.function,
                )
                assert node.source == (
                    Path(node.filename)
                    .read_text(encoding="utf-8")
                    .splitlines()[node.line - 1]
                    .strip()
                    if node.line
                    else None
                )
                if node.value is None:
                    continue
                try:
                    _, expression = parse_path(node.expression)
                except EXPRESSION_ERRORS:
                    continue
                state = states[node.observed_step]
                frame = next(
                    item
                    for item in state["stack"]
                    if item["frame_id"] == node.observed_frame
                )
                assert (
                    resolve_value(expression, frame["locals"], state["objects"])
                    == node.value.value
                )


def test_why_command_json_and_replay_jump(tmp_path: Path) -> None:
    with _record(tmp_path, "base = 4\nresult = base + 1\n") as (flow, database, step):
        tree = flow.explain("result", step)
        target = tree.children[0]
        assert (
            json.loads(render_tree(tree, as_json=True))["children"][0]["id"]
            == target.id
        )
        result = subprocess.run(
            [
                _REWIND,
                "why",
                database,
                "result",
                "--step",
                str(step),
                "--depth",
                "1",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(result.stdout)
        assert payload["line"] == 2
        assert payload["children"][0]["status"] == "depth_limit"
        replay = subprocess.run(
            [_REWIND, "replay", database],
            input=f"goto {step}\nwhy result --jump {target.id}\nq\n",
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"#{target.id} step {target.step} base" in replay.stdout
        assert f"Step {target.step} LINE" in replay.stdout
