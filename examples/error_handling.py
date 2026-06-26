"""Deep dive: the error classifier, fatal vs retryable, custom policy, attempts.

For the standard patterns (auto-retry on ask, manual retry loop on stream)
see ask.py / stream.py. This file focuses on:

- classify_agent_error decision table (self-test against real pi error shapes)
- fatal errors are NOT retried even with max_attempts > 1
- a custom retry_on policy overrides the default classifier
- .attempts tells you whether retries were exhausted

Run:

    python examples/error_handling.py
"""

from __future__ import annotations

import sys

from pi_rpc_client import PiAgent, PiAgentError, classify_agent_error

MAX_ATTEMPTS = 3


# Real pi error shapes (captured from a live nonexistent-model run + the RPC
# docs). The critical invariant: model_not_found wrapped in a 503 must be
# classified fatal, not retried as a 503.
_CASES = [
    ("error", "529 overloaded_error: Overloaded", "retry"),
    ("error", "429 rate_limit_error: Too many requests", "retry"),
    ("error", "503 Service Unavailable", "retry"),
    ("error", "500 Internal Server Error", "retry"),
    ("error", "Request timed out (ETIMEDOUT)", "retry"),
    ("error", '503 {"error":{"code":"model_not_found","message":"","type":"new_api_error"}}', "fatal"),
    ("error", "401 authentication_error: invalid api key", "fatal"),
    ("error", "400 invalid_request_error: bad prompt", "fatal"),
    ("aborted", "", "abort"),
    ("error", "something totally unexpected", "fatal"),
]


def demo_classifier() -> None:
    print("-- classify_agent_error 决策表 --")
    ok = True
    for reason, text, expected in _CASES:
        e = PiAgentError(text, reason=reason)
        got = classify_agent_error(e)
        mark = "ok" if got == expected else "FAIL"
        ok = ok and got == expected
        print(f"  [{mark}] reason={reason!r:>8} -> {got} (want {expected})  {text[:48]!r}")
    if not ok:
        print("self-test FAILED", file=sys.stderr)
        sys.exit(1)


def demo_fatal_not_retried() -> None:
    print("\n-- fatal 不重试 + attempts 感知 --")
    with PiAgent(
        provider="anthropic",
        model="claude-nonexistent-99999",
        no_session=True,
        timeout=25,
        max_attempts=MAX_ATTEMPTS,
    ) as pi:
        try:
            pi.ask("hi")
        except PiAgentError as e:
            print(f"  reason={e.reason} attempts={e.attempts}/{MAX_ATTEMPTS}")
            print(f"  text={e.text[:80]!r}")
            print(f"  decision={classify_agent_error(e)} -> 第一次就抛，未重试")


def demo_custom_policy() -> None:
    print("\n-- 自定义 retry_on：禁止任何重试 --")
    with PiAgent(
        no_session=True, timeout=30, max_attempts=MAX_ATTEMPTS,
        retry_on=lambda e: False,  # 即使是 retryable 也不重试
    ) as pi:
        try:
            print("  answer:", pi.ask("Reply with the single word: OK")[:60])
        except PiAgentError as e:
            print(f"  reason={e.reason} attempts={e.attempts}/{MAX_ATTEMPTS} text={e.text[:60]!r}")


def main() -> None:
    demo_classifier()
    demo_fatal_not_retried()
    demo_custom_policy()
    print("\n标准用法见 examples/ask.py（结果方法自动重试）与 examples/stream.py（流式手动重试）。")


if __name__ == "__main__":
    main()
