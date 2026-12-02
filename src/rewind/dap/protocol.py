import json
from typing import BinaryIO

_MAX_MESSAGE = 16 * 1024 * 1024


def read_message(stream: BinaryIO) -> object:
    """Read one Content-Length-framed JSON message."""
    header = stream.readline(8193)
    if not header:
        raise EOFError
    length = None
    for _ in range(32):
        if not header or len(header) > 8192:
            raise EOFError("Invalid DAP header")
        if header in (b"\r\n", b"\n"):
            break
        name, separator, value = header.partition(b":")
        if not separator:
            raise EOFError("Invalid DAP header")
        if name.lower() == b"content-length":
            value = value.strip()
            if length is not None or not value.isdigit() or len(value) > 8:
                raise EOFError("Invalid DAP Content-Length")
            length = int(value)
        header = stream.readline(8193)
    else:
        raise EOFError("Too many DAP headers")
    if length is None or not 0 < length <= _MAX_MESSAGE:
        raise EOFError("Missing or out-of-range DAP Content-Length")
    body = stream.read(length)
    if len(body) != length:
        raise EOFError("Incomplete DAP message")
    message: object = json.loads(body.decode("utf-8"))
    return message


def write_message(stream: BinaryIO, message: dict[str, object]) -> None:
    """Write a UTF-8 JSON message with a byte count."""
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    stream.flush()
