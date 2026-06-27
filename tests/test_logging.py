"""Tests for the logging system: necessary agent-returned info is recorded."""

from __future__ import annotations

import logging

import pytest

from pi_rpc_client import PiAgent


class _ListHandler(logging.Handler):
    """Collects records directly off the pi_rpc_client logger (robust to
    ``propagate=False`` set by configure(), unlike root-propagation caplog)."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture()
def pi_and_handler(launcher):
    handler = _ListHandler()
    # Attach directly to the loggers that emit records (not the parent), so
    # each record is captured exactly once without relying on propagation
    # (robust to propagate=False / level-inheritance surprises).
    targets = [
        logging.getLogger("pi_rpc_client.agent"),
        logging.getLogger("pi_rpc_client.transport"),
    ]
    prev = [(lg, lg.level) for lg in targets]
    for lg in targets:
        lg.addHandler(handler)
        lg.setLevel(logging.DEBUG)
    agent = PiAgent(cli=str(launcher), timeout=10.0, max_attempts=3, retry_delay=0.0)
    agent.start()
    try:
        yield agent, handler
    finally:
        agent.close()
        for lg, lvl in prev:
            lg.removeHandler(handler)
            lg.setLevel(lvl)


def _messages(handler: _ListHandler) -> list[str]:
    return [f"{r.levelname}:{r.getMessage()}" for r in handler.records]


def test_logs_process_start(pi_and_handler):
    pi, h = pi_and_handler
    msgs = _messages(h)
    assert any("pi started" in m for m in msgs)


def test_logs_command_response_and_events(pi_and_handler):
    pi, h = pi_and_handler
    h.records.clear()
    pi.ask("hi")
    msgs = _messages(h)
    assert any("-> prompt" in m for m in msgs)
    assert any("<- prompt" in m and "ok" in m for m in msgs)
    assert any("agent_start" in m for m in msgs)
    assert any("agent_end" in m for m in msgs)


def test_logs_tool_call_and_result(pi_and_handler):
    pi, h = pi_and_handler
    h.records.clear()
    list(pi.run("TOOL please"))
    msgs = _messages(h)
    assert any("tool_call" in m and "bash" in m for m in msgs)
    assert any("tool_result" in m and "bash" in m for m in msgs)


def test_logs_run_failure(pi_and_handler):
    from pi_rpc_client import PiAgentError

    # FATAL is non-retryable -> raised immediately with a "run failed" log.
    # (Transient errors are deferred to pi's auto_retry, see test_logs_transient_defer.)
    pi, h = pi_and_handler
    h.records.clear()
    with pytest.raises(PiAgentError):
        pi.ask("FATAL boom")
    msgs = _messages(h)
    assert any("run failed" in m and "authentication" in m for m in msgs)


def test_logs_retry_attempts(pi_and_handler):
    pi, h = pi_and_handler
    h.records.clear()
    pi.ask("FLAKY please")
    msgs = _messages(h)
    assert any("attempt" in m and "retrying" in m for m in msgs)


def test_logs_command_rejection(pi_and_handler):
    from pi_rpc_client import PiCommandError

    pi, h = pi_and_handler
    h.records.clear()
    with pytest.raises(PiCommandError):
        pi.rpc("boom")
    msgs = _messages(h)
    assert any("rejected" in m for m in msgs)


def test_log_file_auto_named_by_session(launcher, tmp_path, monkeypatch):
    # log_file=True → file named pi-<session_id>.log in cwd.
    monkeypatch.chdir(tmp_path)
    with PiAgent(
        cli=str(launcher), timeout=10.0, log_level="INFO", log_file=True
    ) as pi:
        pi.ask("hi")
    files = list(tmp_path.glob("pi-fake-0.log"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "pi started" in text
    assert "agent_end" in text


def test_log_file_written(launcher, tmp_path):
    log_path = tmp_path / "pi.log"
    with PiAgent(
        cli=str(launcher), timeout=10.0, log_level="INFO", log_file=str(log_path)
    ) as pi:
        pi.ask("hi")
    text = log_path.read_text(encoding="utf-8")
    assert "pi started" in text
    assert "agent_end" in text
    assert "pi stopped" in text  # written during close()
