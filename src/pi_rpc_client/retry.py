"""Retry classification for :class:`~pi_rpc_client.errors.PiAgentError`.

``classify_agent_error`` decides whether a failed run should be retried,
aborted, or treated as fatal — based on ``.reason`` and ``.text`` (pi's raw
error message). It is the default policy used by :meth:`PiAgent.ask` /
:meth:`PiAgent.ask_skill` when ``max_attempts > 1``, and is available as a
public utility for callers wrapping streaming methods
(:meth:`PiAgent.run` / :meth:`PiAgent.stream` / :meth:`PiAgent.run_skill`)
that cannot auto-retry.
"""

from __future__ import annotations

import re
from typing import Literal

from .errors import PiAgentError

Decision = Literal["retry", "abort", "fatal"]

# Transient overrides: checked BEFORE fatal keywords. Some transient errors
# contain fatal keywords (e.g. "Authentication Error" in a "not connected to
# query engine" message). These overrides take precedence and classify as retry.
_TRANSIENT_OVERRIDES = (
    "not connected to query engine",
    "must call connect",
    "client is not connected",
)

# Fatal conditions are checked FIRST (after overrides). This matters: pi
# sometimes wraps a fatal provider error (e.g. model_not_found) inside a 5xx
# transport status, so the text can contain both "503" and "model_not_found".
# We must not let the 503 trick us into retrying a fatal error.
#
# Synced with pi's _isNonRetryableProviderLimitError + non-retryable errors.
_FATAL_KEYWORDS = (
    "model_not_found",
    "not_found",
    "authentication_error",
    "authentication",
    "permission",
    "forbidden",
    "unauthorized",
    "invalid_api_key",
    "invalid_request",
    "invalid_request_error",
    "does not exist",
    # provider billing / quota limits (pi: _isNonRetryableProviderLimitError)
    "usage limit",
    "available balance",
    "insufficient_quota",
    "out of budget",
    "quota exceeded",
    "billing",
)

# Retryable conditions (transient). Checked after fatal keywords and the
# leading HTTP status.
#
# Synced with pi's _isRetryableError regex.
_RETRY_KEYWORDS = (
    "overloaded",
    "rate_limit",
    "rate limit",
    "too many requests",
    "service_unavailable",
    "service unavailable",
    "server error",
    "internal server error",
    "internal_error",
    "bad gateway",
    "timeout",
    "timed out",
    "etimedout",
    "econnreset",
    "econnrefused",
    "epipe",
    "connection reset",
    "connection error",
    "connection refused",
    "connection lost",
    "network error",
    "network reset",
    "socket closed",
    "socket hang up",
    "fetch failed",
    "upstream",
    "reset before headers",
    "ended without",
    "stream ended",
    "http2",
    "websocket",
    "other side closed",
    "terminated",
    "retry delay",
)

# Leading 3-digit HTTP status (pi's errorMessage usually starts with it).
_LEADING_STATUS = re.compile(r"\s*(\d{3})")
_FATAL_STATUSES = {"400", "401", "403", "404", "405", "422"}
_RETRY_STATUSES = {"429", "500", "502", "503", "504", "529"}


def classify_agent_error(e: PiAgentError) -> Decision:
    """Classify a :class:`PiAgentError` into a retry decision.

    - ``reason == "aborted"``         -> ``"abort"``  (interrupted; don't retry)
    - fatal keyword/status in text    -> ``"fatal"``  (auth / invalid / not-found)
    - retryable keyword/status        -> ``"retry"``  (overload / rate-limit / 5xx / timeout)
    - anything else                   -> ``"fatal"``  (conservative: don't loop on unknowns)

    Fatal keywords are checked before retryable ones so that e.g.
    ``"503 {... model_not_found ...}"`` is classified ``"fatal"`` rather than
    retried as a 503.
    """
    if e.reason == "aborted":
        return "abort"

    text = (e.text or "").lower()

    # Transient overrides: take precedence over fatal keywords.
    if any(k in text for k in _TRANSIENT_OVERRIDES):
        return "retry"

    if any(k in text for k in _FATAL_KEYWORDS):
        return "fatal"

    m = _LEADING_STATUS.match(text)
    if m:
        code = m.group(1)
        if code in _FATAL_STATUSES:
            return "fatal"
        if code in _RETRY_STATUSES:
            return "retry"

    if any(k in text for k in _RETRY_KEYWORDS):
        return "retry"

    return "fatal"
