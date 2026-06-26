"""Logging: record what the agent returns.

Enable via configure() or the log_level / log_file constructor params. The
library logs under the "pi_rpc_client" logger and stays silent by default.

Levels:
  INFO    — process start/stop, each run, tool calls + results, run end
  WARNING — command rejected, retry attempts, dropped lines
  ERROR   — process exited, run failed (reason/text), timeout
  DEBUG   — every command sent + response (with elapsed ms), every event type
"""

import logging

from pi_rpc_client import PiAgent, configure

# Option A: configure explicitly (stderr + a file, idempotent).
configure("INFO", file="pi.log")
# Option B: pass log_level / log_file to PiAgent (calls configure on start).
# PiAgent(no_session=True, log_level="DEBUG", log_file="pi.log")


def main() -> None:
    logging.getLogger("pi_rpc_client").info("=== demo start ===")
    with PiAgent(no_session=True, timeout=60, max_attempts=3) as pi:
        # a normal run: watch INFO logs for agent_start, tool_call, tool_result, agent_end
        answer = pi.ask("Reply with the single word: OK")
        print("answer:", answer[:60])

        # a bash command: logged as a command + response (DEBUG) and result
        pi.bash("echo logging-demo")

    # the file pi.log now has the full transcript; tail it
    print("\n--- pi.log (last lines) ---")
    with open("pi.log", encoding="utf-8") as f:
        lines = f.readlines()
    for line in lines[-12:]:
        print(line.rstrip())


if __name__ == "__main__":
    main()
