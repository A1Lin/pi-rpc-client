"""High-level PiAgent client.

Wraps the pi RPC subprocess in an ergonomic synchronous API:

    with PiAgent(model="anthropic/claude-sonnet-4") as pi:
        print(pi.ask("hello"))
"""

from __future__ import annotations

import itertools
import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from .errors import PiAgentError, PiCommandError, PiError, PiProcessError, PiTimeout
from .log import configure
from .retry import _LEADING_STATUS, classify_agent_error
from .transport import AgentTransport, is_eof

log = logging.getLogger(__name__)

T = TypeVar("T")

# Sentinel distinguishing "use the constructor default" from an explicit
# ``timeout=None`` (which means: no idle timeout, block until the run ends).
_UNSET: Any = object()

# Default timeout for direct command responses (bash / get_state / ...).
# Generous because some commands (e.g. a long bash) can run for minutes.
_DEFAULT_COMMAND_TIMEOUT = 600.0

EventKind = Literal["text", "thinking", "tool_call", "tool_result", "done"]


@dataclass
class Event:
    """Flattened event emitted by :meth:`PiAgent.run`."""

    kind: EventKind
    text: str = ""
    tool: str = ""
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class BashOutcome:
    """Result of :meth:`PiAgent.bash` (mirrors pi's BashResult)."""

    output: str
    exit_code: int
    cancelled: bool
    truncated: bool
    full_output_path: str | None = None


# ---- internal helpers -------------------------------------------------------


def _content_to_text(content: Any) -> str:
    """Flatten pi tool result / message content arrays to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    out.append(str(block.get("text", "")))
                elif block.get("type") == "image":
                    out.append("[image]")
        return "".join(out)
    return ""


def _summarize_command(command: dict[str, Any]) -> str:
    """Short, safe summary of a command for DEBUG logs (no full prompt body)."""
    t = command.get("type")
    if t == "prompt":
        msg = command.get("message", "")
        return f"prompt({len(msg)} chars)"
    if t == "bash":
        return f"bash: {str(command.get('command', ''))[:80]!r}"
    if t in ("set_model",):
        return f"provider={command.get('provider')} model={command.get('modelId')}"
    if t == "set_thinking_level":
        return f"level={command.get('level')}"
    if t == "switch_session":
        return f"sessionPath={command.get('sessionPath')}"
    # generic: show top-level keys (excluding type/id) without values
    keys = [k for k in command if k not in ("type", "id")]
    return f"fields={keys}" if keys else ""


def _trunc(s: str, limit: int = 200) -> str:
    return s if len(s) <= limit else s[:limit] + "..."


def _describe_error(e: PiError) -> str:
    """Short one-line description of an error for retry logs."""
    if isinstance(e, PiAgentError):
        return _trunc(e.text or e.reason)
    return _trunc(str(e))


def _auto_retry_event(msg: dict[str, Any]) -> str | None:
    """Classify an auto_retry event: 'start' / 'success' / 'fail' / None."""
    t = msg.get("type")
    if t == "auto_retry_start":
        return "start"
    if t == "auto_retry_end":
        return "success" if msg.get("success") else "fail"
    return None


# ---- main client ------------------------------------------------------------


class PiAgent:
    """Friendly wrapper around the pi coding agent in RPC mode.

    Concurrency contract: a PiAgent is driven by a single caller thread.
    The public methods (ask/run/bash/abort/...) must not be invoked
    concurrently from multiple threads — stdin writes are not serialized.
    ``abort()`` should be issued from the same thread that drives the run
    (or after the run has returned).
    """

    def __init__(
        self,
        *,
        cli: str = "pi",
        model: str | None = None,
        provider: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        no_session: bool = False,
        session_dir: str | None = None,
        name: str | None = None,
        trust: Literal["ask", "always", "never"] = "ask",
        extra_args: Sequence[str] = (),
        timeout: float = 120.0,
        max_attempts: int = 1,
        retry_delay: float = 2.0,
        log_level: str | int | None = None,
        log_file: bool | str | None = None,
    ) -> None:
        self._cli = cli
        self._model = model
        self._provider = provider
        self._cwd = cwd
        self._env = dict(env) if env else None
        self._no_session = no_session
        self._session_dir = session_dir
        self._name = name
        self._trust = trust
        self._extra_args = list(extra_args)
        self._default_timeout = timeout
        self._max_attempts = max(1, int(max_attempts))
        self._retry_delay = max(0.0, float(retry_delay))
        self._log_level = log_level
        self._log_file = log_file

        self._transport: AgentTransport | None = None
        self._req_counter = itertools.count(1)

        # Pending RPC responses keyed by request id.
        self._pending: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()

        # At most one run() is active at a time; pi is single-turn serial,
        # so there is no point supporting concurrent runs. The dispatcher
        # drops agent events into this mailbox for the active run to consume.
        self._current_sink: queue.Queue[dict[str, Any] | None] | None = None
        self._sink_lock = threading.Lock()

        self._dispatch_thread: threading.Thread | None = None
        self._closed = False
        self._exit_error: PiProcessError | None = None
        self._session_id: str | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _build_argv(self) -> list[str]:
        """Build the pi CLI argv from constructor options."""
        argv: list[str] = [self._cli, "--mode", "rpc"]
        if self._provider:
            argv += ["--provider", self._provider]
        if self._model:
            argv += ["--model", self._model]
        if self._no_session:
            argv += ["--no-session"]
        if self._session_dir:
            argv += ["--session-dir", self._session_dir]
        if self._name:
            argv += ["--name", self._name]
        # Project trust override (pi 0.80+). On older pi these flags are
        # rejected with "Unknown option"; ``"ask"`` sends nothing and lets
        # pi's global setting / prompt decide.
        if self._trust == "always":
            argv.append("--approve")
        elif self._trust == "never":
            argv.append("--no-approve")
        argv += list(self._extra_args)
        return argv

    def start(self) -> None:
        if self._transport is not None:
            return

        level = self._log_level or "INFO"
        log_enabled = self._log_level is not None or bool(self._log_file)
        if log_enabled:
            # Startup phase: stderr only. Once the file is set up (after
            # session_id is known for log_file=True), switch to file-only.
            configure(level, stream=True, file=None)

        argv = self._build_argv()

        self._transport = AgentTransport(argv, cwd=self._cwd, env=self._env)
        try:
            self._transport.start()
        except PiProcessError:
            self._transport = None
            raise

        self._dispatch_thread = threading.Thread(
            target=self._dispatch_loop, name="pi-rpc-dispatch", daemon=True
        )
        self._dispatch_thread.start()

        self._refresh_session_id()

        # Switch to file-only: stderr stops, all subsequent logs go to the file.
        if log_enabled and self._log_file:
            if self._log_file is True:
                # Auto-name: pi-<session_id>.log under the agent's cwd.
                sid = self._session_id or "unknown"
                filename = f"pi-{sid}.log"
                basedir = os.path.abspath(self._cwd or os.getcwd())
                path = os.path.join(basedir, filename)
            else:
                path = str(self._log_file)
            self._log_file = path
            log.info("log file: %s", path)
            configure(level, stream=False, file=path)

        log.info(
            "pi started: cli=%s model=%s provider=%s cwd=%s trust=%s",
            self._cli, self._model, self._provider, self._cwd, self._trust,
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        # Best-effort: tell the agent to abort any in-flight work.
        if self._transport is not None and self._transport.returncode is None:
            with suppress(Exception):
                self._transport.write({"type": "abort"})

        if self._transport is not None:
            rc = self._transport.stop(timeout=1.5)
            log.info("pi stopped: exit_code=%s", rc)

        # Unblock any pending readers.
        self._fail_all(PiProcessError("pi agent closed"))

        if self._dispatch_thread and self._dispatch_thread.is_alive():
            self._dispatch_thread.join(timeout=1.0)

    def __enter__(self) -> PiAgent:
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # High-level conversation API
    # ------------------------------------------------------------------

    def ask(self, message: str, *, timeout: float | None = _UNSET) -> str:
        """Send a prompt, block until the agent finishes, return concatenated text.

        Auto-retries transient failures when ``max_attempts > 1`` (constructor).
        ``timeout`` is a per-event idle timeout (seconds with no event → give up);
        pass ``timeout=None`` to disable it for long, non-streaming reasoning steps.
        Raises :class:`PiAgentError` on fatal error, abort, or after retries are
        exhausted; inspect ``.reason`` (``"error"`` / ``"aborted"``) and
        ``.text`` to decide what to do.
        """
        return self._retry(lambda: self._ask_once(message, timeout=timeout))

    def _ask_once(self, message: str, *, timeout: float | None = _UNSET) -> str:
        """Single attempt: collect assistant text from one run."""
        chunks: list[str] = []
        for ev in self.run(message, timeout=timeout):
            if ev.kind == "text":
                chunks.append(ev.text)
            elif ev.kind == "done":
                break
        return "".join(chunks)

    # ------------------------------------------------------------------
    # Retry policy (applied to ask/ask_skill; usable manually for run/stream/run_skill)
    # ------------------------------------------------------------------

    def should_retry(self, e: PiError) -> bool:
        """Return True if ``e`` is a transient, retryable failure.

        - :class:`PiTimeout` → retry by default (a stall; the run's idle
          timeout fired or pi didn't auto-retry).
        - :class:`PiAgentError` → the built-in
          :func:`~pi_rpc_client.retry.classify_agent_error`
          (True iff the decision is ``"retry"``).
        """
        if isinstance(e, PiTimeout):
            return True
        return classify_agent_error(e) == "retry"

    def _retry(self, fn: Callable[[], T]) -> T:
        """Call ``fn`` with retries on transient :class:`PiAgentError` / :class:`PiTimeout`.

        Fatal errors and aborts re-raise immediately. Only ``ask``/``ask_skill``
        go through this; generators (run/stream/run_skill) do not, because a
        half-consumed event stream cannot be cleanly restarted.
        """
        if self._max_attempts <= 1:
            return fn()
        last: PiError | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                return fn()
            except (PiAgentError, PiTimeout) as e:
                last = e
                e.attempts = attempt
                giving_up = attempt >= self._max_attempts or not self.should_retry(e)
                if giving_up:
                    log.warning(
                        "giving up after attempt %d/%d: %s",
                        attempt, self._max_attempts, _describe_error(e),
                    )
                    raise
                log.info(
                    "attempt %d/%d failed (%s); retrying in %.2fs",
                    attempt, self._max_attempts, _describe_error(e), self._retry_delay,
                )
                time.sleep(self._retry_delay)
        # Unreachable: the loop either returns or re-raises.
        assert last is not None
        raise last

    def stream(self, message: str, *, timeout: float | None = _UNSET) -> Iterator[str]:
        """Yield text deltas as the agent generates them.

        Raises :class:`PiAgentError` on model error or abort (see :meth:`ask`).

        .. note::
            ``stream`` does not auto-retry: events already yielded to the
            caller cannot be taken back, so a mid-stream retry would duplicate
            output. Wrap your consumption loop with :meth:`should_retry` and
            re-invoke on retryable failures.
        """
        for ev in self.run(message, timeout=timeout):
            if ev.kind == "text":
                yield ev.text
            elif ev.kind == "done":
                return

    def run(
        self,
        message: str,
        *,
        timeout: float | None = _UNSET,
    ) -> Iterator[Event]:
        """Send a prompt and yield structured :class:`Event` objects until ``agent_end``.

        ``timeout`` (seconds) is a per-event idle timeout; ``None`` disables it
        (block until the run ends — for long, non-streaming reasoning).
        """
        self._require_started()
        resolved = self._default_timeout if timeout is _UNSET else timeout
        sink: queue.Queue[dict[str, Any] | None] = queue.Queue()
        with self._sink_lock:
            if self._current_sink is not None:
                raise PiError(
                    "a run is already in progress; call abort() or wait for it to finish"
                )
            self._current_sink = sink
        try:
            cmd: dict[str, Any] = {"type": "prompt", "message": message}
            self._send_and_wait(cmd, timeout=resolved)
            yield from self._consume_sink(sink, timeout=resolved)
        finally:
            with self._sink_lock:
                if self._current_sink is sink:
                    self._current_sink = None

    # ------------------------------------------------------------------
    # Skills
    # ------------------------------------------------------------------

    def run_skill(
        self,
        name: str,
        args: str | None = None,
        *,
        timeout: float | None = _UNSET,
    ) -> Iterator[Event]:
        """Invoke a skill via ``/skill:<name> [args]`` and yield structured events.

        Same shape as :meth:`run`. The skill is expanded by pi before the
        LLM turn; arguments are appended to the skill content as ``User: <args>``.
        """
        message = f"/skill:{name}"
        if args:
            message = f"{message} {args}"
        yield from self.run(message, timeout=timeout)

    def ask_skill(
        self,
        name: str,
        args: str | None = None,
        *,
        timeout: float | None = _UNSET,
    ) -> str:
        """Invoke a skill and return the concatenated assistant text."""
        message = f"/skill:{name}"
        if args:
            message = f"{message} {args}"
        return self.ask(message, timeout=timeout)

    # ------------------------------------------------------------------
    # Driving primitives
    # ------------------------------------------------------------------

    def abort(self) -> None:
        """Abort the current agent operation."""
        self._send_and_wait({"type": "abort"})

    def bash(self, command: str, *, timeout: float | None = None) -> BashOutcome:
        """Run a bash command via the agent. Output is added to context for next prompt."""
        resp = self._send_and_wait({"type": "bash", "command": command}, timeout=timeout)
        data = resp.get("data") or {}
        return BashOutcome(
            output=data.get("output", ""),
            exit_code=data.get("exitCode", 0),
            cancelled=bool(data.get("cancelled", False)),
            truncated=bool(data.get("truncated", False)),
            full_output_path=data.get("fullOutputPath"),
        )

    def new_session(self, *, parent_session: str | None = None) -> bool:
        """Start a fresh session. Returns False if cancelled by an extension.

        On success, refreshes :attr:`session_id`.
        """
        cmd: dict[str, Any] = {"type": "new_session"}
        if parent_session:
            cmd["parentSession"] = parent_session
        resp = self._send_and_wait(cmd)
        cancelled = bool((resp.get("data") or {}).get("cancelled", False))
        if not cancelled:
            self._refresh_session_id()
        return not cancelled

    @property
    def session_id(self) -> str | None:
        """Current session id, fetched on :meth:`start` and after :meth:`new_session`.

        ``None`` if not started or the initial fetch failed (call
        :meth:`get_state`["sessionId"] to retry manually).
        """
        return self._session_id

    @property
    def log_file(self) -> str | None:
        """Resolved log file path.

        ``None`` if no file logging. After :meth:`start`, ``log_file=True`` is
        resolved to ``<cwd>/pi-<session_id>.log``; a string path is kept as-is.
        """
        return self._log_file if isinstance(self._log_file, str) else None

    def _refresh_session_id(self) -> None:
        """Best-effort fetch of the current session id from ``get_state``."""
        try:
            self._session_id = self.get_state().get("sessionId")
        except PiError as e:
            log.warning("could not fetch session id: %s", e)
            self._session_id = None
        else:
            log.info("session id=%s", self._session_id)

    def get_state(self) -> dict[str, Any]:
        return (self._send_and_wait({"type": "get_state"}).get("data") or {})

    def get_messages(self) -> list[dict[str, Any]]:
        data = self._send_and_wait({"type": "get_messages"}).get("data") or {}
        return data.get("messages", [])

    def get_session_stats(self) -> dict[str, Any]:
        return (self._send_and_wait({"type": "get_session_stats"}).get("data") or {})

    def get_token_usage(self) -> dict[str, Any]:
        """Cumulative token usage and cost for the current session.

        Returns a dict with:
        - ``tokens``: ``{input, output, cacheRead, cacheWrite, total}``
        - ``cost``: float (USD)
        - ``contextUsage``: ``{tokens, contextWindow, percent}``
        """
        stats = self.get_session_stats()
        return {
            "tokens": stats.get("tokens") or {},
            "cost": stats.get("cost"),
            "contextUsage": stats.get("contextUsage"),
        }


    def set_model(self, provider: str, model_id: str) -> dict[str, Any]:
        resp = self._send_and_wait(
            {"type": "set_model", "provider": provider, "modelId": model_id}
        )
        return resp.get("data") or {}

    def set_thinking_level(
        self, level: Literal["off", "minimal", "low", "medium", "high", "xhigh"]
    ) -> None:
        self._send_and_wait({"type": "set_thinking_level", "level": level})

    def compact(self, custom_instructions: str | None = None) -> dict[str, Any]:
        """Proactively compact the session context (RPC ``compact`` command).

        Sends a manual compaction request: the agent aborts any current
        operation, finds a cut point (keeps recent messages, summarizes the
        rest via a dedicated LLM call), saves the summary, and reloads the
        session. The ``compaction_start`` / ``compaction_end`` events are
        emitted (and logged) during the operation.

        Returns the ``CompactionResult`` dict (``summary``, ``firstKeptEntryId``,
        ``tokensBefore``, ``estimatedTokensAfter``, ``details``).

        Args:
            custom_instructions: optional focus instructions appended to the
                summarization prompt ("Additional focus: …") — controls what
                the summary emphasizes.
        """
        cmd: dict[str, Any] = {"type": "compact"}
        if custom_instructions is not None:
            cmd["customInstructions"] = custom_instructions
        resp = self._send_and_wait(cmd)
        return resp.get("data") or {}

    # ------------------------------------------------------------------
    # Escape hatch: send any raw RPC command
    # ------------------------------------------------------------------

    def rpc(
        self,
        command: str,
        *,
        timeout: float | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Send an arbitrary RPC command and return the response data field.

        Raises :class:`PiCommandError` on ``success: false``.
        """
        cmd = {"type": command, **fields}
        resp = self._send_and_wait(cmd, timeout=timeout)
        return resp.get("data") or {}

    # ------------------------------------------------------------------
    # Internals: send / dispatch
    # ------------------------------------------------------------------

    def _require_started(self) -> None:
        if self._transport is None:
            raise PiProcessError("PiAgent not started; call start() or use 'with'")
        if self._exit_error is not None:
            raise self._exit_error

    def _send_and_wait(
        self, command: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        self._require_started()

        req_id = f"req_{next(self._req_counter)}"
        payload = {**command, "id": req_id}

        log.debug("-> %s id=%s %s", command["type"], req_id, _summarize_command(command))
        t0 = time.monotonic()

        slot: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[req_id] = slot

        try:
            self._transport.write(payload)
        except PiProcessError:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise

        wait = timeout if timeout is not None else _DEFAULT_COMMAND_TIMEOUT
        try:
            resp = slot.get(timeout=wait)
        except queue.Empty as e:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            log.warning("timeout waiting for %s id=%s", command["type"], req_id)
            raise PiTimeout(
                f"timed out waiting for response to {command['type']}",
                command=command["type"],
            ) from e

        if isinstance(resp, PiError):
            raise resp

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if resp.get("success") is False:
            log.warning(
                "<- %s id=%s rejected %.0fms: %s",
                command["type"], req_id, elapsed_ms, resp.get("error"),
            )
            raise PiCommandError(
                command=str(resp.get("command", command["type"])),
                error_message=str(resp.get("error", "unknown error")),
                response=resp,
            )
        log.debug("<- %s id=%s ok %.0fms", command["type"], req_id, elapsed_ms)
        return resp

    def _dispatch_loop(self) -> None:
        inbox = self._transport.inbox
        while True:
            try:
                msg = inbox.get()
            except Exception:  # noqa: BLE001
                break
            if is_eof(msg):
                rc = self._transport.returncode
                if self._closed:
                    # Expected: close() stopped the transport. Don't treat as error.
                    log.debug("pi process exited (code=%s) after close", rc)
                    return
                log.error(
                    "pi process exited (code=%s); stderr tail:\n%s",
                    rc, self._transport.stderr_tail(max_chars=800),
                )
                err = PiProcessError(
                    f"pi process exited (code={rc})",
                    exit_code=rc,
                    stderr=self._transport.stderr_tail(),
                )
                self._exit_error = err
                self._fail_all(err)
                return

            try:
                self._dispatch(msg)
            except Exception:  # noqa: BLE001
                log.exception("error dispatching RPC message: %r", msg)

    def _dispatch(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")

        if msg_type == "response":
            req_id = msg.get("id")
            if isinstance(req_id, str):
                with self._pending_lock:
                    slot = self._pending.pop(req_id, None)
                if slot is not None:
                    with suppress(queue.Full):
                        slot.put_nowait(msg)
                    return
            log.debug("response without matching request id: %r", msg)
            return

        # Plain agent event: log the necessary info, then forward to the
        # active run's mailbox (events not mapped by _translate are dropped
        # by the sink; they're still recorded by _log_event above).
        self._log_event(msg)

        with self._sink_lock:
            sink = self._current_sink
        if sink is not None:
            with suppress(queue.Full):
                sink.put_nowait(msg)

    def _log_event(self, msg: dict[str, Any]) -> None:
        """Record agent-returned info at the appropriate level."""
        t = msg.get("type")
        if t == "agent_start":
            log.info("event: agent_start")
        elif t == "agent_end":
            log.info("event: agent_end (%d messages)", len(msg.get("messages") or []))
        elif t == "turn_start":
            log.debug("event: turn_start")
        elif t == "turn_end":
            log.debug("event: turn_end")
        elif t == "tool_execution_start":
            log.info("event: tool_call %s %s", msg.get("toolName"), _trunc(repr(msg.get("args"))))
        elif t == "tool_execution_end":
            res = msg.get("result") or {}
            n = len(_content_to_text(res.get("content")))
            log.info(
                "event: tool_result %s %s (%d chars)",
                msg.get("toolName"), "ERROR" if msg.get("isError") else "ok", n,
            )
        elif t == "message_end":
            m = msg.get("message") or {}
            if m.get("role") == "assistant":
                sr = m.get("stopReason")
                if sr in ("error", "aborted"):
                    log.error("event: assistant %s: %s", sr, m.get("errorMessage", ""))
        elif t == "compaction_start":
            log.info("event: compaction (%s)", msg.get("reason"))
        elif t == "compaction_end":
            r = msg.get("result") or {}
            log.info("event: compaction_end (tokens %s->%s)", r.get("tokensBefore"), r.get("estimatedTokensAfter"))
        elif t == "auto_retry_start":
            log.warning(
                "event: retry %s/%s (%s)",
                msg.get("attempt"), msg.get("maxAttempts"), msg.get("errorMessage", ""),
            )
        elif t == "auto_retry_end":
            log.warning("event: retry_end success=%s", msg.get("success"))
        elif t == "extension_error":
            log.error("event: extension_error (%s): %s", msg.get("event"), msg.get("error"))
        elif t == "queue_update":
            log.debug("event: queue_update steer=%d followUp=%d",
                      len(msg.get("steering") or []), len(msg.get("followUp") or []))
        else:
            log.debug("event: %s", t)

    # ------------------------------------------------------------------
    # Sink (per-run event stream)
    # ------------------------------------------------------------------

    def _consume_sink(
        self,
        sink: queue.Queue[dict[str, Any] | None],
        *,
        timeout: float | None,
    ) -> Iterator[Event]:
        # timeout=None means no idle timeout: block until the run ends (long,
        # non-streaming reasoning). timeout=N fires PiTimeout after Ns of no
        # events (a stall); PiTimeout is retryable, so _retry will re-send.
        wait = timeout
        # On a transient (retryable) error, hold it in `deferred` and keep
        # consuming so pi's own auto-retry can resolve it. `awaiting_end` is set
        # once auto_retry_start arrives: while awaiting auto_retry_end we
        # SUSPEND the idle timeout (pi's retry has expected silences), so a
        # small timeout=N doesn't fire mid-retry and abort pi's recovery.
        deferred: tuple[str, dict[str, Any]] | None = None
        awaiting_end = False
        while True:
            if self._exit_error is not None:
                raise self._exit_error
            get_wait = None if awaiting_end else wait
            try:
                msg = sink.get(timeout=get_wait)
            except queue.Empty as e:
                if self._exit_error is not None:
                    raise self._exit_error from e
                raise PiTimeout("timed out waiting for agent events") from e
            if msg is None:
                return

            # pi's auto-retry resolves a deferred transient error before we raise.
            outcome = _auto_retry_event(msg)
            if outcome == "start" and deferred is not None:
                awaiting_end = True
                log.info("pi auto_retry started; waiting for outcome")
                continue
            if outcome == "success" and deferred is not None:
                log.info("pi auto_retry succeeded; continuing run")
                deferred = None
                awaiting_end = False
                continue
            if outcome == "fail" and deferred is not None:
                text, raw = deferred
                log.error("pi auto_retry exhausted: %s", _trunc(text))
                raise PiAgentError(text or "agent error (error)", reason="error", raw=raw)

            # error / abort: fatal+abort raise now; transient is deferred to pi's auto_retry.
            # (Each failed retry attempt re-emits message_end(error), which re-defers —
            # that's fine; only the final auto_retry_end resolves it.)
            err = self._extract_error(msg)
            if err is not None:
                reason, text = err
                transient = reason != "aborted" and classify_agent_error(
                    PiAgentError(text, reason=reason)
                ) == "retry"
                if not transient:
                    log.error("run failed: reason=%s text=%s", reason, _trunc(text))
                    raise PiAgentError(text or f"agent error ({reason})", reason=reason, raw=msg)
                log.info("transient error (%s); deferring to pi auto_retry", _trunc(text))
                # pi's _isRetryableError regex includes 5xx + 429 but NOT
                # other 4xx. For 4xx transient overrides (e.g. "not connected to
                # query engine" with 401), pi won't auto-retry → raise now so
                # _retry retries directly, instead of deferring and waiting for
                # an auto_retry_start that will never come.
                m = _LEADING_STATUS.match(text.lower())
                if m and m.group(1).startswith("4") and m.group(1) != "429":
                    log.info("4xx transient (pi won't auto-retry); raising for direct retry")
                    raise PiAgentError(text or f"agent error ({reason})", reason=reason, raw=msg)
                deferred = (text, msg)
                awaiting_end = False
                continue

            # translate + yield; while deferred, don't end the run on agent_end
            # (pi may still be retrying — each failed attempt emits agent_end
            # before the next auto_retry_start; only the final auto_retry_end
            # or a successful recovery ends the run).
            ev = self._translate(msg)
            if ev is None:
                continue
            if ev.kind == "done" and deferred is not None:
                continue
            yield ev
            if ev.kind == "done":
                return

    def _extract_error(self, msg: dict[str, Any]) -> tuple[str, str] | None:
        """Return (reason, errorMessage) if ``msg`` signals a failed/aborted run.

        pi surfaces model failures as an assistant ``message_end`` with
        ``stopReason == "error"`` and an ``errorMessage`` (this arrives before
        ``agent_end``). Mid-stream errors may also appear as a ``message_update``
        whose ``assistantMessageEvent.type == "error"``. ``stopReason
        == "aborted"`` is the user-initiated abort path. Both are raised as
        :class:`PiAgentError` so callers can decide retry vs stop via
        ``.reason`` / ``.text``.
        """
        t = msg.get("type")
        if t == "message_end":
            m = msg.get("message") or {}
            if m.get("role") == "assistant":
                sr = m.get("stopReason")
                if sr in ("error", "aborted"):
                    return str(sr), str(m.get("errorMessage") or "")
            return None
        if t == "message_update":
            ame = msg.get("assistantMessageEvent") or {}
            if ame.get("type") == "error":
                err_obj = ame.get("error") or {}
                return str(ame.get("reason", "error")), str(err_obj.get("errorMessage") or "")
        return None

    def _translate(self, msg: dict[str, Any]) -> Event | None:
        t = msg.get("type")

        if t == "message_update":
            ame = msg.get("assistantMessageEvent") or {}
            sub = ame.get("type")
            if sub == "text_delta":
                return Event(kind="text", text=str(ame.get("delta", "")))
            if sub == "thinking_delta":
                return Event(kind="thinking", text=str(ame.get("delta", "")))
            if sub == "toolcall_end":
                tc = ame.get("toolCall") or {}
                return Event(
                    kind="tool_call",
                    tool=str(tc.get("name", "")),
                    args=tc.get("arguments") or {},
                )
            return None

        if t == "tool_execution_end":
            result = msg.get("result") or {}
            return Event(
                kind="tool_result",
                tool=str(msg.get("toolName", "")),
                text=_content_to_text(result.get("content")),
            )

        if t == "agent_end":
            return Event(kind="done")

        return None

    # ------------------------------------------------------------------
    # Failure propagation
    # ------------------------------------------------------------------

    def _fail_all(self, err: PiError) -> None:
        with self._pending_lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for slot in slots:
            with suppress(queue.Full):
                slot.put_nowait(err)  # type: ignore[arg-type]

        with self._sink_lock:
            sink = self._current_sink
            self._current_sink = None
        if sink is not None:
            with suppress(queue.Full):
                sink.put_nowait(None)
