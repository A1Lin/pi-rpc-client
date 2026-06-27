"""Shared fixtures: a fake pi process for end-to-end tests without a real LLM."""

from __future__ import annotations

import contextlib
import stat
import sys
import textwrap
from pathlib import Path

import pytest

HERE = Path(__file__).parent
FAKE_PI = HERE / "fake_pi.py"


def _fake_pi_script() -> str:
    return textwrap.dedent(
        '''
        import json
        import sys
        import time

        def emit(obj):
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

        FLAKY_COUNT = {"n": 0}
        SESSION_N = {"n": 0}

        def respond(req_id, command, *, success=True, data=None, error=None):
            msg = {"type": "response", "command": command, "success": success}
            if req_id is not None:
                msg["id"] = req_id
            if success and data is not None:
                msg["data"] = data
            if not success:
                msg["error"] = error or "unknown"
            emit(msg)

        def run_prompt(req_id, message):
            respond(req_id, "prompt")
            emit({"type": "agent_start"})
            emit({"type": "turn_start"})
            if message.startswith("AUTORETRY_MULTI_OK"):
                # pi retries: attempt 1 fails, attempt 2 (retry 1) succeeds.
                emit({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "Connection error."}})
                emit({"type": "agent_end", "messages": []})
                emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 0, "errorMessage": "Connection error."})
                emit({"type": "message_start"})
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "recovered"}})
                emit({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "stop"}})
                emit({"type": "auto_retry_end", "success": True, "attempt": 1})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("AUTORETRY_MULTI"):
                # pi retries 3 times, all fail: multiple auto_retry_start, one
                # final auto_retry_end(success=false). Client must raise only at the end.
                for n in (1, 2, 3):
                    emit({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "Connection error."}})
                    emit({"type": "agent_end", "messages": []})
                    emit({"type": "auto_retry_start", "attempt": n, "maxAttempts": 3, "delayMs": 0, "errorMessage": "Connection error."})
                # 4th attempt (final) fails, no more retries → auto_retry_end(fail)
                emit({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "Connection error."}})
                emit({"type": "agent_end", "messages": []})
                emit({"type": "auto_retry_end", "success": False, "attempt": 3, "finalError": "Connection error."})
                return
            if message.startswith("AUTORETRY_DELAYED"):
                # transient error → auto_retry_start → 0.5s retry delay →
                # auto_retry_end(success) → resume. With a small idle timeout,
                # the client MUST suspend it during await_end or it fires mid-retry.
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "a"}})
                emit({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "Connection error."}})
                emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 0, "errorMessage": "Connection error."})
                time.sleep(0.5)
                emit({"type": "auto_retry_end", "success": True, "attempt": 1})
                emit({"type": "message_start"})
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "b"}})
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("AUTORETRY_OK"):
                # transient error that pi auto-retries successfully: client must
                # NOT raise, and continue consuming the retried response.
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "a"}})
                emit({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "Connection error."}})
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 0, "errorMessage": "Connection error."})
                emit({"type": "auto_retry_end", "success": True, "attempt": 1})
                emit({"type": "message_start"})
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "b"}})
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("SLOW"):
                # emit one token, then a long silence, then finish — simulates a
                # non-streaming reasoning step (model working, no events).
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "a"}})
                time.sleep(0.5)
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "b"}})
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("FLAKY"):
                # transient error on the first two calls, success on the third.
                # Like real pi, emit auto_retry_start/end(fail) so the client's
                # coordination resolves immediately (no settle wait).
                FLAKY_COUNT["n"] += 1
                if FLAKY_COUNT["n"] < 3:
                    emit({
                        "type": "message_end",
                        "message": {
                            "role": "assistant", "content": [],
                            "stopReason": "error",
                            "errorMessage": "529 overloaded_error: Overloaded",
                        },
                    })
                    emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 0, "errorMessage": "529 overloaded_error: Overloaded"})
                    emit({"type": "auto_retry_end", "success": False, "attempt": 1, "finalError": "529 overloaded_error: Overloaded"})
                    return
                for token in ["recovered"]:
                    emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": token}})
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("STALL"):
                # emit one token then go silent (no agent_end) → idle timeout.
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "a"}})
                return
            if message.startswith("NOAUTO"):
                # transient error with auto_retry DISABLED — client must fall
                # back to raising after the settle (no auto_retry_start comes).
                emit({
                    "type": "message_end",
                    "message": {
                        "role": "assistant", "content": [],
                        "stopReason": "error",
                        "errorMessage": "Connection error.",
                    },
                })
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("FATAL"):
                # fatal, non-retryable error (auth)
                emit({
                    "type": "message_end",
                    "message": {
                        "role": "assistant", "content": [],
                        "stopReason": "error",
                        "errorMessage": "401 authentication_error: invalid api key",
                    },
                })
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("ERROR"):
                # transient error that pi auto-retries and exhausts (ordering A:
                # auto_retry before turn_end). Client raises at auto_retry_end(fail).
                emit({
                    "type": "message_end",
                    "message": {
                        "role": "assistant", "content": [],
                        "stopReason": "error",
                        "errorMessage": "529 overloaded_error: Overloaded",
                    },
                })
                emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 0, "errorMessage": "529 overloaded_error: Overloaded"})
                emit({"type": "auto_retry_end", "success": False, "attempt": 1, "finalError": "529 overloaded_error: Overloaded"})
                return
            if message.startswith("ABORT"):
                # simulate a user-initiated abort (stopReason=aborted, no error msg)
                emit({
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "stopReason": "aborted",
                    },
                })
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("/skill:"):
                # echo the formatted skill invocation back as text so tests can
                # assert message assembly
                for token in [message]:
                    emit({
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": token},
                    })
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": []})
                return
            if message.startswith("TOOL"):
                # simulate a tool call + result
                emit({
                    "type": "message_update",
                    "assistantMessageEvent": {
                        "type": "toolcall_end",
                        "toolCall": {"id": "call_1", "name": "bash", "arguments": {"command": "ls"}},
                    },
                })
                emit({
                    "type": "tool_execution_start",
                    "toolCallId": "call_1",
                    "toolName": "bash",
                    "args": {"command": "ls"},
                })
                emit({
                    "type": "tool_execution_end",
                    "toolCallId": "call_1",
                    "toolName": "bash",
                    "result": {"content": [{"type": "text", "text": "file1\\nfile2"}]},
                    "isError": False,
                })
            for token in ["hello", " ", "world"]:
                emit({
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": token},
                })
            emit({"type": "turn_end"})
            emit({"type": "agent_end", "messages": []})

        for raw in sys.stdin:
            raw = raw.rstrip("\\r\\n")
            if not raw:
                continue
            try:
                cmd = json.loads(raw)
            except Exception:
                continue
            t = cmd.get("type")
            req_id = cmd.get("id")
            if t == "prompt":
                run_prompt(req_id, cmd.get("message", ""))
            elif t == "abort":
                respond(req_id, "abort")
            elif t == "get_state":
                respond(req_id, "get_state", data={
                    "thinkingLevel": "medium",
                    "isStreaming": False,
                    "isCompacting": False,
                    "steeringMode": "all",
                    "followUpMode": "one-at-a-time",
                    "sessionId": f"fake-{SESSION_N['n']}",
                    "autoCompactionEnabled": True,
                    "messageCount": 0,
                    "pendingMessageCount": 0,
                })
            elif t == "new_session":
                respond(req_id, "new_session", data={"cancelled": False})
                SESSION_N["n"] += 1
            elif t == "bash":
                respond(req_id, "bash", data={
                    "output": "ok",
                    "exitCode": 0,
                    "cancelled": False,
                    "truncated": False,
                })
            elif t == "get_session_stats":
                respond(req_id, "get_session_stats", data={
                    "tokens": {"input": 50000, "output": 10000, "cacheRead": 40000, "cacheWrite": 5000, "total": 105000},
                    "cost": 0.45,
                    "contextUsage": {"tokens": 60000, "contextWindow": 200000, "percent": 30},
                })
            elif t == "set_thinking_level":
                respond(req_id, "set_thinking_level")
            elif t == "boom":
                respond(req_id, "boom", success=False, error="kaboom")
            else:
                respond(req_id, t or "unknown", success=False, error=f"unsupported: {t}")
        '''
    ).strip()


@pytest.fixture(scope="session", autouse=True)
def _write_fake_pi():
    FAKE_PI.write_text(_fake_pi_script(), encoding="utf-8")
    yield
    with contextlib.suppress(OSError):
        FAKE_PI.unlink()


@pytest.fixture(scope="session")
def launcher(tmp_path_factory):
    """Executable shim with a shebang so PiAgent can use it as ``cli``.

    PiAgent appends ``--mode rpc`` after ``cli``; the shim ignores all argv
    and just runs the fake pi script.
    """
    p = tmp_path_factory.mktemp("launcher") / "fake-pi"
    body = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import runpy, sys
        sys.argv = [{str(FAKE_PI.resolve())!r}]
        runpy.run_path({str(FAKE_PI.resolve())!r}, run_name="__main__")
        """
    )
    p.write_text(body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return p
