"""Session persistence: capture a session, then resume it later.

A persistent session (no no_session=True) writes a .jsonl file. Save its
path / id from get_state(), then resume it in a NEW pi process via:
  - --session <path|id>  (startup flag, via extra_args)
  - switch_session       (runtime RPC command)
History is preserved across processes.
"""

from pi_rpc_client import PiAgent, PiAgentError

MAX_ATTEMPTS = 3


def ask(pi: PiAgent, prompt: str) -> str:
    """ask with a uniform error fallback (keeps the demo readable)."""
    try:
        return pi.ask(prompt)
    except PiAgentError as e:
        return f"<error reason={e.reason} attempts={e.attempts}: {e.text}>"


def main() -> None:
    # 1) Persistent session: grab its id + file, leave a marker in context.
    with PiAgent(timeout=60, max_attempts=MAX_ATTEMPTS) as pi:
        state = pi.get_state()
        sid = state["sessionId"]
        sfile = state["sessionFile"]
        print("saved session:")
        print(f"  id   = {sid}")
        print(f"  file = {sfile}")
        print("  setup:", ask(pi, "Remember the secret code BANANA. Reply with just: OK"))

    # 2) Resume at startup via --session <path> (accepts full path or partial UUID).
    #    --continue / -c would instead resume the most recent session in cwd.
    print("\n-- resume via --session <path> --")
    with PiAgent(extra_args=["--session", sfile], timeout=60, max_attempts=MAX_ATTEMPTS) as pi:
        st = pi.get_state()
        print(f"  sessionId={st['sessionId']} (same={st['sessionId'] == sid})")
        print(f"  messageCount={st['messageCount']}")
        print("  recall:", ask(pi, "What secret code did I tell you? Just the code."))

    # 3) Or switch a running process to a session (runtime RPC).
    print("\n-- resume via switch_session --")
    with PiAgent(no_session=True, timeout=60, max_attempts=MAX_ATTEMPTS) as pi:
        pi.rpc("switch_session", sessionPath=sfile)
        st = pi.get_state()
        print(f"  sessionId={st['sessionId']} (same={st['sessionId'] == sid})")
        print("  recall:", ask(pi, "Repeat the secret code."))


if __name__ == "__main__":
    main()
