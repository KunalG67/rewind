import json
import sqlite3
from collections.abc import Mapping

_ENCODER = json.JSONEncoder(separators=(",", ":"))


def encode(value: object) -> str:
    """Serialize recorded data without extra whitespace."""
    return _ENCODER.encode(value)


class ValueCatalog:
    """Deduplicate recorded representations across all payloads in a trace."""

    def __init__(self) -> None:
        self._ids: dict[tuple[str, str], int] = {}
        self._pending: list[tuple[int, str, str]] = []

    def intern(self, kind: str, representation: str) -> int:
        """Assign one ID per recorded type and representation."""
        key = kind, representation
        if (value_id := self._ids.get(key)) is None:
            value_id = len(self._ids) + 1
            self._ids[key] = value_id
            self._pending.append((value_id, kind, representation))
        return value_id

    def payload(self, value: object) -> str:
        """Encode a structured payload with references to interned values."""
        return encode(self._pack(value))

    def reference(self, value: Mapping[str, object]) -> int:
        """Intern a primitive captured representation."""
        kind, representation = value["type"], value["repr"]
        assert isinstance(kind, str) and isinstance(representation, str)
        return self.intern(kind, representation)

    def _pack(self, value: object) -> object:
        if isinstance(value, dict):
            if isinstance(kind := value.get("type"), str) and isinstance(
                representation := value.get("repr"), str
            ):
                return {"$": self.intern(kind, representation)}
            return {key: self._pack(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._pack(item) for item in value]
        return value

    def flush(self, connection: sqlite3.Connection) -> None:
        """Insert newly interned representations in the current transaction."""
        connection.executemany(
            "INSERT INTO trace_values VALUES (?, ?, ?)", self._pending
        )

    def clear(self) -> None:
        """Release the committed batch."""
        self._pending.clear()


class ValueReader:
    """Expand interned representations in new or legacy trace payloads."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._cursor = connection.cursor()
        self._cursor.row_factory = None
        self._values: dict[int, dict[str, str]] = {}

    def load(self, payload: str) -> object:
        """Decode a payload and resolve any representation references."""
        value: object = json.loads(payload)
        return self._expand(value) if '"$":' in payload else value

    def _expand(self, value: object) -> object:
        if isinstance(value, dict):
            if len(value) == 1 and isinstance(value_id := value.get("$"), int):
                if value_id not in self._values:
                    row = self._cursor.execute(
                        "SELECT type, representation FROM trace_values WHERE id = ?",
                        (value_id,),
                    ).fetchone()
                    self._values[value_id] = {"type": row[0], "repr": row[1]}
                return self._values[value_id].copy()
            for key, item in value.items():
                value[key] = self._expand(item)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                value[index] = self._expand(item)
        return value
