"""Streaming method (stream): manual retry loop.

stream/run/run_skill are generators and cannot auto-retry (events already
yielded can't be taken back). Wrap the consumption loop with pi.should_retry(e)
— the same classifier ask uses — and re-invoke on retryable failures.
"""

import sys

from pi_rpc_client import PiAgent, PiAgentError

MAX_ATTEMPTS = 3


def main() -> None:
    with PiAgent(no_session=True, max_attempts=MAX_ATTEMPTS) as pi:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                for chunk in pi.stream("写一首关于秋天的四行短诗，中文。"):
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                print()
                break
            except PiAgentError as e:
                if attempt < MAX_ATTEMPTS and pi.should_retry(e):
                    # 瞬态错误：从头再来（已输出的部分无法收回）
                    print(f"\n[尝试 {attempt} 失败，重试] {e.text}", file=sys.stderr)
                    continue
                if e.reason == "aborted":
                    print("\n[已中断]")
                else:
                    print(f"\n[失败 尝试 {attempt} 次] {e.text}")
                break


if __name__ == "__main__":
    main()
