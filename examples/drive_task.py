"""Drive pi to do real work: run() with tool observation + manual retry.

run() is a generator (no auto-retry); use pi.should_retry(e) around the loop.
Observe tool_call / tool_result events as the agent works.
"""

from pi_rpc_client import PiAgent, PiAgentError

MAX_ATTEMPTS = 3


def main() -> None:
    prompt = (
        "请在当前目录创建一个文件 hello.txt，内容为 'hello from pi'，"
        "然后用 cat 查看一下确认创建成功。"
    )
    with PiAgent(no_session=True, max_attempts=MAX_ATTEMPTS) as pi:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                for ev in pi.run(prompt):
                    if ev.kind == "text":
                        print(ev.text, end="", flush=True)
                    elif ev.kind == "tool_call":
                        print(f"\n[tool_call] {ev.tool} args={ev.args}")
                    elif ev.kind == "tool_result":
                        preview = ev.text[:200].replace("\n", " ")
                        print(f"[tool_result {ev.tool}] {preview}")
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
