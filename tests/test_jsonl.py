"""Tests for the LF-only JSONL decoder."""

from __future__ import annotations

import pytest

from pi_rpc_client.errors import PiProtocolError
from pi_rpc_client.transport import JsonlDecoder


def _collect(decoder: JsonlDecoder, *chunks: bytes) -> list:
    out: list = []
    for chunk in chunks:
        out.extend(decoder.feed(chunk))
    return out


def test_basic_lines():
    d = JsonlDecoder()
    objs = _collect(d, b'{"a":1}\n{"b":2}\n')
    assert objs == [{"a": 1}, {"b": 2}]


def test_split_across_chunks():
    d = JsonlDecoder()
    objs = _collect(d, b'{"a":', b'1}\n{"b', b'":2}\n')
    assert objs == [{"a": 1}, {"b": 2}]


def test_strips_trailing_cr():
    d = JsonlDecoder()
    objs = _collect(d, b'{"a":1}\r\n')
    assert objs == [{"a": 1}]


def test_does_not_split_on_unicode_separators():
    # U+2028 inside a JSON string must not be treated as a line terminator.
    payload = '{"text":"line1\u2028line2"}'.encode()
    d = JsonlDecoder()
    objs = _collect(d, payload + b"\n")
    assert objs == [{"text": "line1\u2028line2"}]


def test_skips_empty_lines():
    d = JsonlDecoder()
    objs = _collect(d, b"\n\n", b'{"a":1}\n')
    assert objs == [{"a": 1}]


def test_drops_invalid_json_but_continues():
    d = JsonlDecoder()
    # invalid line should be skipped silently (logged as warning)
    objs = _collect(d, b"not json\n", b'{"a":1}\n')
    assert objs == [{"a": 1}]


def test_oversize_line_raises():
    d = JsonlDecoder(max_line_bytes=128)
    with pytest.raises(PiProtocolError):
        _collect(d, b"x" * 200)


def test_line_at_exact_limit_ok():
    d = JsonlDecoder(max_line_bytes=64)
    payload = b'{"k":"' + b"a" * 50 + b'"}\n'
    assert len(payload) - 1 <= 64
    objs = _collect(d, payload)
    assert objs[0]["k"] == "a" * 50
