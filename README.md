# pi-rpc-client

[pi coding agent](https://github.com/earendil-works/pi-coding-agent) RPC 模式的 Python 客户端。把 `pi --mode rpc` 子进程封装成一套好用的同步 API：发对话、流式取输出、驱动 agent 干活、查状态、调 skill，并内建可配置的错误分类与重试。

```python
from pi_rpc_client import PiAgent, PiAgentError

MAX_ATTEMPTS = 3

with PiAgent(no_session=True, max_attempts=MAX_ATTEMPTS) as pi:
    # 结果方法（ask/ask_skill）：内建自动重试 + 错误分支
    try:
        print(pi.ask("用一句话介绍 Python"))
    except PiAgentError as e:
        if e.reason == "aborted":
            print("已中断")
        elif e.attempts >= MAX_ATTEMPTS:
            print(f"重试 {e.attempts} 次仍失败：{e.text}")
        else:
            print(f"不可重试错误：{e.text}")

    # 流式方法（stream/run/run_skill）：手动重试循环
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            for chunk in pi.stream("写一首四行短诗"):
                print(chunk, end="", flush=True)
            print()
            break
        except PiAgentError as e:
            if attempt < MAX_ATTEMPTS and pi.should_retry(e):
                continue
            raise
```

驱动 agent 干活并观察工具调用见 `examples/drive_task.py`；调 skill 见 `examples/skill.py`；错误分类/自定义策略深度演示见 `examples/error_handling.py`。

## 安装

```bash
pip install -e .
```

- Python ≥ 3.10
- `pi` CLI 在 `PATH` 上（或构造时传 `cli="/abs/path/to/pi"`）
- 实测对应 pi 0.73.x（0.80+ 新特性如项目信任 `--approve` 也可用，见下文）

## 构造参数

```python
PiAgent(
    cli="pi",                # 可执行文件名或绝对路径
    model=None,              # 如 "anthropic/claude-sonnet-4"
    provider=None,           # provider 名
    cwd=None,                # pi 子进程工作目录
    env=None,                # 额外环境变量（合入 os.environ）
    no_session=False,        # 不持久化会话（临时）
    session_dir=None,        # 自定义会话存储目录
    name=None,               # 会话显示名
    trust="ask",             # 项目信任覆盖： "always" | "never" | "ask"（pi 0.80+）
    extra_args=(),           # 透传给 pi CLI 的额外参数
    timeout=120,             # per-event 空闲超时（秒）；调 ask/run 时传 timeout=None 可关闭（长思考/推理用）
    max_attempts=1,          # ask/ask_skill 尝试次数（1=不重试）
    retry_delay=2.0,         # 重试间隔（秒，固定）
    log_level=None,          # 开日志："INFO"/"DEBUG"/...（默认 None=静默）
    log_file=None,           # True=按 session_id 自动命名(cwd下) / "路径"=精确 / None=不写文件
)
```

推荐用 `with` 上下文管理器；也可手动 `start()` / `close()`。

**并发契约**：一个 `PiAgent` 由**单一调用方线程**驱动。不要从多线程并发调用其方法——stdin 写未做串行化。`abort()` 由驱动 run 的同一线程发起，或等 run 返回后再发。

## 对话 API

| 方法 | 返回 | 说明 |
|---|---|---|
| `ask(message)` | `str` | 阻塞到完成，返回拼接好的 assistant 文本。`max_attempts>1` 时自动重试瞬态错误。 |
| `stream(message)` | `Iterator[str]` | 按到达顺序 yield 文本增量。不自动重试（见重试节）。 |
| `run(message)` | `Iterator[Event]` | 结构化事件：`text` / `thinking` / `tool_call` / `tool_result` / `done`。不自动重试。 |
| `abort()` | `None` | 中断当前 run。 |

`Event` 字段：`kind`、`text`、`tool`、`args`。

`run` / `stream` / `ask` 三者关系：`run` 是原语（发 prompt → 翻译事件流 → 到 `agent_end` 结束）；`ask` = `run` 只取 `text` 拼字符串；`stream` = `run` 只取 `text` 惰性 yield。

**`timeout` 语义**：`timeout=N` 是 **per-event 空闲超时**（连续 N 秒没收到任何事件就放弃，用于抓真卡死）。**推理模型可能长时间不流式产出任何 token（在思考但没吐 delta），会被误判卡死**——这种场景给 `ask`/`run`/`stream`/`ask_skill`/`run_skill` 传 `timeout=None` 关闭空闲超时，让它跑到结束（或 provider 自己 abort / 进程死）。

注：这个 `timeout` 只管 event 流。**命令响应**（`bash`/`get_state`/`rpc` 等一问一答）有独立的 600s 默认超时（`_send_and_wait`），不走构造器 `timeout`，因为像 `bash` 这种命令可能跑几分钟。

## Skills

skill 是 pi 的按需能力包，以 `/skill:<name>` prompt 调用。

```python
# 流式形式，事件形状同 run()
for ev in pi.run_skill("brave-search", "latest python release notes"):
    ...

# 一次性形式（走 ask，自动重试同样生效）
text = pi.ask_skill("pdf-tools", "extract report.pdf")
```

发现可用 skill 名：走逃生口 `pi.rpc("get_commands")`，返回的 `commands` 里 `source == "skill"` 的条目 `name` 形如 `skill:<name>`。

## 状态与控制

- `get_state()` — 当前运行态快照
- `session_id` — 当前会话 id（属性）
- `log_file` — 解析后的日志文件路径（属性，`log_file=True` 时为 `<cwd>/pi-<session_id>.log`）
- `get_messages()` — 会话全部消息
- `get_session_stats()` — 累计统计
- `get_token_usage()` — token 消耗：`{tokens: {input,output,cacheRead,cacheWrite,total}, cost, contextUsage}`
- `set_model(provider, model_id)` — 切模型
- `set_thinking_level("off"|"minimal"|"low"|"medium"|"high"|"xhigh")` — 设思考档
- `bash(cmd) -> BashOutcome` — 经 agent 执行 shell，输出进入下一次 prompt 上下文
- `new_session(parent_session=None) -> bool` — 新会话（被扩展取消则返回 False）

`BashOutcome` 字段：`output`、`exit_code`、`cancelled`、`truncated`、`full_output_path`。

## 逃生口

任何没封装成方法的 RPC 命令都能用 `rpc()` 直发：

```python
pi.rpc("set_steering_mode", mode="all")
pi.rpc("compact", customInstructions="focus on code")
pi.rpc("cycle_model")
pi.rpc("get_available_models")
```

返回响应的 `data` 字段；命令返回 `success: false` 时抛 `PiCommandError`。

## 错误体系

全部继承自 `PiError`。

| 异常 | 何时抛 | 关键字段 |
|---|---|---|
| `PiProcessError` | pi 启动失败 / 异常退出 / stdin 不可写 | `exit_code`、`stderr`（尾部） |
| `PiTimeout` | 命令响应或事件流等待超时（**可重试**，见重试节） | `command`、`attempts` |
| `PiCommandError` | agent 对某命令返回 `success: false`（如 prompt 被拒） | `command`、`error_message`、`response` |
| `PiAgentError` | **run 未成功完成**：模型出错（超时/限流/5xx/overloaded）或被 abort；`ask`/`stream`/`run`/`ask_skill`/`run_skill` 都会抛 | `reason`、`text`、`raw`、`attempts` |
| `PiProtocolError` | JSONL 解析失败 / 单行超限 | — |

`PiAgentError` 四个字段：
- `.reason` — `"error"`（模型失败）或 `"aborted"`（被中断，如 `abort()`）
- `.text` — pi 的原始错误描述，如 `"529 overloaded_error: Overloaded"`、`"503 ...model_not_found..."`
- `.raw` — 原始 RPC 事件 dict
- `.attempts` — 该操作尝试了几次（`1` = 第一次就失败未重试；等于 `max_attempts` 表示重试耗尽仍失败）。用它区分「重试到底仍失败」（`attempts == max_attempts` 且 `reason == "error"`）与「fatal 未重试」（`attempts == 1`）

错误检测原理：pi 把模型失败体现为 `message_end` 里 `message.stopReason == "error"` + `errorMessage`（在 `agent_end` 之前到达）。客户端在 `_extract_error` 识别它（也兼容 `message_update` 的中途 `error` 子事件），翻译成 `PiAgentError` 抛出。

## 重试（内建、可配置、覆盖所有接口）

构造时设 `max_attempts`（默认 `1` = 不重试）。分类器 `classify_agent_error(e)` 返回 `"retry"` / `"abort"` / `"fatal"`。

**自动重试 —— `ask` / `ask_skill`**：瞬态失败按固定间隔（`retry_delay`）重试，失败尝试的半截输出丢弃，只返回成功尝试的结果。fatal 和 abort 立即抛。

```python
with PiAgent(no_session=True, max_attempts=3, retry_delay=2.0) as pi:
    answer = pi.ask(prompt)   # 429/529/overloaded/timeout 自动重试；fatal/abort 立即抛
```

**重试耗尽如何感知**：重试到底仍失败时，`_retry` 把最后一次失败的 `PiAgentError` 原样抛出，并在 `.attempts` 标注尝试次数（等于 `max_attempts`）。调用方据此区分三种结局：

```python
try:
    answer = pi.ask(prompt)
except PiAgentError as e:
    if e.reason == "aborted":
        ...                                  # 被中断：结束
    elif e.attempts >= my_max_attempts:
        ...                                  # 重试耗尽仍失败：升级/更长退避/放弃
    else:
        ...                                  # fatal 未重试：直接结束/上报
```

| 结局 | `.reason` | `.attempts` | 含义 |
|---|---|---|---|
| fatal 第一次就抛 | `error` | `1` | 不可重试错误，未重试 |
| 被 abort | `aborted` | `1` | 中断，未重试 |
| 可重试、重试耗尽 | `error` | `== max_attempts` | 重试到底仍失败 |
| 可重试、中途变 fatal | `error` | `< max_attempts` | 第 N 次出现 fatal，停止 |

**与 pi 自身 auto_retry 的协调**：pi 有自己的瞬态错误重试（`auto_retry_start`/`auto_retry_end` 事件），且**有界**（`maxRetries` 默认 3 + 请求超时 + `httpIdleTimeout`，必发 `auto_retry_end`）。当收到一个**可重试**的 `message_end(error)`（如 `Connection error.`、`529 overloaded`），客户端**不立即抛**，而是等 pi 自己重试：用 run 的 `wait` 等 `auto_retry_start`，一到就**无上限**等 `auto_retry_end`（pi 自己有界，不必额外 cap）——成功就继续消费重试后的响应，失败才抛 `PiAgentError` 让 `max_attempts` 接手重发。若 pi 不 auto_retry（auto_retry 被关），run 的空闲超时触发 `PiTimeout` → 同样交给 `max_attempts` 重试。**fatal/abort 仍立即抛**，不走这套协调。

**`PiTimeout` 也可重试**：`_retry` 同时接 `PiAgentError` 和 `PiTimeout`——`PiTimeout` 默认视为可重试（卡死/超时，重发试试）。所以 `timeout=N` 触发超时时，`max_attempts` 会重试，而不是直接放弃。

**手动重试 —— `run` / `stream` / `run_skill`**：这些是生成器，**不能自动重试**（已 yield 出去的事件收不回，中途重试会导致输出重复/错乱）。用 `pi.should_retry(e)`——即 `ask` 用的同一套配置分类器——套自己的消费循环：

```python
with PiAgent(no_session=True, max_attempts=3) as pi:
    for attempt in range(1, 5):
        try:
            for chunk in pi.stream(prompt):
                print(chunk, end="", flush=True)
            break
        except PiAgentError as e:
            if attempt < 4 and pi.should_retry(e):
                continue   # 从头再来
            raise
```

也可直接用包级函数分类：

```python
from pi_rpc_client import classify_agent_error

try:
    answer = pi.ask(prompt)
except PiAgentError as e:
    match classify_agent_error(e):
        case "abort": ...    # 被中断：结束
        case "retry": ...    # 瞬态：重试（或交给 max_attempts）
        case "fatal": raise  # auth/invalid/not-found
```

**分类器关键不变式**：fatal 关键词（`model_not_found`、`authentication`、`invalid_request`…）**先于** retry 检查，所以 `503 {...model_not_found...}` 会被正确判为 fatal，而不是被外层 503 误判成可重试。

| `.reason` | `.text` 示例 | 决策 |
|---|---|---|
| `error` | `529 overloaded_error: Overloaded` | retry |
| `error` | `429 rate_limit_error: ...` | retry |
| `error` | `503 Service Unavailable` | retry |
| `error` | `Connection error.` / `connection refused` / `fetch failed` | retry |
| `error` | `503 {...model_not_found...}` | **fatal**（关键词优先） |
| `error` | `401 authentication_error: ...` | fatal |
| `error` | `400 invalid_request_error: ...` | fatal |
| `aborted` | *(空)* | abort（不重试） |
| `error` | *(未知)* | fatal（保守） |

## 日志

内建日志系统，记录 agent 返回的必要信息。库默认静默（`NullHandler`），通过 `configure()` 或构造参数 `log_level` / `log_file` 开启。日志器名 `pi_rpc_client`。

```python
from pi_rpc_client import PiAgent, configure

configure("INFO", file="pi.log")   # stderr + 文件，幂等
# 或：PiAgent(no_session=True, log_level="DEBUG", log_file="pi.log")
```

各级记录内容：

| 级别 | 记录内容 |
|---|---|
| INFO | 进程启动（cli/model/cwd/trust）、每次 run、工具调用（名+参数）、工具结果（tool+ok/error+大小）、run 结束、会话切换 |
| WARNING | 命令被拒（`success: false`）、重试、丢弃的坏行、游离响应 |
| ERROR | pi 进程意外退出（带 stderr 尾）、run 失败（reason/text）、超时 |
| DEBUG | 每条命令发送 + 响应（含耗时 ms）、每条原始事件类型 |

正常 `close()` 触发的进程退出记为 DEBUG（不当作错误），只有意外退出才记 ERROR。`configure()` 设 `propagate=False` 避免向 root 重复输出；要自定义接 handler 可直接操作 `get_logger()`。

## 架构简述

- **传输层** `transport.py`：拉起 `pi --mode rpc` 子进程；后台 reader 线程按**严格 LF JSONL**（只按 `\n` 切、剥 `\r`，不按 U+2028/U+2029 切）解帧 stdout，dict 入 `inbox` 队列；stderr 线程累积尾部用于错误诊断。单行上限 16 MiB 防爆内存。
- **调度层**：dispatch 线程从 `inbox` 取每条消息路由——`response` 按请求 id 投递给对应 pending slot；其它事件记日志后转发给当前活跃 run 的邮箱（`_current_sink`）。进程退出时置 `_exit_error` 并唤醒所有等待者。
- **客户端层** `agent.py`：`_send_and_wait` 给每条命令生成唯一 `id`、写 stdin、阻塞等响应；`run` 注册单一 sink（单 run 守卫：同时只允许一个活跃 run，并发再调会显式报错），消费 sink 时先 `_extract_error` 检测失败→抛 `PiAgentError`，否则 `_translate` 翻译成扁平 `Event`。
- **重试层** `retry.py`：`classify_agent_error` 纯函数分类；`PiAgent._retry` 包裹 `ask`/`ask_skill`，`should_retry` 供流式方法手动复用同一策略。

## 示例

`examples/` 下：
- `ask.py` — 最小一问一答
- `stream.py` — 流式打印
- `drive_task.py` — 驱动干活并观察工具调用
- `skill.py` — 按名调 skill
- `sessions.py` — 获取会话 id/文件、跨进程恢复（`--session` 与 `switch_session`）
- `log_demo.py` — 日志系统演示（`configure` / `log_level` / `log_file`）
- `error_handling.py` — 内建自动重试 + 流式手动重试 + fatal 不重试的完整演示

## 测试

```bash
.venv/bin/python -m pytest tests/ -q
```

含 JSONL 解帧、协议路由、ask/stream/run、skill、错误抛出、重试（FLAKY 恢复 / fatal 不重试 / abort 不重试 / 重试耗尽 / 自定义分类器 / 流式手动重试）、分类器用例表。
