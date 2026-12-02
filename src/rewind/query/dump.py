from contextlib import closing
from pathlib import Path

from rewind.storage.state import open_trace
from rewind.storage.values import ValueReader, encode


def dump_steps(database: Path, limit: int | None, function: str | None) -> None:
    """Print matching steps in execution order."""
    sql = """
        SELECT step, event_type, filename, line_number, function_name, call_depth,
            frame_id, locals_delta_json, object_delta_json
        FROM steps
    """
    parameters: list[str | int] = []
    if function is not None:
        sql += " WHERE function_name = ?"
        parameters.append(function)
    sql += " ORDER BY step"
    if limit is not None:
        sql += " LIMIT ?"
        parameters.append(min(limit, 2**63 - 1))

    with closing(open_trace(database)) as connection:
        values = ValueReader(connection)
        rows = connection.execute(sql, parameters)
        print(
            " STEP  EVENT      DEPTH  FRAME  FUNCTION | SOURCE | LOCAL CHANGES | OBJECT CHANGES"
        )
        for (
            step,
            event,
            filename,
            line,
            name,
            depth,
            frame_id,
            locals_,
            objects,
        ) in rows:
            if locals_ is not None and '"$":' in locals_:
                locals_ = encode(values.load(locals_))
            if objects is not None and '"$":' in objects:
                objects = encode(values.load(objects))
            print(
                f"{step:5}  {event:9}  {depth:5}  {frame_id:5}  {name} | {filename}:{line}"
                f" | {locals_ or '-'} | {objects or '-'}"
            )
