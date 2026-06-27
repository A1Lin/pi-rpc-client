# pi-rpc-client 设计文档

## 1. 项目概述

pi-rpc-client 是 [pi coding agent](https://github.com/earendil-works/pi-coding-agent) RPC 模式（`pi --mode rpc`）的 Python 客户端。通过子进程拉起 pi，以 JSONL 协议交互，封装成一套同步、好用的 API。

- **语言**：Python ≥ 3.10
- **依赖**：零运行时依赖（仅 stdlib）
- **实测**：pi 0.73.x（0.80+ 新特性如 `--approve` 也兼容）
- **同步模型**：阻塞调用 + 后台读线程（非 asyncio，用户可用 `run_in_executor` 包装）

---

## 2. 架构分层

```
┌──────────────────────────────────────────┐
│              调用方线程                   │
│  ask / stream / run / bash / rpc / ...   │
│        ↓ _send_and_wait                  │
│        ↓ _consume_sink                   │
├──────────────────────────────────────────┤
│           dispatch 线程（后台）           │
│  inbox → 路由:                           │
│    response → _pending slot（按 id）     │
│    event → _current_sink + _log_event    │
├──────────────────────────────────────────┤
│  reader 线程        stderr 线程           │
│  stdout → JSONL    stderr → deque        │
│  → inbox queue                              │
├──────────────────────────────────────────┤
│         AgentTransport（subprocess）      │
│  pi --mode rpc [options]                 │
└──────────────────────────────────────────┘
```

### 2.1 传输层（`transport.py`）

- **子进程管理**：`AgentTransport` 用 `subprocess.Popen` 拉起 pi，`stdin=PIPE / stdout=PIPE / stderr=PIPE`，`bufsize=0`。
- **严格 LF JSONL 解帧**：`JsonlDecoder` 仅按 `\n` 切分、剥 `\r`，**不按 U+2028/U+2029 切**（pi 文档明确警告 `readline` 会切 Unicode 分隔符，破坏 JSON 字符串）。单行上限 16 MiB 防 OOM。
- **reader 线程**：`proc.stdout.read(65536)` → `JsonlDecoder.feed` → dict 入 `inbox`（无界 `queue.Queue`）。EOF 时塞 `__eof__` 哨兵。
- **stderr 线程**：按行读 stderr → `deque(maxlen=200)`，用于错误诊断。
- **单线程写入**：`transport.write` 直接 `proc.stdin.write` + `flush`，**无锁**（单调用方线程契约）。
- **stop**：关 stdin → `wait(1.5s)` → `terminate` → `wait(1.5s)` → `kill`。

### 2.2 调度层（`agent.py` `_dispatch_loop` / `_dispatch`）

dispatch 线程从 `inbox` 取每条消息：
- `response`：按 `id` 从 `_pending` pop 对应 slot，投递响应。
- 其它事件：`_log_event` 记日志 → 投递到 `_current_sink`（当前活跃 run 的邮箱）。
- EOF：`_closed=True` → DEBUG（正常关闭）；否则 ERROR + `_exit_error` + `_fail_all` 唤醒所有等待者。

### 2.3 两套交接队列

| | `_pending` | `_current_sink` |
|---|---|---|
| 关联键 | 请求 id（1:1） | 无（当前唯一活跃 run） |
| 内容 | 命令 `response` | agent 事件流 |
| 模式 | 一次性 pop | 流式，到 `agent_end` |
| 消费者 | `_send_and_wait` | `_consume_sink` |

---

## 3. 并发契约

- **单调用方线程**：一个 `PiAgent` 由单一线程驱动。公开方法不得从多线程并发调用——stdin 写未做串行化。
- **后台线程**：reader、stderr、dispatch 三个 daemon 线程。
- **单 run 守卫**：`_current_sink` 同时至多一个活跃 run（`run()` 入口 check-and-set，并发再调显式报错）。pi 本身单 turn 串行，不支持并发 run。
- **`abort()`**：由驱动 run 的同一线程发，或等 run 返回后再发。

---

## 4. 公开 API

### 4.1 构造参数

```python
PiAgent(
    cli="pi",                # 可执行文件名或绝对路径
    model=None,              # 如 "anthropic/claude-sonnet-4"
    provider=None,
    cwd=None,
    env=None,
    no_session=False,        # 不持久化会话
    session_dir=None,
    name=None,               # 会话显示名
    trust="ask",             # 项目信任："always"|"never"|"ask"（pi 0.80+ → --approve/--no-approve）
    extra_args=(),           # 透传给 pi CLI
    timeout=120,             # per-event 空闲超时（秒）；ask/run 传 timeout=None 关闭
    max_attempts=1,          # ask/ask_skill 尝试次数（1=不重试）
    retry_delay=2.0,         # 重试间隔（秒，固定）
    log_level=None,          # 开日志
    log_file=None,           # True=按 session_id 自动命名(cwd下) / str=精确路径
)
```

### 4.2 对话方法

| 方法 | 返回 | 说明 |
|---|---|---|
| `ask(message)` | `str` | 阻塞到完成，返回 assistant 文本。自动重试瞬态错误。 |
| `stream(message)` | `Iterator[str]` | yield 文本增量。不自动重试。 |
| `run(message)` | `Iterator[Event]` | 结构化事件。不自动重试。 |
| `abort()` | `None` | 中断当前 run。 |

- `ask` / `stream` 建在 `run` 之上：`run` 是原语（发 prompt → 翻译事件 → `agent_end` 结束）；`ask` = `run` 取 text + `_retry`；`stream` = `run` 只 yield text。
- `Event` 字段：`kind`（text/thinking/tool_call/tool_result/done）、`text`、`tool`、`args`。

### 4.3 Skills

| 方法 | 返回 | 说明 |
|---|---|---|
| `run_skill(name, args=None)` | `Iterator[Event]` | `/skill:<name> [args]`，同 `run` |
| `ask_skill(name, args=None)` | `str` | 同上，走 `ask`（自动重试） |

### 4.4 状态与控制

- `get_state()` — 运行态快照
- `session_id` — 属性，启动后自动拉取，`new_session()` 后刷新
- `log_file` — 属性，解析后的日志文件路径
- `get_messages()` / `get_session_stats()` / `get_token_usage()`
- `set_model(provider, model_id)` / `set_thinking_level(level)`
- `bash(cmd) -> BashOutcome` — 经 agent 执行 shell
- `new_session(parent_session=None) -> bool`

### 4.5 逃生口

`rpc(command, **fields) -> dict` — 发任意 RPC 命令，返回 `data`，`success:false` 抛 `PiCommandError`。

### 4.6 重试策略

- `should_retry(e) -> bool` — 公开方法，供流式方法手动重试用。
- `classify_agent_error(e)` — 包级函数，返回 `"retry"` / `"abort"` / `"fatal"`。

---

## 5. timeout 语义

- **`timeout=N`**（per-event 空闲超时）：连续 N 秒无事件 → `PiTimeout`（抓真卡死）。
- **`timeout=None`**：不设空闲超时，阻塞到 run 结束（长思考/推理模型用——模型可能长时间不流式产出 token 但仍在工作）。
- **不传** → 用构造器默认（120s）。
- 用哨兵 `_UNSET` 区分"用默认"和"显式 None"。

**命令响应**（`_send_and_wait`）有独立的 600s 默认超时（`_DEFAULT_COMMAND_TIMEOUT`），不走构造器 `timeout`——`bash` 等命令可能跑几分钟。

**`PiTimeout` 可重试**：`_retry` 同时接 `PiAgentError` 和 `PiTimeout`；`PiTimeout` 默认 `should_retry=True`（卡死/超时，重发试试）。

---

## 6. 错误体系

全部继承 `PiError`。

| 异常 | 何时抛 | 关键字段 |
|---|---|---|
| `PiProcessError` | pi 启动失败/退出/stdin 不可写 | `exit_code`、`stderr` |
| `PiTimeout` | 事件流空闲超时 / 命令响应超时（**可重试**） | `command`、`attempts` |
| `PiCommandError` | agent 返回 `success:false` | `command`、`error_message` |
| `PiAgentError` | run 未成功完成（模型出错/abort） | `reason`、`text`、`raw`、`attempts` |
| `PiProtocolError` | JSONL 解析失败 | — |

`PiAgentError`：
- `.reason` — `"error"`（模型失败）或 `"aborted"`（中断）
- `.text` — pi 原始错误描述（如 `"Connection error."`、`"529 overloaded_error: Overloaded"`）
- `.raw` — 原始 RPC 事件 dict
- `.attempts` — 尝试次数（1=第一次就失败；`==max_attempts`=重试耗尽）

**错误检测**（`_extract_error`）：pi 把模型失败体现为 `message_end` 里 `stopReason=="error"` + `errorMessage`（在 `agent_end` 之前到达）。客户端在 `_consume_sink` 识别它并抛 `PiAgentError`。

---

## 7. 重试与 pi auto_retry 协调

### 7.1 分类器（`classify_agent_error`）

基于 `.reason` 和 `.text`（小写化后匹配关键词，**大小写不敏感**）：

1. `reason=="aborted"` → `"abort"`（不重试）
2. fatal 关键词（`model_not_found`/`authentication`/`invalid_request`/...）→ `"fatal"`
3. 开头 HTTP 状态码：400/401/403/404/422 → fatal；429/500/502/503/504/529 → retry
4. retry 关键词（`overloaded`/`rate_limit`/`timeout`/`connection error`/`connection refused`/`network error`/`fetch failed`/...）→ `"retry"`
5. 未知 → `"fatal"`（保守）

**fatal 关键词先于 retry 检查**：`503 {...model_not_found...}` 判 fatal（不是 503 重试）。

### 7.2 客户端 `_retry`（`ask`/`ask_skill`）

- `max_attempts=N` → N 次尝试（1 原始 + N-1 重试）。
- 固定间隔 `retry_delay`（非指数退避——pi 自己的 auto_retry 已有指数退避，客户端不重复）。
- 接 `(PiAgentError, PiTimeout)`；`should_retry` 决定是否重试。
- `attempts` 字段标注第几次。

### 7.3 与 pi auto_retry 的协调（`_consume_sink` 的 defer 机制）

pi 有自己的 auto_retry（`auto_retry_start`/`auto_retry_end`，`maxRetries` 默认 3 + 请求超时 + `httpIdleTimeout` 5min，**有界**，必发 `auto_retry_end`）。

**defer 逻辑**：收到**可重试** `message_end(error)` 时**不立即抛**，压入 `deferred`，继续消费：
- `auto_retry_start` → `awaiting_end=True`（挂起空闲超时，等 `auto_retry_end`，无 cap——pi 有界）
- `auto_retry_end(success)` → 清 defer，继续消费 pi 重试后的响应（**不重发**）
- `auto_retry_end(fail)` → 抛 `PiAgentError` → `_retry` 接手重发
- `agent_end` 在 defer 期间 → 抑制 `done`（pi 可能 ordering-B：auto_retry 在 agent_end 之后才来）
- pi 不 auto_retry → run 空闲超时 → `PiTimeout` → `_retry`

**fatal/abort** → 立即抛，不 defer。

**多次 auto_retry**：pi 每次重试发一个 `auto_retry_start`，中间失败的 `message_end(error)` 重新 defer，只有最终一个 `auto_retry_end` 一锤定音。

### 7.4 `_retry` vs pi auto_retry 的分工

- **pi auto_retry**（默认开）：pi 自己重试瞬态错误（最多 3 次）。成功 → 客户端继续；耗尽 → 客户端 `_retry` 接手。
- **客户端 `_retry`**：pi 耗尽或没 auto_retry 时，客户端重发 prompt。`max_attempts` 控制客户端重试次数。
- **两套独立、相乘**：客户端 N 次 × pi (1+maxRetries) 次 = 总 LLM 调用。设 `max_attempts` 时注意这个乘积。

---

## 8. 会话管理

- **`session_id` 属性**：启动后自动拉取（`get_state()["sessionId"]`），`new_session()` 后刷新。best-effort（失败记 WARNING，不阻断）。
- **持久化会话**：不设 `no_session` → pi 写 `.jsonl` 文件。`get_state()["sessionFile"]` 取路径。
- **恢复**：`PiAgent(extra_args=["--session", path])`（启动时）或 `pi.rpc("switch_session", sessionPath=path)`（运行时）。`--continue/-c` 恢复 cwd 最近会话。
- **`no_session=True`**：临时会话，无文件，不可恢复。

---

## 9. 日志系统（`log.py`）

- 命名 logger `pi_rpc_client`，默认 `NullHandler`（库静默）。
- `configure(level, *, stream=True, file=None)` — 幂等配置 stderr/文件 handler。
- 构造参数 `log_level` / `log_file` → `start()` 时调 `configure`。
- `propagate=False` 避免向 root 重复输出。

**各级记录**：

| 级别 | 内容 |
|---|---|
| INFO | 进程启停、每次 run、工具调用/结果、run 结束、会话切换 |
| WARNING | 命令被拒、重试、丢弃坏行 |
| ERROR | pi 进程意外退出（带 stderr）、run 失败（reason/text） |
| DEBUG | 每条命令发送+响应（含耗时 ms）、每条原始事件 |

**正常 close** → DEBUG（不当错误）；**意外退出** → ERROR。

---

## 10. trust 参数（pi 0.80+）

- `"ask"`（默认）：不发 flag，让 pi 全局设置/弹框决定。
- `"always"` → `--approve`：本次信任。
- `"never"` → `--no-approve`：本次不信任。
- 0.73.1 无此特性，`--approve` 会被拒（`PiProcessError`）。

---

## 11. 已明确砍掉的设计

- **`on_event` 回调**：被日志系统取代（`_log_event` 覆盖可观测性，`run()` Event 流覆盖结构化反应）。
- **`_handle_extension_ui`**：pi 0.73.1 无内置弹框，不处理扩展 UI 请求。
- **`list_skills`**：用 `rpc("get_commands")` 逃生口代替。
- **`get_last_assistant_text`**：用 `rpc("get_last_assistant_text")` 代替。
- **`Event.raw`/`BashOutcome.raw`/`Event.tool_call_id`/`Event.is_error`**：无人使用，投机性逃生口。
- **`run(images=...)`**：无图片输入需求。
- **`retry_backoff` 参数**：固定间隔即可（pi 自己有指数退避）。
- **`_stdin_lock`**：单线程契约下无并发写。
- **`_AUTO_RETRY_SETTLE` / grace 超时**：pi auto_retry 有界，不需要客户端额外 cap；pi 不 auto_retry 时回退到 run 的 `timeout`。
- **`_AUTO_RETRY_END_GRACE`**：pi 必发 `auto_retry_end`，cap 冗余。
- **autouse test fixture（fast-grace）**：fake 不真实才需要；fake 改为发 auto_retry 后不需要。
- **"pi resumed → 清 defer"（message_start/turn_start/agent_start）**：pi 恢复必然发 `auto_retry_end(success=true)`，靠 message_start 清 defer 是错的（多次重试时每次 message_start 都误清）。
- **并发 run 支持**：pi 单 turn 串行，不支持。
- **async 接口**：同步模型，用户自行 `run_in_executor`。

---

## 12. 测试

- `tests/conftest.py`：fake pi 脚本（纯 Python，模拟 RPC 协议）+ launcher fixture。
- `tests/test_client.py`：ask/stream/run、skill、bash、session_id、错误抛出、重试（FLAKY/auto_retry 多次/耗尽/fatal/abort/timeout 重试/timeout=None 长静默）、分类器。
- `tests/test_retry.py`：`classify_agent_error` 用例表（13+ 例，含 `503{model_not_found}`→fatal、`Connection error`→retry、aborted→abort）。
- `tests/test_jsonl.py`：LF 解帧、U+2028 不切、跨 chunk、超长行。
- `tests/test_logging.py`：进程启停、命令/响应、工具调用/结果、run 失败、重试、命令被拒、log_file。
- 67 测试，ruff clean。

---

## 13. 文件结构

```
pi_rpc_client/
├── pyproject.toml
├── DESIGN.md               ← 本文档
├── README.md
├── examples/
│   ├── ask.py              # 一问一答
│   ├── stream.py           # 流式
│   ├── drive_task.py       # 驱动干活 + 手动重试
│   ├── skill.py            # 调 skill
│   ├── sessions.py         # 会话恢复
│   ├── log_demo.py         # 日志演示
│   └── error_handling.py   # 重试/分类器深度演示
├── src/pi_rpc_client/
│   ├── __init__.py         # 导出 + NullHandler
│   ├── agent.py            # PiAgent 主类
│   ├── errors.py           # 异常体系
│   ├── log.py              # configure / get_logger
│   ├── retry.py            # classify_agent_error
│   └── transport.py        # AgentTransport + JsonlDecoder
└── tests/
    ├── conftest.py         # fake pi + 共享 fixture
    ├── test_client.py
    ├── test_retry.py
    ├── test_jsonl.py
    └── test_logging.py
```
