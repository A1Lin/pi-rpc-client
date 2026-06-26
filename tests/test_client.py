"""End-to-end tests against a fake pi process (see conftest.py for the fake)."""

from __future__ import annotations

import pytest

from pi_rpc_client import PiAgent, PiCommandError


@pytest.fixture()
def pi(launcher):
    agent = PiAgent(cli=str(launcher), timeout=10.0)
    agent.start()
    try:
        yield agent
    finally:
        agent.close()


def test_ask_returns_text(pi):
    assert pi.ask("hi") == "hello world"


def test_stream_yields_chunks(pi):
    chunks = list(pi.stream("hi"))
    assert chunks == ["hello", " ", "world"]


def test_run_yields_structured_events(pi):
    events = list(pi.run("TOOL please"))
    kinds = [e.kind for e in events]
    assert kinds == ["tool_call", "tool_result", "text", "text", "text", "done"]
    tc = events[0]
    assert tc.tool == "bash"
    assert tc.args == {"command": "ls"}
    tr = events[1]
    assert tr.tool == "bash"
    assert "file1" in tr.text


def test_get_state(pi):
    st = pi.get_state()
    assert st["sessionId"] == "fake-0"


def test_session_id_set_after_start(pi):
    assert pi.session_id == "fake-0"


def test_session_id_updates_on_new_session(pi):
    assert pi.session_id == "fake-0"
    assert pi.new_session() is True
    assert pi.session_id == "fake-1"


def test_bash(pi):
    out = pi.bash("echo ok")
    assert out.output == "ok"
    assert out.exit_code == 0


def test_ask_raises_on_model_error(pi):
    from pi_rpc_client import PiAgentError

    with pytest.raises(PiAgentError) as ei:
        pi.ask("ERROR boom")
    assert "overloaded" in str(ei.value)
    assert ei.value.reason == "error"
    assert ei.value.raw is not None


def test_abort_is_raised_with_reason_aborted(pi):
    from pi_rpc_client import PiAgentError

    # abort surfaces as reason="aborted" so the caller can tell it apart from
    # a real model error and decide not to retry.
    with pytest.raises(PiAgentError) as ei:
        pi.ask("ABORT please")
    assert ei.value.reason == "aborted"


def test_ask_auto_retries_transient(launcher):
    # FLAKY fails transiently twice then succeeds; max_attempts=3 must recover.
    with PiAgent(cli=str(launcher), timeout=10.0, max_attempts=3, retry_delay=0.0) as pi:
        assert pi.ask("FLAKY please") == "recovered"


def test_auto_retry_multi_attempt_all_fail(launcher):
    from pi_rpc_client import PiAgentError

    # pi retries 3 times (multiple auto_retry_start), all fail → one final
    # auto_retry_end(success=false). Client must raise only at the very end,
    # not on the intermediate failed attempts.
    with PiAgent(cli=str(launcher), timeout=10.0) as pi, pytest.raises(PiAgentError) as ei:
        pi.ask("AUTORETRY_MULTI")
    assert "Connection error" in ei.value.text


def test_auto_retry_multi_attempt_eventual_success(launcher):
    # attempt 1 fails, retry 1 succeeds → client continues, returns the text.
    with PiAgent(cli=str(launcher), timeout=10.0) as pi:
        assert pi.ask("AUTORETRY_MULTI_OK") == "recovered"


def test_auto_retry_suspends_idle_timeout_during_retry(launcher):
    # AUTORETRY_DELAYED: error → auto_retry_start → 0.5s retry delay → success.
    # With a 0.1s idle timeout, the client must SUSPEND it during await_end
    # (else it fires mid-retry and aborts pi's recovery).
    with PiAgent(cli=str(launcher), timeout=0.1) as pi:
        assert pi.ask("AUTORETRY_DELAYED") == "ab"


def test_auto_retry_success_continues_run(launcher):
    # transient error + pi auto_retry success -> client must NOT raise,
    # continue consuming, return the retried text.
    with PiAgent(cli=str(launcher), timeout=10.0) as pi:
        assert pi.ask("AUTORETRY_OK") == "ab"


def test_transient_no_auto_retry_raises_timeout(launcher):
    from pi_rpc_client import PiTimeout

    # NOAUTO: transient error, no auto_retry → run's idle timeout fires →
    # PiTimeout (which _retry can retry, see test_timeout_retried).
    with PiAgent(cli=str(launcher), timeout=0.2) as pi, pytest.raises(PiTimeout):
        pi.ask("NOAUTO")


def test_timeout_retried(launcher):
    from pi_rpc_client import PiTimeout

    # STALL: one token then silence → PiTimeout. With max_attempts=2, _retry
    # retries once (PiTimeout is retryable by default) then gives up.
    with PiAgent(
        cli=str(launcher), timeout=10.0, max_attempts=2, retry_delay=0.0,
    ) as pi, pytest.raises(PiTimeout) as ei:
        pi.ask("STALL", timeout=0.1)
    assert ei.value.attempts == 2


def test_timeout_none_allows_long_silence(launcher):
    # SLOW emits a token, goes silent 0.5s, then finishes. timeout=None must
    # NOT trip the idle timeout during the silence (the model is still working).
    with PiAgent(cli=str(launcher), timeout=10.0) as pi:
        assert pi.ask("SLOW", timeout=None) == "ab"


def test_timeout_idle_trips_on_silence(launcher):
    from pi_rpc_client import PiTimeout

    # Same SLOW flow, but with a 0.1s idle timeout -> trips during the 0.5s silence.
    with PiAgent(cli=str(launcher), timeout=10.0) as pi, pytest.raises(PiTimeout):
        pi.ask("SLOW", timeout=0.1)



def test_ask_no_retry_on_fatal(launcher):
    from pi_rpc_client import PiAgentError

    # FATAL is auth (401) -> non-retryable; must raise on the first attempt.
    with PiAgent(cli=str(launcher), timeout=10.0, max_attempts=3, retry_delay=0.0) as pi, pytest.raises(PiAgentError) as ei:
        pi.ask("FATAL boom")
    assert ei.value.reason == "error"
    assert ei.value.attempts == 1  # fatal: first try, no retry
    assert "authentication" in ei.value.text


def test_ask_no_retry_on_abort(launcher):
    from pi_rpc_client import PiAgentError

    with PiAgent(cli=str(launcher), timeout=10.0, max_attempts=3, retry_delay=0.0) as pi, pytest.raises(PiAgentError) as ei:
        pi.ask("ABORT please")
    assert ei.value.reason == "aborted"
    assert ei.value.attempts == 1  # no retry on abort


def test_ask_retries_exhausted(launcher):
    from pi_rpc_client import PiAgentError

    # ERROR is retryable (529 overloaded); with max_attempts=2 it retries once
    # then re-raises.
    with PiAgent(
        cli=str(launcher), timeout=10.0, max_attempts=2, retry_delay=0.0,
    ) as pi, pytest.raises(PiAgentError) as ei:
        pi.ask("ERROR boom")
    assert ei.value.reason == "error"
    assert ei.value.attempts == 2  # retried once then exhausted


def test_custom_retry_on_classifier(launcher):
    from pi_rpc_client import PiAgentError

    # custom policy: never retry (overrides default classifier)
    with PiAgent(
        cli=str(launcher), timeout=10.0, max_attempts=5, retry_delay=0.0,
        retry_on=lambda e: False,
    ) as pi, pytest.raises(PiAgentError):
        pi.ask("FLAKY please")  # would normally recover, but we forbid retry


def test_stream_manual_retry_uses_should_retry(launcher):
    from pi_rpc_client import PiAgentError

    # streaming methods don't auto-retry; caller uses should_retry() uniformly.
    with PiAgent(cli=str(launcher), timeout=10.0) as pi:
        collected = []
        for attempt in range(4):
            try:
                collected = list(pi.stream("FLAKY please"))
                break
            except PiAgentError as e:
                if attempt < 3 and pi.should_retry(e):
                    continue
                raise
    assert collected == ["recovered"]


def test_rpc_error_raises(pi):
    with pytest.raises(PiCommandError) as ei:
        pi.rpc("boom")
    assert ei.value.command == "boom"
    assert "kaboom" in ei.value.error_message


def test_set_thinking_level(pi):
    pi.set_thinking_level("high")  # should not raise


def test_ask_skill_formats_message(pi):
    # fake pi echoes the formatted /skill: invocation back as text
    text = pi.ask_skill("demo", "extract file.pdf")
    assert text == "/skill:demo extract file.pdf"


def test_run_skill_no_args(pi):
    events = list(pi.run_skill("demo"))
    kinds = [e.kind for e in events]
    assert kinds == ["text", "done"]
    assert events[0].text == "/skill:demo"


def test_context_manager_cleanup(launcher):
    with PiAgent(cli=str(launcher), timeout=10.0) as pi:
        assert pi.ask("hi") == "hello world"
    # After exit, transport must be stopped (returncode set).
    assert pi._transport is not None
    assert pi._transport.returncode is not None


def test_build_argv_trust_mapping():
    # trust maps to pi 0.80+ project-trust override flags; "ask" sends none.
    assert "--approve" in PiAgent(trust="always")._build_argv()
    assert "--no-approve" in PiAgent(trust="never")._build_argv()
    argv_ask = PiAgent(trust="ask")._build_argv()
    assert "--approve" not in argv_ask
    assert "--no-approve" not in argv_ask
    # default is "ask"
    assert "--approve" not in PiAgent()._build_argv()


def test_build_argv_assembles_options():
    argv = PiAgent(
        cli="/usr/bin/pi",
        provider="anthropic",
        model="claude-sonnet-4",
        no_session=True,
        name="work",
        extra_args=["--foo"],
    )._build_argv()
    assert argv[0] == "/usr/bin/pi"
    assert "--mode" in argv and "rpc" in argv
    assert "--provider" in argv and "anthropic" in argv
    assert "--model" in argv
    assert "--no-session" in argv
    assert "--name" in argv
    assert "--foo" in argv
