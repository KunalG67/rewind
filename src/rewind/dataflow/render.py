import json
from collections.abc import Iterator
from dataclasses import asdict, fields

from rewind.dataflow.engine import Explanation


def walk_tree(
    tree: Explanation, *, collapse_literals: bool = False
) -> Iterator[tuple[int, Explanation]]:
    """Yield nodes and indentation in display order."""
    pending = [(0, tree)]
    while pending:
        depth, node = pending.pop()
        yield depth, node
        if not collapse_literals or not node.literal_count:
            pending.extend((depth + 1, child) for child in reversed(node.children))


def render_tree(tree: Explanation, *, as_json: bool = False) -> str:
    """Render an explanation with numbered nodes or as JSON."""
    if as_json:
        parts: list[str] = []
        pending: list[Explanation | str] = [tree]
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                parts.append(item)
                continue
            data = {
                key.name: getattr(item, key.name)
                for key in fields(Explanation)
                if key.name not in {"children", "value", "literal_size", "context_only"}
            }
            if item.context_only:
                data["context_only"] = True
            data["value"] = None if item.value is None else asdict(item.value)
            data["literal_count"] = item.literal_count
            parts.append(json.dumps(data)[:-1] + ', "children": [')
            pending.append("]}")
            for index, child in enumerate(reversed(item.children)):
                if index:
                    pending.append(", ")
                pending.append(child)
        return "".join(parts)

    lines = []
    for depth, node in walk_tree(tree, collapse_literals=True):
        text = f"#{node.id} step {node.step} {node.expression}"
        if node.value is not None:
            value = node.value.value
            if "repr" in value:
                text += f" = {value.get('repr')}"
            else:
                object_id = value["object_id"]
                text += f" = #{object_id} {json.dumps(node.value.objects[object_id], ensure_ascii=True)}"
        if count := node.literal_count:
            text += f" · {count} {'literal' if count == 1 else 'literals'}"
        text += f" | {node.filename}:{node.line} {node.function} frame {node.frame_id}"
        if node.source is not None:
            text += f" | {node.source}"
        if node.status is not None:
            text += f" [{node.status}]"
        if node.reason is not None:
            text += f" {node.reason}"
        if node.reference is not None:
            text += f" (see #{node.reference})"
        lines.append("  " * depth + text)
    return "\n".join(lines)
