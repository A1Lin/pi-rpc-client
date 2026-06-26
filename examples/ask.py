"""Result method (ask): built-in auto-retry + error handling.

ask/ask_skill auto-retry transient failures when max_attempts > 1. Catch
PiAgentError and branch on .reason / .attempts to decide what happened.
"""

from pi_rpc_client import PiAgent, PiAgentError

MAX_ATTEMPTS = 3


def main() -> None:
    with PiAgent(no_session=True, max_attempts=MAX_ATTEMPTS, retry_delay=2.0) as pi:
        try:
            reply = pi.ask("用一句话介绍 Python，中文回答")
            print(reply)
        except PiAgentError as e:
            if e.reason == "aborted":
                print("已中断")
            elif e.attempts >= MAX_ATTEMPTS:
                # 重试到底仍失败（瞬态错误持续）
                print(f"重试 {e.attempts} 次仍失败：{e.text}")
            else:
                # fatal，第一次就抛、未重试（如 model_not_found / 鉴权失败）
                print(f"不可重试错误：{e.text}")


if __name__ == "__main__":
    main()
