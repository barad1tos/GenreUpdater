"""UTF-8 JSON helpers for the library snapshot cache."""

from __future__ import annotations

import json
from math import isfinite
from typing import Any, Never


def dumps_json(data: Any, *, indent: bool = False) -> bytes:
    """Serialize JSON data as UTF-8 using compact or two-space formatting."""
    return json.dumps(
        data,
        ensure_ascii=False,
        allow_nan=False,
        indent=2 if indent else None,
        separators=None if indent else (",", ":"),
    ).encode()


def loads_json(data: bytes) -> Any:
    """Deserialize UTF-8 JSON or raise ValueError for unreadable caches."""
    try:
        return json.loads(data.decode(), parse_constant=_reject_constant, parse_float=_parse_finite_float)
    except RecursionError as cause:
        message = "Snapshot JSON exceeds the parser nesting limit"
        raise ValueError(message) from cause


def loads_json_object(data: bytes) -> dict[str, Any]:
    """Deserialize a cache record or raise TypeError for a non-object root."""
    payload = loads_json(data)
    if not isinstance(payload, dict):
        message = f"Expected a JSON object, got {type(payload).__name__}"
        raise TypeError(message)
    return payload


def _reject_constant(constant: str) -> Never:
    message = f"Invalid JSON constant: {constant}"
    raise ValueError(message)


def _parse_finite_float(number: str) -> float:
    value = float(number)
    if not isfinite(value):
        message = "JSON number must be finite"
        raise ValueError(message)
    return value
