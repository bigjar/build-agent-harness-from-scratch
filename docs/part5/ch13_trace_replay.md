# 第 13 章：Trace、成本账本与确定性回放调试（Record & Replay）

> **本章配套源码**：[code/mini_harness/observability.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/observability.py) · [code/tests/test_part5_prod.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part5_prod.py)

---

## 引子：“昨天跑出来的那个 Bug，今天我花 10 美元重跑了 5 遍都没复现！”

这是所有开发 Agent Harness 的工程师最崩溃的日常：

用户反馈昨天 Agent 在第 11 步莫名其妙改坏了 `auth.py` 并卡死了。你打开日志文件，里面只有几行干巴巴的 `INFO: step 11 completed`；你想在本地重跑一遍调试解析器，结果：
- 每次重跑都要真调远程大模型，一次等 2 分钟、花掉几块钱；
- 因为模型采样存在随机性，重跑 5 次有 4 次走了完全不同的路径，昨天那个精准触发 `apply_patch` 边界 Bug 的输入死活复现不出来！

传统软件工程之所以靠谱，核心靠两根拐杖：**全链路可观测性（Observability）**与**确定性复现（Deterministic Reproduction）**。在非确定性的大模型外围，Harness 的终极价值之一就是**把不可控的概率行为，封装进可追踪、可录制、可离线单步回放、可自动熔断的确定性工程外衣里**。

---

## 13.1 一次 Agent 运行的全链路 Trace 模型

不要再用零散的 `print` 或普通文本日志记录 Agent 运行。受益于第 2 章建立的 `Event` 事件流架构，我们不需要修改 `AgentLoop` 的一行业务逻辑，只需要把一个 `TraceCollector` 挂到 `event_sink` 上，就能自动采集完整的层次化 Span 树：

```mermaid
flowchart TD
    Turn["Turn Span (turn_id=a9f1)<br/>总耗时 14.2s · 总输入 28.4K · Cache 命中 84.1%"]
    Turn --> S1["Step 1 Span (LLM Call)<br/>TTFT 620ms · in=8.1K (cached=0) · out=180"]
    Turn --> T1["Tool Span: grep_workspace<br/>dur=18ms · ok=True · truncated=False"]
    Turn --> S2["Step 2 Span (LLM Call)<br/>TTFT 410ms · in=9.4K (cached=8.1K ✅) · out=240"]
    Turn --> T2["Tool Span: apply_patch<br/>dur=6ms · ok=False · error=EditConflictError"]
    Turn --> S3["Step 3 Span (LLM Call)<br/>TTFT 430ms · in=10.9K (cached=9.4K ✅) · out=210"]
```

一个合格的生产 Trace 账本至少必须统计六组核心指标（并支持导出标准 JSONL 或 OpenTelemetry Span）：

1. **步数与工具健康度**：`steps`、`tool_calls`、`tool_errors`（工具报错率骤升通常是 ACI 或环境出问题的最早信号）；
2. **输入与缓存拆解**：`input_tokens`、`cached_input_tokens`、`cache_hit_rate`、`output_tokens`、`reasoning_tokens`；
3. **延迟分布**：单步 TTFT（首字延迟）、单步 LLM 总耗时、各工具执行 P50/P95 耗时；
4. **费用估算**：按模型费率与缓存折扣实时折算单次 Turn 美元成本；
5. **终止原因**：`completed` / `cancelled` / `max_steps` / `circuit_broken` / `error`；
6. **上下文水位**：每步占用窗口百分比及是否触发了 Pruning / Compaction。

---

## 13.2 杀手级调试武器：Record & Replay（录制与离线确定性回放）

如果让你在本地调试 `apply_patch` 的一个边缘异常或 `ContextAssembler` 的缓存回归，你最希望拥有什么能力？**像 VCR 录像机一样，录下一次真实 LLM 交互的磁带（Cassette），之后 100% 离线、零延迟、零费用地无限次精确回放！**

在 [`code/mini_harness/observability.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/observability.py) 中，`RecordReplayProvider` 用不到 70 行代码实现了这个神级装饰器，并且附带了一个极有威力的**提示词漂移检测（Prompt Drift Fingerprinting）**：

```python
@staticmethod
def _request_fingerprint(
    messages: Sequence[Message], tools: Sequence[dict[str, Any]]
) -> str:
    payload = {
        "messages": [m.to_dict() for m in messages],
        "tools": sorted(tools, key=lambda t: t.get("name", "")),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:16]
```

它的两种模式协同工作：

- **`mode="record"`**：透传调用真实 `inner` Provider，把每一次请求的 SHA-256 指纹连同完整响应（`text`、`tool_calls`、`usage`）写入 `cassette.json`；
- **`mode="replay"`**：完全断开网络，每次调用先核对当前请求的指纹是否与磁带里录制的一致：
  - 一致：毫秒级吐出录制好的响应，让你可以在 IDE 里打断点单步调试 Harness 的每一行解析、补丁、沙箱与压缩逻辑；
  - **不一致**：立刻抛出 `AssertionError("Replay drift at call #1: expected fingerprint ..., got ...")`！

想一想这意味着什么：你可以把线上踩过坑的 30 条真实故障磁带放进 Git 仓库的 CI 回归套件里——以后任何人无意中改坏了 System Prompt 模板、破坏了工具排序、或者改歪了历史拼接逻辑，**CI 会在 0.3 秒内、不花 1 分钱 API 费用的情况下精准亮红灯抓现行！**

---

## 13.3 死循环检测与熔断器（`LoopGuard`）

除了事后回放，运行期还必须防范 Agent 最经典的一类在线故障——**死循环空转（Doom Loop）**：

模型调了一次 `apply_patch`，因为缩进不匹配报了 `EditConflictError`；结果它不先 `read_file` 重新核对，而是头铁地把**一模一样的错误参数**连发 8 遍，直到把 `max_steps` 烧光！

在 [`code/mini_harness/observability.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/observability.py) 中，`LoopGuard` 用一个定长滑动窗口记录最近 $W$ 次工具调用的 `(name, sorted_arguments, ok)` 指纹：

```python
class LoopGuard:
    def __init__(self, *, max_identical_calls: int = 3, window_size: int = 8) -> None:
        self.max_identical_calls = max_identical_calls
        self._recent: deque[str] = deque(maxlen=window_size)

    def observe(self, call: ToolCall, *, ok: bool) -> bool:
        sig = hashlib.sha256(
            json.dumps(
                {"name": call.name, "args": call.arguments, "ok": ok}, sort_keys=True
            ).encode()
        ).hexdigest()[:16]
        self._recent.append(sig)
        return self._recent.count(sig) >= self.max_identical_calls
```

当检测到相同失败调用连续触发 3 次，熔断器立刻跳闸。生产环境里跳闸后有两种优雅处理：
1. **软熔断（第一次跳闸）**：向历史注入一条高优先级系统纠正提示（`[Circuit Breaker] You have repeated the exact same failing call 3 times. Stop retrying blindly; inspect the file or switch strategy.`），往往能瞬间把模型从死胡同里拍醒；
2. **硬熔断（再次跳闸或超预算）**：直接终止当前 Turn，把完整 Trace 与最后现场交还给人类接管，绝不继续空烧账单。

---

## 13.4 工业级对照：生产级 Harness 的可观测性实践

- **OpenAI Codex (`codex-rs/analytics` & `otel`)**：原生接入 OpenTelemetry Tracing 与指标上报，细粒度区分 API 耗时、沙箱执行耗时、审批等待耗时（把“等人类点按钮的 30 秒”从 Agent 执行耗时里剥离出去，避免污染 P95 延迟指标！），并在测试套件中广泛采用离线 HTTP Mock/Wiremock 录制回放。
- **Claude Code / 企业级平台（Langfuse / Arize Phoenix / VictoriaLogs）**：通过统一的 `X-Trace-Id` 将前端会话、Harness 运行时、下游 MCP Server 与模型网关日志串联成一张完整瀑布图，按团队/仓库/任务类型聚合每日 Cache 命中率与单任务平均成本。

---

## 13.5 反模式与排坑清单

1. **把“等待人类审批的时间”混进 Agent 执行耗时**：用户去倒了杯咖啡 5 分钟才点“批准”，如果你的指标没拆分 `human_wait_ms` 和 `agent_active_ms`，延迟报表会彻底失真。
2. **Trace 日志明文落盘敏感源码与密钥**：导出到外部可观测平台前，必须复用第 11 章的脱敏 Hook 过滤 Token、Cookie 与私有凭证。
3. **只靠人工肉眼翻 JSONL 排查问题**：务必在 Trace 顶层直接汇总出“总步数、缓存命中率、工具失败数、首错位置、总费用”五联看板，一眼锁定异常会话。

现在我们能看清每一次运行、能 0.3 秒离线复现每一个 Bug、也能及时刹住死循环。但还有一个更根本的问题摆在所有 Harness 团队面前：**我们改了补丁引擎、优化了压缩策略、换了新版模型——怎么科学证明整体真的变强了，而不是按下葫芦浮起瓢？** 下一章，我们进入 **Harness 评测工程（Evals）与数据飞轮**。
