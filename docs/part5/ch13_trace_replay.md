# 第 13 章：Trace、成本账本与确定性回放调试（Record & Replay）

> **本章配套源码**：[code/mini_harness/observability.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/observability.py) · [code/tests/test_part5_prod.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part5_prod.py)

---

## 引子：“昨天那个致命 Bug，我花 12 美元重跑了 6 遍，一次都没复现！”

这是每一位自研 Agent Harness 的工程师，在某个深夜一定会经历的崩溃瞬间：

同事甩来一张截图——昨天下午 Agent 在第 11 步莫名其妙触发了补丁解析异常，然后原地死循环烧了 6 万 Token。你打开日志准备排查，却迎来三重暴击：

1. **日志一片漆黑**：终端里只有干巴巴的 `INFO: step 11 done`，既看不到当时发给模型的原始消息数组，也不知道哪一步缓存突然归零；
2. **重跑像开盲盒**：你想在本地 IDE 打断点复现，每次重跑都要真调远程大模型、干等 2 分钟、花掉 2 美元；更崩溃的是，因为模型采样有随机性，重跑 6 遍它走了 6 条完全不同的路径，昨天那个精准踩中 `apply_patch` 边界 Bug 的输入**死活不再出现**！
3. **监控报表被“一杯咖啡”毁掉**：打开延迟大盘一看，昨晚 P95 任务耗时居然高达 **6 分钟**——排查半天才发现，原来只是用户看到审批弹窗时顺手去泡了杯咖啡，你的监控把“等人类点按钮的 5 分 40 秒”全算成了 Agent 的执行耗时！

传统软件工程之所以稳如泰山，全靠两根支柱：**全链路可观测性（Observability）** 与 **确定性复现（Deterministic Reproduction）**。哪怕内核里装着一颗非确定性的概率大模型，优秀的 Harness 也要在它外面套上一层**可透视、可录像、可 0 费用毫秒级离线回放、可自动刹车**的确定性工程外衣！

---

## 13.1 透视一次 Agent 运行：六维 Trace 瀑布与“咖啡陷阱”

还记得第 2 章坚持把 `AgentLoop` 做成纯事件流发射器吗？现在收获红利的时刻到了——**不用改 `AgentLoop` 的一行核心代码**，只要把 [`code/mini_harness/observability.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/observability.py) 中的 `TraceCollector.on_event` 挂到 `event_sink` 上，整场运行的层次化 Span 瀑布就自动成形：

```mermaid
flowchart TD
    Turn["Turn Span (turn_id=a9f1)<br/>agent_active=14.2s · human_wait=0.0s · in=28.4K · cache_hit=84.1%"]
    Turn --> S1["Step 1: LLM Span<br/>TTFT 610ms · in=8.1K (cached=0) · out=180"]
    Turn --> T1["Tool Span: grep_workspace<br/>dur=14ms · ok=True · truncated=False"]
    Turn --> S2["Step 2: LLM Span<br/>TTFT 390ms · in=9.4K (cached=8.1K ✅) · out=240"]
    Turn --> T2["Tool Span: apply_patch<br/>dur=5ms · ok=False · error=EditConflictError"]
    Turn --> S3["Step 3: LLM Span<br/>TTFT 410ms · in=10.9K (cached=9.4K ✅) · out=210"]
```

生产级 Trace 账本必须同时钉死六个核心维度，且**严禁混账**：

| 指标维度 | 必记字段 | 为什么缺它不可？ |
| :--- | :--- | :--- |
| **步数与工具健康度** | `steps`、`tool_calls`、`tool_errors`、`error_code` | 工具报错率突然从 3% 飙到 25%，通常是 ACI 描述或环境出问题的最早警报 |
| **输入与缓存拆解** | `input_tokens`、`cached_input_tokens`、`cache_hit_rate` | 只看总 Token 看不出缓存击穿，拆开一看便知哪一次提交毁了 80% 折扣 |
| **输出与思考成本** | `output_tokens`、`reasoning_tokens` | 防止简单任务误开 `high` 推理白烧上万思考 Token |
| **耗时严格二分** | `llm_ms`、`tool_ms` vs **`human_wait_ms`** | **避开“泡咖啡陷阱”**！绝不能把等人类审批的时间混进系统性能 P95 |
| **终态归因** | `completed` / `cancelled` / `max_steps` / `circuit_broken` | 一眼看清有多少任务是被死循环或超时拦死的 |
| **上下文水位** | `peak_context_ratio`、`pruned_chars`、`compactions` | 量化评估压缩阈值是否合理 |

---

## 13.2 杀手级调试武器：把大模型装进 VCR 录像机（`RecordReplayProvider`）

如果线上偶发了一次极难复现的故障，你怎么让它在本地 IDE 里**零延迟、零费用、100% 稳定重演 100 遍**，直到你把断点打进出错的那一行？

答案是借用网络测试里经典的 **VCR 磁带录制回放模式**——[`code/mini_harness/observability.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/observability.py) 中约 90 行的 `RecordReplayProvider`！

看看它录下来的一份真实 `cassette.json` 磁带长什么样：

```json
[
  {
    "fingerprint": "7a9c4e10b2d3f811",
    "recorded_at": 1765468800.12,
    "text": "",
    "tool_calls": [{"id": "p1", "name": "ping", "arguments": {}}],
    "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10},
    "model": "gpt-4.1-mini"
  },
  {
    "fingerprint": "c81e728d9d4c2f63",
    "recorded_at": 1765468801.45,
    "text": "Got pong!",
    "tool_calls": [],
    "usage": {"input_tokens": 130, "cached_input_tokens": 100, "output_tokens": 8},
    "model": "gpt-4.1-mini"
  }
]
```

这里最狠的一手，不是回放响应本身，而是每条记录里的 **`"fingerprint"`（请求规范化 SHA-256 指纹）**！

```python
payload = {
    "messages": [m.to_dict() for m in messages],
    "tools": sorted(tools, key=lambda t: t.get("name", "")),
}
fp = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
```

这套指纹机制直接解锁了两大神技：
1. **故障永久标本化**：线上抓到一次诡异 Bug，切 `mode="record"` 录下 `cassette.json` 存进仓库 `tests/cassettes/`；从此切 `mode="replay"`，断网 0.01 秒就能在断点里反复重演当时的全部工具解析、补丁与状态流转！
2. **零成本抓出“隐形 Prompt 漂移”**：CI 每次跑回归测试时，哪怕有同事不小心在 System Prompt 里多敲了一个换行、改乱了工具 Schema 字段或破坏了历史拼接顺序，`RecordReplayProvider` 在第 1 毫秒就会直接抛出：
   ```text
   AssertionError: Replay drift at call #1: expected fingerprint 7a9c4e10b2d3f811, got 9f2a11c08e44b102.
   Prompt or tool ordering changed!
   ```
   **不用花一分钱 API 费，CI 就能替你把所有意外的 Prompt 与缓存前缀破坏拦截在合并之前！**

---

## 13.3 在线防撞墙：死循环检测与双级熔断器（`LoopGuard`）

除了事后复盘，在线运行时还必须防范 Agent 最具破坏力的常见病——**“撞南墙死循环（Doom Loop）”**：

```text
[Step 4] apply_patch("auth.py", bad_hunk) -> ERR: EditConflictError
[Step 5] apply_patch("auth.py", bad_hunk) -> ERR: EditConflictError  (一字不改再撞一次！)
[Step 6] apply_patch("auth.py", bad_hunk) -> ERR: EditConflictError  (头铁继续撞！)
...
```

在 [`code/mini_harness/observability.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/observability.py) 中，`LoopGuard` 用一个长度为 $W$ 的滑动队列记录近期每次工具调用的 `(name, sorted_arguments, ok)` 哈希指纹：

```python
class LoopGuard:
    def __init__(self, *, max_identical_calls: int = 3, window_size: int = 8) -> None:
        self.max_identical_calls = max_identical_calls
        self._recent: deque[str] = deque(maxlen=window_size)

    def observe(self, call: ToolCall, *, ok: bool) -> bool:
        sig = hashlib.sha256(
            json.dumps({"name": call.name, "args": call.arguments, "ok": ok}, sort_keys=True).encode()
        ).hexdigest()[:16]
        self._recent.append(sig)
        return self._recent.count(sig) >= self.max_identical_calls
```

当 `observe()` 返回 `True`（相同失败动作在最近 8 步里连撞 3 次南墙）时，生产级 Harness 应当执行**两级刹车**：
- **一级软熔断（拍醒模型）**：拦截该次重复调用，不真正执行，而是向模型注入一条严厉纠偏：`[Circuit Breaker] You repeated the exact same failing call 3 times. Stop retrying blindly; call read_file to inspect actual disk state or ask the user.` —— 实战中 **70% 以上的死循环会被这一巴掌立刻拍醒换思路**；
- **二级硬熔断（交还人工）**：如果拍醒后再次触发熔断，直接终止当前 Turn，把完整 Trace 账本与当前 `git diff` 交回人类接管，绝不白烧预算。

---

## 13.4 工业级对照：一线 Harness 如何运维可观测性？

- **OpenAI Codex (`codex-rs/analytics` & OTel)**：原生输出 OpenTelemetry Span，严格拆分 API 耗时、沙箱执行耗时与人类审批等待耗时，并在 Rust 集成测试里大量使用离线 HTTP Wiremock 录制回放，保证核心状态机测试毫秒级、100% 确定性跑绿。
- **企业级生产网关（VictoriaLogs / Langfuse / Phoenix）**：用统一的 `X-Trace-Id` 将前端会话、Harness 核心、下游 MCP Server 以及模型代理网关四段日志串成完整链路，按项目/仓库聚合每日 Cache 命中率、工具报错 Top-5 与单任务中位费用。

---

## 13.5 反模式与本章动手实验

### 三大可观测性反模式
1. **把 `human_wait_ms` 混进 Agent 延迟大盘**：让所有性能优化指标彻底失真。
2. **Trace 日志未经脱敏直接上报第三方平台**：把公司私有源码、Cookie、API Key 明文送进了外部日志库。出口前必须过一遍第 11 章的脱敏 Hook。
3. **只录响应不验请求指纹**：回放测试时即使 Prompt 早就改歪了，测试依然假绿，失去回归保护意义。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part5_prod.py -k test_record_replay -v`，观察 `RecordReplayProvider` 从录制 → 离线零费用复现 → 故意修改提示词立刻触发 `Replay drift` 报错的全过程；
2. 思考题：如果模型陷入的不是“完全一模一样的失败调用”，而是 **“A → B → A → B”交替震荡死循环**（比如反复 `edit_file` 改错 → `pytest` 失败 → 改回原样 → `pytest` 还是失败），你该怎么升级 `LoopGuard` 的滑动窗口检测算法抓住这种 2-周期震荡？

看清了过去（Trace）、复现了 Bug（Replay）、刹住了死循环（LoopGuard），下一步就是回答那个让所有团队夜不能寐的终极问题：**我们改了补丁算法、换了压缩提示词、升级了新模型——怎么拿出无可辩驳的科学证据，证明系统真的变强了，而不是按下葫芦浮起瓢？** 下一章，我们进入 **Harness 评测工程（Evals）与双书合龙的 RLVR 数据飞轮**！
