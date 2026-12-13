"""Exercise the JSON format used by the library snapshot cache."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from services.cache.json_utils import dumps_json, loads_json


class TestRoundTrip:
    @pytest.mark.parametrize(
        "data",
        [
            {"key": "value", "number": 42},
            [1, 2, 3],
            "plain string",
            None,
            True,
            1.25,
        ],
        ids=["dict", "list", "string", "null", "bool", "float"],
    )
    def test_dumps_then_loads_preserves_data(self, data: Any) -> None:
        raw = dumps_json(data)
        assert isinstance(raw, bytes)
        assert loads_json(raw) == data

    def test_unicode_preserved(self) -> None:
        data = {"name": "Кирилиця", "emoji": "🎵"}
        assert loads_json(dumps_json(data)) == data


class TestDumpsJson:
    def test_returns_bytes(self) -> None:
        assert isinstance(dumps_json({"a": 1}), bytes)

    def test_indent_produces_newlines(self) -> None:
        raw = dumps_json({"a": 1}, indent=True)
        assert b"\n" in raw

    def test_no_indent_compact(self) -> None:
        raw = dumps_json({"a": 1})
        # Compact output should not have leading newlines (may have none or one)
        assert b"\n  " not in raw


class TestSnapshotFormat:
    def test_reads_existing_snapshot_bytes(self) -> None:
        raw = '[{"id":"A1B2","name":"Пісня","year":"2024","prerelease":false}]'.encode()
        assert loads_json(raw) == [{"id": "A1B2", "name": "Пісня", "year": "2024", "prerelease": False}]

    def test_writes_compact_utf8(self) -> None:
        assert dumps_json({"artist": "Гурт"}) == '{"artist":"Гурт"}'.encode()

    @pytest.mark.parametrize("constant", [b"NaN", b"Infinity", b"-Infinity"])
    def test_rejects_non_json_constants(self, constant: bytes) -> None:
        with pytest.raises(ValueError):
            loads_json(b'{"year":' + constant + b"}")

    @pytest.mark.parametrize("number", [b"1e309", b"-1e309"])
    def test_rejects_float_overflow(self, number: bytes) -> None:
        with pytest.raises(ValueError, match="finite"):
            loads_json(number)

    def test_nonfinite_value_cannot_be_written_as_invalid_json(self) -> None:
        with pytest.raises(ValueError):
            dumps_json({"value": float("nan")})

    def test_decoder_nesting_failure_is_a_value_error(self) -> None:
        with patch("services.cache.json_utils.json.loads", side_effect=RecursionError), pytest.raises(ValueError, match="nesting limit"):
            loads_json(b"[]")
