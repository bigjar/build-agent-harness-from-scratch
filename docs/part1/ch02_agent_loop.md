# 第 2 章：从 100 行代码开始：Agentic Loop、SSE 流式拼装与事件流状态机

> **本章配套源码**：[code/mini_harness/protocol.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/protocol.py) · [code/mini_harness/loop.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/loop.py) · [code/mini_harness/provider.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/provider.py) · [code/tests/test_part1_core.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py)

---

## 引子：一个 10 行 `while True` 上线第一天收到的 5 张“病危通知单”

全网 90% 的 Agent 入门教程，都会用下面这段看起来干净利落的 10 行代码宣布“恭喜你，你造出了一个 AI Agent”：

```python
while True:
    resp = llm.chat(messages, tools)
    messages.append(resp)
    if not resp.tool_calls:
        print(resp.text)
        break
    for tc in resp.tool_calls:
        messages.append(run_tool(tc))
```

如果你真把这 10 行代码发给团队同事试用了半天，不用等到下班，你的工单系统里就会塞满 5 张极其真实的“病危通知单”：

1. **【P0 崩溃】流式 Tool Call 拼出半截 JSON，直接炸 `JSONDecodeError`**：开了 `stream=True` 想让用户看到打字机效果，结果服务端把工具参数拆成了 4 个 TCP 分片——第 1 片是 `'{"pa'`，第 2 片是 `'th":"app.py"}'`，甚至两个工具的分片交错飞过来，天真的解析器当场暴毙；
2. **【P0 死锁】用户插了一句话，整个会话永久报 HTTP 400**：Agent 正在跑两个工具 `c1` 和 `c2`，用户中途敲了句“别查测试文件了”，你的代码把这条 `user` 消息插在了 `assistant(tool_calls=[c1, c2])` 和 `tool(c2)` 之间——结果接下来每一次调用 API 全部返回 `HTTP 400: missing tool_call_id`，整段对话彻底报废；
3. **【P1 事故】按下 `Ctrl-C` 想停掉 Agent，顺手把后台 `uvicorn` 开发服务器也杀死了**：粗暴强杀进程不仅把正在写的文件拦腰截断，还顺带团灭了正在后台跑着的服务；
4. **【P1 架构死胡同】前端同事来求接入 VS Code 插件，你发现内核写满了 `print()` 和 `input()`**：为了上 IDE 和 Web，不得不把核心逻辑复制粘贴改写三份，从此陷入“修一个 Bug 改三处”的地狱；
5. **【P2 财务惊魂】模型陷入自我怀疑死循环，连跑 87 步把测试额度直接烧穿**：因为你的 `while True` 压根没有步数护栏、没有终态状态机，也没有成本账本。

本章的目标，就是逐一拆弹——用**零框架、约 200 行可读性拉满的纯 Python**，把脆弱的 `while True` 锻造成真正配得上生产的**事件驱动异步状态机（Event-Driven Async Agentic Loop）+ 真实 SSE 流式拼装器**，最后再去翻开 `codex-rs` 真实源码，看看一线大厂在最极端的竞态边界上是怎么处理的。

---

## 2.1 厨房与前厅分离：Submission / Event 双通道协议

要彻底治好“核心代码写死 `print()` 和 `input()`”的架构顽疾，只需要记住一个极其好懂的比喻——**餐厅的前厅与后厨**：

- **后厨（`AgentLoop` 内核）**：只管专心炒菜（推理循环、调用工具、维护消息不变量），**绝对不许跑到前厅跟客人喊话（`print`）或伸手收钱（`input`）**；
- **传菜单（入站 `Submission`）**：不管客人是在终端敲键盘、在 VS Code 点按钮、还是手机远程发消息，统一转成标准化的 `Submission`（开启新 Turn `user_turn`、中途改口味 `steer`、退菜 `cancel`）递进后厨；
- **出菜铃（出站 `Event`）**：后厨每完成一个关键动作，按响带严格递增单号 `seq` 的出菜铃（`turn.started`、`assistant.text_delta`、`tool.started`、`tool.finished`、`turn.completed`）。前厅爱用彩色 TUI 渲染、爱推 WebSocket 给浏览器、还是爱写进 JSONL 审计日志，后厨一概不管！

```mermaid
flowchart LR
    subgraph Front["前厅（任意 UI / 客户端）"]
        CLI["终端 CLI / TUI"]
        IDE["IDE 插件"]
        WEB["Web / 手机端"]
    end
    subgraph Core["后厨（AgentLoop 运行时内核）"]
        SQ["入站 Submission<br/>user_turn / steer / cancel"]
        SM["异步状态机<br/>维护 history 与不变量"]
        EQ["出站 Event 流<br/>seq=1, 2, 3... 有序不可变"]
        SQ --> SM --> EQ
    end
    Front -->|"提交指令"| SQ
    EQ -->|"订阅渲染 / 落盘 Trace"| Front
```

在 [`code/mini_harness/protocol.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/protocol.py) 中，我们把整套出站事件浓缩为 10 个语义清晰的枚举值，所有事件均为不可变对象（`@dataclass(frozen=True)`）并携带单调递增序号 `seq`：

```python
class EventType(str, Enum):
    TURN_STARTED = "turn.started"
    STEP_STARTED = "step.started"
    TEXT_DELTA = "assistant.text_delta"
    ASSISTANT_MESSAGE = "assistant.message"
    TOOL_CALL_STARTED = "tool.started"
    TOOL_CALL_FINISHED = "tool.finished"
    STEERING_INJECTED = "turn.steering_injected"
    TURN_CANCELLED = "turn.cancelled"
    TURN_COMPLETED = "turn.completed"
    ERROR = "error"
```

!!! tip "为什么每条 `Event` 都必须带单调递增的 `seq`？"
    在本机 CLI 里你感觉不到它的价值；但只要有一天你把 Harness 搬到第 15 章的 WebSocket/IDE 或第 16 章的手机远程弱网里，网络断线重连后前端一句“我最后收到的是 `seq=42`，请把 `43` 之后的事件补发给我”，就能在 $O(1)$ 内做到零丢包、零乱序的无损续传！

---

## 2.2 协议红线：永不违背的“工具调用配对不变量”

前面“病危通知单 #2”里的 HTTP 400 死亡循环，几乎每个写过 Agent 的人都踩过至少一次。它的根因极其简单，却极其致命——**工具调用配对不变量（Tool-Call Pairing Invariant）**：

> 只要消息列表里出现了一条包含 $k$ 个工具调用的 `ASSISTANT(tool_calls=[c_1, ..., c_k])`，紧跟在它后面的**连续 $k$ 条消息**，**必须且只能是**对应 `tool_call_id = c_1..c_k` 的 `TOOL` 消息！

对比一下**合法序列**与**瞬间触发 HTTP 400 的非法序列**：

```text
✅ 合法消息序列（API 开心放行）：
  [0] SYSTEM    "You are a careful software engineering agent."
  [1] USER      "Fix auth.py"
  [2] ASSISTANT tool_calls=[c1(read_file), c2(grep)]
  [3] TOOL      tool_call_id="c1"  output="..."
  [4] TOOL      tool_call_id="c2"  output="..."
  [5] USER      "[User Steering] 别动测试文件"      <-- 全部工具结果归位后，安全插入！

❌ 非法序列 A（中途插话拆散配对 -> HTTP 400！）：
  [2] ASSISTANT tool_calls=[c1, c2]
  [3] TOOL      tool_call_id="c1"
  [4] USER      "[User Steering] 别动测试文件"      <-- 💣 c2 还没回就硬塞 USER！
  [5] TOOL      tool_call_id="c2"

❌ 非法序列 B（执行 c2 时抛异常未捕获或被强杀 -> 孤儿 c2 -> 永久 HTTP 400！）：
  [2] ASSISTANT tool_calls=[c1, c2]
  [3] TOOL      tool_call_id="c1"
  [4] USER      "你刚才卡住了，继续吧"               <-- 💣 少了 c2 的 TOOL 响应，整段会话废了！
```

怎么从代码结构上**100% 杜绝**这两类惨案？我们在 `mini_harness` 里立下了三条铁律：

1. **工具绝不裸抛异常出循环**：哪怕工具名不存在、参数缺字段或执行抛了 `ZeroDivisionError`，第 4 章的 `ToolRegistry` 也会把它稳稳包成 `ToolResult(call_id=tc.id, ok=False, ...)`，保证**发出去 $k$ 个请求，必回 $k$ 条结果**；
2. **Steering 排队延后注入**：用户运行中调用 `loop.steer(...)` 时，消息先进入异步队列 `_steering_queue`，**绝不直接 `history.append()`**！只有等当前批次全部 `ToolResult` 全部落袋、准备进入下一轮 `step` 调用模型前，才一次性排空注入；
3. **取消只发生在干净检查点**：`loop.cancel()` 置位标志后，等待当前原子步骤结束、在下一轮 `step` 入口退出，保证磁盘和内存里的历史永远处于合法闭合态。

---

## 2.3 真实报文破案：SSE 流式传输与碎片化 Tool Call 拼装

现在我们直面“病危通知单 #1”——**真实的流式传输（Server-Sent Events, SSE）到底长什么样，为什么新手手写解析器十个有九个翻车？**

当你向 OpenAI / DeepSeek 兼容接口发送 `"stream": true, "stream_options": {"include_usage": true}` 时，服务器吐回来的**绝不是**规整的完整 JSON，而是一连串随时可能被 TCP 窗口拦腰斩断的行文本：

```text
: keep-alive comment
data: {"model":"gpt-4.1-mini","choices":[{"delta":{"content":"Let me "}}]}
data: {"choices":[{"delta":{"content":"check two files."}}]}
data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_a","function":{"name":"read_file","arguments":"{\"pa"}}]}}]}
data: {"choices":[{"delta":{"tool_calls":[{"index":1,"id":"call_b","function":{"name":"grep","arguments":"{\"pattern\":\"def"}}]}}]}
data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"th\":\"app.py\"}"}}]}}]}
data: {"choices":[{"delta":{"tool_calls":[{"index":1,"function":{"arguments":" add\"}"}}]}}]}
data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}
data: {"choices":[],"usage":{"prompt_tokens":500,"completion_tokens":42,"prompt_tokens_details":{"cached_tokens":400}}}
data: [DONE]
```

请拿放大镜看这短短 10 行真实报文里暗藏的 **5 个魔鬼细节**，漏掉任何一个线上都会炸锅：

1. **心跳注释行**：`: keep-alive comment` 以冒号开头，不是报错，必须静默跳过；
2. **工具参数被任意切碎**：`{"path":"app.py"}` 被生生切成了 `"{\"pa"` 和 `"th\":\"app.py\"}"` 两半，只有拼完整个流才能 `json.loads()`；
3. **多工具分片交错到达**：`index=0`（`read_file`）和 `index=1`（`grep`）的碎片交替飞过来，而且**后续分片里不再重复携带 `id` 和 `function.name`**！你必须按 `index` 建哈希桶分别累加；
4. **账单藏在空 `choices` 的尾包里**：倒数第 2 行的 `choices` 是空数组 `[]`，如果你一看到 `if not choices: continue` 就跳过，就会把最珍贵的 `prompt_tokens` 和 `cached_tokens` 全部丢掉！
5. **半路断流产生残缺 JSON**：如果因为触发 `max_tokens` 或网络抖动，流在 `{"path":"a.py` 处戛然而止，直接 `json.loads()` 抛异常会把整个 Agent 炸死——正确做法是把解析错误包装成结构化字典交给 `ToolRegistry`，让模型下一轮收到明确报错后自己重发合法参数！

来看 [`code/mini_harness/provider.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/provider.py) 中我们用纯 Python 标准库实现的 `SSEStreamAssembler` 如何优雅吃下全部 5 个坑：

```python
for tc_delta in delta.get("tool_calls") or []:
    idx = int(tc_delta.get("index", 0))
    acc = self._tool_acc.setdefault(idx, _ToolCallAccumulator())
    if tc_delta.get("id"):
        acc.id = tc_delta["id"]
    fn = tc_delta.get("function") or {}
    if fn.get("name"):
        acc.name += fn["name"]
    if fn.get("arguments"):
        acc.arg_chunks.append(fn["arguments"])
```

以及流结束时的容错收口（`finalize()`）：

```python
for idx in sorted(self._tool_acc):
    acc = self._tool_acc[idx]
    raw_args = "".join(acc.arg_chunks).strip() or "{}"
    try:
        parsed_args = json.loads(raw_args)
        if not isinstance(parsed_args, dict):
            parsed_args = {"_raw_value": parsed_args}
    except json.JSONDecodeError as exc:
        # 绝不炸毁主循环！把残缺 JSON 透传给 ToolRegistry 触发模型自愈
        parsed_args = {"_json_parse_error": str(exc), "_raw_arguments": raw_args}
    tool_calls.append(ToolCall(id=acc.id or f"call_{idx}", name=acc.name, arguments=parsed_args))
```

在 [`code/tests/test_part1_core.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py) 的 `test_sse_stream_assembler_reassembles_fragmented_interleaved_tool_calls` 中，我们把上面那段 10 行真实报文原封不动喂进 `SSEStreamAssembler`，逐一断言：
- 文本实时触发 2 次 `on_text_delta` 回调（`"Let me "` + `"check two files."`）；
- 交错分片被精准拼回 `read_file({"path": "app.py"})` 和 `grep({"pattern": "def add"})`；
- 尾包 `cached_tokens=400` 完整入账；
- 故意喂入截断的半截 JSON `{"path":"a.py`，断言不会崩进程，而是稳稳输出 `_json_parse_error`！

---

## 2.4 状态机全貌：`AgentLoop.run_turn()` 的四条终态路径

把协议、配对不变量、SSE 流式回调、协作取消与运行中引导全部装配进 [`code/mini_harness/loop.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/loop.py)，整套引擎就是一个一眼望穿的有限状态机：

```mermaid
stateDiagram-v2
    [*] --> TurnStarted: 收到 Submission(user_turn)
    TurnStarted --> StepCheck: step = 1 .. max_steps
    StepCheck --> Cancelled: _cancel_event 已置位（干净检查点）
    StepCheck --> DrainSteering: 排空 _steering_queue 注入历史
    DrainSteering --> StreamModel: provider.complete(history, tools, on_text_delta)
    StreamModel --> TurnCompleted: tool_calls 为空（自然终止）
    StreamModel --> BatchTools: 存在 tool_calls
    BatchTools --> StepCheck: 全部 ToolResult 原子追加完毕
    StepCheck --> MaxStepsExceeded: 超过 max_steps 预算上限
    Cancelled --> [*]
    TurnCompleted --> [*]
    MaxStepsExceeded --> [*]
```

这个状态机只有**四种清晰、可预期、绝不含糊的终态**（`TurnResult.status`）：

| 终态 | 触发条件 | 历史是否保证合法？ | 下一步建议 |
| :--- | :--- | :--- | :--- |
| `completed` | 模型自然回复且 `tool_calls == []` | ✅ 完整合法 | 展示最终回复与 Token/Cache 账本 |
| `cancelled` | 收到 `loop.cancel()` 并在干净步边界退出 | ✅ 完整合法 | 保留已有进展，等待用户补充新指令 |
| `max_steps` | 触及 `LoopConfig.max_steps` 安全天花板 | ✅ 完整合法 | 发射 `ERROR(max_steps_exceeded)`，防失控烧钱 |
| `error` | 底层 Provider 耗尽重试仍遭遇硬故障（如 401） | ✅ 完整合法 | 保留崩溃前最后健康快照供排查 |

再注意 `run_turn()` 中一个贴近实战的细节——**运行中实时纠偏（Mid-Turn Steering）**：

```python
# 仅在上一批全部 ToolResult 归位后、发起下一步推理前排空引导队列
for steer_msg in self._drain_steering():
    self.history.append(
        Message(
            role=Role.USER,
            content=f"[User Steering] {steer_msg}",
            metadata={"steering": True},
        )
    )
    await self._emit(events, tid, EventType.STEERING_INJECTED, content=steer_msg)
```

以前用户看到 Agent 第 2 步开始跑偏，只能按 `Ctrl-C` 重开一局，前面积攒的 15,000 Token 缓存全部作废；有了 Steering 机制，你在工具执行间隙轻飘飘补一句“别改前端，只看 `backend/`”，Agent 下一步立刻丝滑转向，**而且前方全部 KV Prompt Cache 100% 保留命中！**

---

## 2.5 源码级工业解剖：翻开 `codex-rs/protocol/src/protocol.rs` 看四个神级设计

纸上得来终觉浅。既然我们手头就有 OpenAI 生产级 Rust Coding Agent **Codex (`codex-rs`)** 的真实架构，让我们直接翻开它的协议定义核心 `codex-rs/protocol/src/protocol.rs`，品味四个只有真在百万级用户场景里被毒打过才会写出来的神级设计：

### 细节 1：为什么 `Op::Interrupt` 故意“不杀”后台终端？

在 `codex-rs/protocol/src/protocol.rs` 的 `pub enum Op` 中，最顶部两条指令写得耐人寻味：

```rust
pub enum Op {
    /// Abort current task without terminating background terminal processes.
    /// This server sends `EventMsg::TurnAborted` in response.
    Interrupt,
    ...
    /// Terminate all running background terminal processes for this thread.
    /// Use this when callers intentionally want to stop long-lived background shells.
    CleanBackgroundTerminals,
}
```

**为什么把“中断当前思考”和“清理后台终端”拆成两个独立原语？** 因为开发者在真实工作流里，常常先让 Agent 帮忙在后台拉起一个 `npm run dev` 或 `uvicorn` 开发服务器，然后再让它改代码。如果用户看到某步改偏了按一下 `Esc`（`Op::Interrupt`），却顺手把后台好不容易启动起来的服务也杀了，体验会极其糟糕！**显式分离“停思考”与“杀进程”**，就是工业级心智模型的细腻之处。

### 细节 2：用 `InterruptIfNoPendingInput` 根治经典的取消竞态

再看紧随其后的第二条指令：

```rust
pub enum Op {
    /// Interrupt the named turn only if no input is queued for it.
    /// The decision is acknowledged before cancellation finishes.
    InterruptIfNoPendingInput {
        turn_id: String,
        reply: oneshot::Sender<bool>,
    },
}
```

这是分布式/异步系统老手看了会拍大腿的设计！想象这样一个极容易发生的竞态：用户觉得 Turn #1 太慢点了取消，**就在取消包飞在路上的同一毫秒，Turn #1 刚好自然结束了，用户又紧接着发了 Turn #2**。如果取消只是一个裸布尔值 `cancel_flag = true`，迟到的取消包就会把无辜的 Turn #2 误杀！带上 `turn_id` + “仅当无排队输入时中断” + `oneshot` 同步回执，从根源消灭误杀。

### 细节 3：线上协议的平滑演进与多语言零漂移

翻到同文件的 `pub enum EventMsg`：

```rust
#[derive(Debug, Clone, Deserialize, Serialize, Display, JsonSchema, TS)]
#[serde(tag = "type", rename_all = "snake_case")]
#[ts(tag = "type")]
pub enum EventMsg {
    /// v1 wire format uses `task_started`; accept `turn_started` for v2 interop.
    #[serde(rename = "task_started", alias = "turn_started")]
    TurnStarted(TurnStartedEvent),
    ...
}
```

短短 5 行宏声明干了两件大工程事：
1. **`JsonSchema` + `TS` 自动代码生成**：Rust 服务端一编译，自动吐出精确的 JSON Schema 和 TypeScript 类型定义给 IDE 插件与 Web 前端，前后端协议字段**永远不会手写拼错**；
2. **`rename` + `alias` 双版本兼容**：旧版客户端发 `task_started`、新版发 `turn_started` 都能无缝反序列化，支持线上滚动升级不中断老版本 CLI。

### 细节 4：一条防泄密注释的含金量

在 `pub enum Op` 定义的头顶，作者专门留了一行极其硬核的注释：

```rust
// Keep diagnostic fields explicit so new payload fields do not enter logs by default.
```

如果直接给包含用户输入、文件内容、Token 的大结构体无脑加 `#[derive(Debug)]`，将来某天同事往结构体里新加了一个 `api_token` 或私有文件正文，它就会神不知鬼不觉地被 `{:?}` 打印进线上集中日志系统！显式白名单控制诊断日志字段，是高安全等级 Harness 刻在骨子里的习惯。

---

## 2.6 反模式与本章动手实验

### 五大核心循环排坑清单
1. **在 `assistant(tool_calls)` 写入后、所有 `ToolResult` 尚未齐备前落盘或插话**：必炸 HTTP 400。永远把“本轮 assistant + 全部 tool results”视为不可拆分的原子事务单元。
2. **用 `try: json.loads(chunk)` 直接硬解每个 SSE 分片**：TCP 拆包和交错的多工具调用会瞬间教你做人。必须按 `tool_calls[*].index` 累积分片并在流结束时容错解析。
3. **看到 `choices == []` 就直接丢弃整个 SSE 帧**：会把服务端最后单独发回来的 `usage`（含 `cached_tokens`）全扔掉，导致成本账本永远显示 0。
4. **把 `max_steps` 设成无限循环或 200 步**：没有护栏的循环遇到环境故障会静默烧光预算；单 Turn 建议 16–40 步，配合第 13 章的 `LoopGuard` 死循环熔断。
5. **在 `AgentLoop` 内部直接写 `print()`、`rich.Console()` 或 WebSocket 发送**：一旦绑死某一种前端，后面接 IDE、Web、测试脚本全要返工。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part1_core.py -v`，重点阅读 `test_sse_stream_assembler_reassembles_fragmented_interleaved_tool_calls`，试着把测试里的 SSE 报文再拆得更碎（比如把 `"read_file"` 拆成 `"read_"` 和 `"file"` 两片），验证 `SSEStreamAssembler` 是否依然稳如泰山；
2. 思考题：如果我们要在 `mini_harness/loop.py` 里实现类似 `codex-rs` 的按 `turn_id` 精确取消（防止迟到的取消误杀下一轮 Turn），只需要改哪 5 行代码？

核心循环已经既能实时吐字、又能容错拼装多工具分片、还能随时丝滑纠偏。接下来，让我们顺着 `AgentLoop` 唯一通向大模型的出口走出去——在第 3 章直面那个“一行时间戳让月账单暴涨 6 倍”的真实噩梦：**模型适配层、退避重试与 Prompt Cache 经济学**。
