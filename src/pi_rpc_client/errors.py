"""Exception types for pi-rpc-client."""

from __future__ import annotations


class PiError(Exception):
    """Base class for all pi-rpc-client errors."""


class PiAgentError(PiError):
    """The agent did not complete a run successfully.

    Raised by ``ask`` / ``stream`` / ``run`` / ``ask_skill`` / ``run_skill``
    when the model fails (timeout, rate limit, 5xx, overloaded, ...) or when
    the run is aborted. Inspect ``.reason`` to decide what to do:

    - ``reason == "error"``  — the model failed. Retryable depending on
      ``.text`` (pi's raw error message, e.g. ``"529 overloaded_error: ..."``
      or ``"503 ...model_not_found..."``). Transient codes (429/500/502/503/
      529/overloaded/rate_limit/timeout) are typically retryable; auth /
      invalid-request errors are not.
    - ``reason == "aborted"`` — the run was interrupted (e.g. via ``abort()``).
      Usually you just stop, not retry.

    ``.raw`` holds the original RPC event dict for advanced inspection.

    ``.attempts`` is how many times the operation was tried (1 = failed on the
    first try with no retry; equals ``max_attempts`` when auto-retry ran out).
    Use it to tell "retried to exhaustion" (``attempts == max_attempts`` and
    ``reason == "error"``) apart from "fatal, not retried" (``attempts == 1``).
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str = "error",
        raw: dict | None = None,
        attempts: int = 1,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.text = message
        self.raw = raw
        self.attempts = attempts


class PiProcessError(PiError):
    """The pi subprocess failed to start, exited unexpectedly, or stdin is unwritable."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int | None = None,
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.stderr = stderr


class PiTimeout(PiError):
    """Timed out waiting for a response or for the agent to finish."""

    def __init__(self, message: str, *, command: str | None = None, attempts: int = 1) -> None:
        super().__init__(message)
        self.command = command
        self.attempts = attempts


class PiCommandError(PiError):
    """The agent returned ``success: false`` for an RPC command."""

    def __init__(self, command: str, error_message: str, response: dict) -> None:
        super().__init__(f"{command}: {error_message}")
        self.command = command
        self.error_message = error_message
        self.response = response


class PiProtocolError(PiError):
    """Malformed JSON, oversized line, or otherwise unparseable RPC traffic."""
