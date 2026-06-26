"""Invoke a skill by name.

ask_skill is a result method (auto-retry + catch, like ask).
run_skill is a streaming method (manual retry loop, like run).
"""

import sys

from pi_rpc_client import PiAgent, PiAgentError

MAX_ATTEMPTS = 3


def main() -> None:
    if len(sys.argv) < 2:
        print("usage: python skill.py <skill-name> [args...]")
        sys.exit(1)
    name = sys.argv[1]
    args = " ".join(sys.argv[2:]) or None

    header = f"--- /skill:{name}" + (f" {args}" if args else "") + " ---"
    print(header)

    with PiAgent(no_session=True, max_attempts=MAX_ATTEMPTS) as pi:
        # 一次性形式：走 ask，自动重试 + 错误处理（取消注释即可使用）
        # try:
        #     print(pi.ask_skill(name, args))
        # except PiAgentError as e:
        #     print(f"失败：reason={e.reason} text={e.text}")

        # 流式形式：手动重试循环
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                for ev in pi.run_skill(name, args):
                    if ev.kind == "text":
                        print(ev.text, end="", flush=True)
                    elif ev.kind == "tool_call":
                        print(f"\n[tool] {ev.tool} {ev.args}")
                    elif ev.kind == "done":
                        print("\n[done]")
                break
            except PiAgentError as e:
                if attempt < MAX_ATTEMPTS and pi.should_retry(e):
                    print(f"\n[尝试 {attempt} 失败，重试] {e.text}")
                    continue
                if e.reason == "aborted":
                    print("\n[已中断]")
                else:
                    print(f"\n[失败 尝试 {attempt} 次] {e.text}")
                break


if __name__ == "__main__":
    main()
