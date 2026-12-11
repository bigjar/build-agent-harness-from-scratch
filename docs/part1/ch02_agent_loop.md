# 第 2 章：从 100 行代码开始：Agentic Loop 与事件流状态机

> **本章配套源码**：[code/mini_harness/protocol.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/protocol.py) · [code/mini_harness/loop.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/loop.py) · [code/tests/test_part1_core.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py)

---

## 引子：一个 `while True` 会在真实用户手里怎么死掉？

几乎所有 Agent 教程的第一页都会贴出这样一段看似优雅的 10 行循环：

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

把这段代码丢给真实用户试用 10 分钟，你会立刻收到四份崩溃工单：

1. **无法打断与纠偏**：Agent 第 2 步就走偏了，正在扫描整个 `node_modules`，用户想敲一句“别看前端目录，只看 `backend/`”，却只能 `Ctrl+C` 强杀进程，连前面已经建好的上下文和半成品全丢了；
2. **UI 与内核死锁耦合**：循环里写死了 `print()` 和 `input()`，当你想把它接入 VS Code 插件、Web 聊天界面或 CI 无头脚本时，发现整套核心代码全得重写；
3. **没有步数与状态机护栏**：模型偶尔陷入“改错 → 测试失败 → 再改同一个错”的死循环，直接把用户一整个月的 API 额度烧光；
4. **工具异常直接掀翻进程**：某个工具抛出 `FileNotFoundError`，整个 `while` 崩溃退出，其实只要把报错打包成 `ToolResult` 喂回模型，模型下一秒就能自己纠正路径。

本章我们要把玩具 `while True` 升级为生产级 Harness 的第一块基石：**事件驱动的异步状态机（Event-Driven Async Agentic Loop）**。

---

## 2.1 核心抽象：Submission / Event 双通道协议

生产级 Harness 的第一个架构铁律是：**核心引擎绝不直接操作终端、窗口或网络 Socket**。相反，内核对外只暴露两条类型化通道：

- **入站通道 `Submission`**：前端（CLI、IDE、Web、测试脚本）向内核提交的意图，典型有三类——开启新一轮任务（`user_turn`）、运行中插入纠偏指令（`steer`）、请求协作取消（`cancel`）。
- **出站通道 `Event`**：内核在每个关键状态跃迁点发射的带单调递增序号 `seq` 的不可变事件，前端按需渲染流式文本、工具进度条、审批弹窗，或落盘做 Trace 审计。

整个一轮 Turn 的状态流转如下：

```mermaid
stateDiagram-v2
    [*] --> TurnStarted: 接收 user_turn
    TurnStarted --> StepStarted: step = 1..max_steps
    StepStarted --> Cancelled: cancel_event 已置位
    StepStarted --> SteeringCheck: 清空 steering_queue 注入历史
    SteeringCheck --> CallingModel: provider.complete(history, tools)
    CallingModel --> TurnCompleted: tool_calls 为空（自然终止）
    CallingModel --> ExecutingTools: 存在 tool_calls
    ExecutingTools --> StepStarted: 工具结果追加为 Role.TOOL 消息
    StepStarted --> MaxStepsError: 超过 max_steps 预算
    Cancelled --> [*]
    TurnCompleted --> [*]
    MaxStepsError --> [*]
```

在 [`code/mini_harness/protocol.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/protocol.py) 中，我们把这套协议收敛为极简、不可变（`frozen=True`）的数据结构：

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

@dataclass(frozen=True)
class Event:
    type: EventType
    turn_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    seq: int = 0
```

注意一个关键细节：**为什么每条 `Event` 都要带严格单调递增的 `seq`？** 因为在异步流式 UI 或网络重连场景里，前端可能收到乱序或重复消息；单调 `seq` 让任何消费端（TUI 渲染器、JSONL 录屏器、WebSocket 网关）都能在 O(1) 内检测丢包与重建精确时间线。

---

## 2.2 `Message` 与 `ToolCall / ToolResult` 的协议不变量

在编写循环之前，有一条新手最容易踩爆的 LLM API 铁律必须刻进数据结构里：

> **工具调用配对不变量（Tool-Call Pairing Invariant）**：只要一条 `Role.ASSISTANT` 消息里包含 $k$ 个 `ToolCall(id=c_1..c_k)`，紧随其后的消息列表中，**必须且只能有**与这 $k$ 个 `call_id` 一一对应的 `Role.TOOL` 消息。多一个、少一个、ID 拼错或中间硬插一条无关消息，OpenAI / Anthropic 等主流 API 都会直接返回 HTTP 400！

因此，我们在 `ToolResult` 上提供统一的 `.to_message()` 转换，确保 `tool_call_id` 与 `name` 永远严格对齐，并且循环中对一个批次的 `tool_calls` 保证「**每个请求必有一条结果返回**」（哪怕工具抛异常或找不到工具，也由第 4 章的 `ToolRegistry` 转为 `ok=False` 的结构化 `ToolResult`，绝不漏发）。

---

## 2.3 从 0 实现：`AgentLoop` 的四个关键机制

来看 [`code/mini_harness/loop.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/loop.py) 的核心实现逻辑，它仅约 200 行，却具备生产级循环的四个核心能力：

### 机制 1：协作式取消（Cooperative Cancellation）

强杀协程或线程会让正在写入的文件损坏、留下僵尸子进程，甚至破坏上面提到的“工具调用配对不变量”。正确做法是在每一步边界检查 `self._cancel_event.is_set()`：

```python
for step in range(1, self.config.max_steps + 1):
    if self._cancel_event.is_set():
        await self._emit(events, tid, EventType.TURN_CANCELLED, step=step)
        return TurnResult(
            turn_id=tid,
            status="cancelled",
            final_text=final_text,
            steps=step - 1,
            usage=total_usage,
            messages=list(self.history),
            events=events,
        )
```

这样取消一定发生在“上一批工具结果已经完整写入历史、下一次模型请求尚未发出”的**干净检查点**上，用户随时可以在此基础上继续下一轮对话，历史永远合法。

### 机制 2：运行中动态引导（Mid-Turn Steering）

如果用户看到 Agent 第 1 步开始跑偏，可以在 Agent 执行工具的间隙调用 `loop.steer("只改 backend/ 目录，输出简洁些")`。循环在下一轮调用模型前，会排空 `_steering_queue` 并将其作为标记了 `steering=True` 的用户消息注入历史：

```python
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

这比“等它跑完 20 步再重来”或“强行中止再重新解释上下文”体验好上十倍，而且**保留了此前全部 Prompt Cache 前缀**！

### 机制 3：显式终止条件与步数护栏

一个健壮的 Loop 必须且只有四种清晰终态（`TurnResult.status`）：

1. `completed`：模型返回了正常文本且 `tool_calls` 为空（自然终止）；
2. `cancelled`：收到外部取消信号并在干净检查点退出；
3. `max_steps`：触及 `LoopConfig.max_steps` 硬上限，发射 `EventType.ERROR(code="max_steps_exceeded")` 并保留现场返回，防止失控烧钱；
4. `error`：底层 Provider 在耗尽重试后仍遇到不可恢复故障（如鉴权失败 401）。

### 机制 4：全过程 Token / Cache 账本累加

每次 `provider.complete()` 返回的 `Usage` 通过重载的 `__add__` 自动汇总到 `total_usage`。一轮 Turn 结束时，调用方直接拿到整轮的 `input_tokens`、`cached_input_tokens`、`output_tokens` 与 `cache_hit_rate`，为第 13 章的可观测性打好底座。

---

## 2.4 用离线单元测试验证循环行为

我们在 [`code/tests/test_part1_core.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py) 中使用确定性 `ScriptedProvider` 完整验证了三件事：

1. **工具闭环与有序事件**：验证 `seq` 严格为 `1..N`，首尾分别为 `turn.started` 和 `turn.completed`，缓存命中 Token 正确累加；
2. **运行中 Steering 注入**：在某个工具执行期间调用 `loop.steer("Switch to concise output")`，断言第 2 步发给模型的 `messages` 中准确包含了该引导指令，并收到了 `turn.steering_injected` 事件；
3. **协作取消**：在工具执行时触发 `loop.cancel()`，断言循环不会再发起第 2 次模型请求，而是以 `status == "cancelled"` 干净退出。

运行验证：

```bash
PYTHONPATH=code pytest code/tests/test_part1_core.py -v
```

---

## 2.5 工业级对照：从 `mini_harness` 到 Codex / Claude Code

| 维度 | `mini_harness` 教学版 | OpenAI Codex (`codex-rs`) | Claude Code / 生产级终端 |
| :--- | :--- | :--- | :--- |
| **驱动协议** | `Submission` + `Event` 回调 | 异步双通道 `SQ`（Submission Queue）/ `EQ`（Event Queue）+ `app-server` JSON-RPC | 内部流式事件总线驱动 React/Ink TUI 与 IDE SDK |
| **流式渲染** | 整步返回后发 `TEXT_DELTA` | SSE 逐 Token 推送 `AgentMessageDelta` 与增量 Tool Call 参数 | 逐 Token 推送思考块（Thinking）、文本块与工具参数预览 |
| **并发与队列** | 单 Turn 串行 + `_steering_queue` | 支持多会话线程、Turn 排队、运行中中断重排与优雅退出 | 支持后台 Subagent 通知唤醒主循环 + 用户消息排队 |
| **状态恢复** | 内存 `self.history` | 每条事件实时同步落盘 JSONL Rollout，崩溃秒级恢复 | 会话持久化到本地 transcript，支持 `--resume` |

尽管工程体量相差百倍，但你会发现它们的核心骨架与本章这 ~200 行 `AgentLoop` 完全同构：**核心只维护「消息历史 + 事件流 + 状态机边界」，一切渲染、网络、存储都通过事件订阅挂在外面。**

---

## 2.6 反模式与排坑清单

1. **把 `assistant` 消息和 `tool` 结果拆成两次非原子更新**：如果在写入 `assistant(tool_calls=[c1, c2])` 后、执行 `c2` 前就异常退出并保存历史，下次恢复会话时会因为缺少 `c2` 的 `Role.TOOL` 结果导致 API 永久报 HTTP 400。务必成批提交或做恢复期完整性修复。
2. **在工具执行期间直接把 `steering` 消息插在 `assistant(tool_calls)` 和 `tool` 结果之间**：同样会破坏工具配对不变量！必须像 `loop.py` 那样，等本批所有 `ToolResult` 全部追加完毕，再在下一步调用模型前排空 `_steering_queue`。
3. **忘记限制 `max_steps` 或把上限设成 200**：没有步数上限 + 没有熔断器的 Agent 遇到模糊错误会静默烧光预算；实践里单 Turn 建议设 16–40 步，复杂任务靠规划与子任务拆分推进。

下一章，我们把目光转向 `AgentLoop` 每次都要打交道的出口——**模型适配层、重试退避，以及能省下 80% 账单的 Prompt Cache 经济学**。
