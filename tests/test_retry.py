"""Tests for the built-in error classifier."""

from __future__ import annotations

import pytest

from pi_rpc_client import PiAgentError, classify_agent_error


def _err(reason: str, text: str = "") -> PiAgentError:
    return PiAgentError(text, reason=reason, raw={"type": "message_end"})


CASES = [
    # (reason, text, expected, why)
    ("error", "529 overloaded_error: Overloaded", "retry", "overload -> retry"),
    ("error", "429 rate_limit_error: Too many requests", "retry", "rate limit -> retry"),
    ("error", "503 Service Unavailable", "retry", "503 -> retry"),
    ("error", "500 Internal Server Error", "retry", "500 -> retry"),
    ("error", "Request timed out (ETIMEDOUT)", "retry", "timeout -> retry"),
    ("error", "connection reset by peer", "retry", "econnreset -> retry"),
    ("error", "Connection error.", "retry", "network connection error -> retry"),
    ("error", "terminated", "retry", "request terminated -> retry"),
    ("error", "Connection refused", "retry", "connection refused -> retry"),
    ("error", "fetch failed: ECONNREFUSED", "retry", "fetch failed -> retry"),
    ("error", "Connection lost", "retry", "connection lost -> retry"),
    ("error", "websocket closed", "retry", "websocket -> retry"),
    ("error", "upstream connect error", "retry", "upstream -> retry"),
    ("error", "retry delay exceeded", "retry", "retry delay -> retry"),
    ("error", "Monthly usage limit reached", "fatal", "usage limit -> fatal"),
    ("error", "insufficient_quota", "fatal", "quota -> fatal"),
    (
        "error",
        '401 {"error":{"message":"Authentication Error, Client is not connected to query engine, you must call connect() before attempting to query data.", "type":"auth_error","code":"401"}}',
        "retry",
        "not connected to query engine overrides 401/auth fatal",
    ),
    (
        "error",
        '503 {"error":{"code":"model_not_found","message":"","type":"new_api_error"}}',
        "fatal",
        "model_not_found wins over the 503 wrapper",
    ),
    ("error", "401 authentication_error: invalid api key", "fatal", "auth -> fatal"),
    ("error", "400 invalid_request_error: bad prompt", "fatal", "invalid request -> fatal"),
    ("error", "model not found: claude-xxx", "fatal", "not_found keyword"),
    ("error", "403 forbidden", "fatal", "403 -> fatal"),
    ("aborted", "", "abort", "user abort -> stop, not retry"),
    ("error", "something totally unexpected", "fatal", "unknown -> conservative fatal"),
]


@pytest.mark.parametrize(("reason", "text", "expected", "_why"), CASES)
def test_classify(reason: str, text: str, expected: str, _why: str) -> None:
    assert classify_agent_error(_err(reason, text)) == expected


def test_empty_text_error_is_fatal() -> None:
    assert classify_agent_error(_err("error", "")) == "fatal"
