# 第 3 章：模型适配层、推理控制与 Prompt Cache 经济学

> **本章配套源码**：[code/mini_harness/provider.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/provider.py) · [code/tests/test_part1_core.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py)

---

## 引子：一行“贴心代码”，让月账单暴涨 6 倍

某团队上线了一套内部代码助手，上线第一周大家赞不绝口，结果月底财务把 API 账单甩到了桌上——预算超支 **6.2 倍**，而且平均首字延迟（TTFT）高达 7 秒。

排查了两天，罪魁祸首竟然是架构师在拼装 System Prompt 时写的一行极其“贴心”的代码：

```python
system_prompt = f"""
You are a coding assistant.
Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
Active open files: {random_order_set_of_files}
"""
```

因为这两行位于整段输入的最前面（索引 0），且每隔一秒就会变化，导致服务端推理引擎的 **KV Prefix Cache（前缀缓存）在每一次多轮工具调用时全部失效**！原本第 15 步只需要重新计算最新一条 300 Token 的工具返回，结果被迫把前面 35,000 Token 全部重算一遍 Prefill。

在现代 Agent Harness 里，**模型适配层绝不只是包一层 HTTP `POST /chat/completions`**。它必须同时管好三件大事：

1. **统一抽象（Provider Abstraction）**：隔离 Responses API / Chat Completions / Anthropic Messages / 离线 Mock / Replay 的协议差异；
2. **韧性治理（Resilience）**：区分可重试瞬态故障（429/502/503/超时）与不可恢复错误（400/401），做带抖动（Jitter）的指数退避；
3. **Prompt Cache 经济学**：把“保护前缀稳定”写进代码级不变量，而不是口头约定。

---

## 3.1 KV Prefix Cache 的底层原理与“前缀断裂点”

在姊妹篇《从 0 到 1 构建大语言模型》第 15 章里，我们从零手写过推理期的 **KV-Cache**：解码第 $t$ 个 Token 时，注意力层只需要复用前 $t-1$ 个位置已经算好的 $K_{1:t-1}, V_{1:t-1}$ 张量。

现代云端推理引擎（vLLM Automatic Prefix Caching、SGLang RadixAttention、OpenAI / Anthropic Prompt Caching）把这一思想扩展到了**跨请求维度**：把所有请求的输入 Token 序列组织成一棵前缀树（Radix Tree）。只要新请求的前 $L$ 个 Token 与缓存树上的某个节点**逐字节完全一致**，推理引擎就能直接复用这段前缀的 KV 张量，跳过昂贵的 Prefill 矩阵乘法！

```mermaid
flowchart LR
    subgraph Req1["第 1 步请求（冷启动：0% 命中）"]
        A1["Tools Schema<br/>(排序固定)"] --> B1["System + Developer"] --> C1["User Turn 1"]
    end
    subgraph Req2["第 2 步请求（前缀稳定：86% 命中）"]
        A2["Tools Schema ✅"] --> B2["System + Developer ✅"] --> C2["User Turn 1 ✅"] --> D2["Assistant + Tool 1 (仅算这里)"]
    end
    subgraph ReqBad["错误示范（System 含时间戳：缓存雪崩！）"]
        A3["Tools Schema ✅"] --> B3["System 12:00:09 ❌ 断裂点!"] --> C3["User Turn 1 ❌ 全部重算"] --> D3["Assistant + Tool 1 ❌ 全部重算"]
    end
```

注意图中的**断裂点效应（Divergence Cliff）**：

> 因果注意力（Causal Attention）决定了位置 $i$ 的隐藏状态依赖前面所有位置 $0 \dots i-1$。因此，只要在前缀第 $k$ 个块改动了哪怕 **1 个字节**，从第 $k$ 块一直到序列末尾的所有 KV 缓存都会瞬间作废！

这就是为什么在 Agent Harness 里，以下四个“看似无害”的操作都是**缓存杀手**：

| 常见“无害”写法 | 为什么会击穿 KV Cache | 正确替代方案 |
| :--- | :--- | :--- |
| System Prompt 里放精确到秒的时间戳 | 每次请求第 0 块就变化，命中率跌到 ~0% | 精确到日期放静态区，实时时钟放对话末尾动态尾注（第 7 章） |
| 把工具列表存在 `set` 或无序字典直接序列化 | 每次进程重启或增减工具时 JSON 顺序随机漂移 | `Provider` 层强制按 `tool["name"]` 字典序排序 |
| 每步动态增删工具集合（比如这步挂 5 个、下步换 3 个） | 工具定义位于最前缀，改一次工具列表整段历史缓存归零 | 保持核心工具集稳定，扩展工具用 Lazy Index 激活或元工具代理（第 11 章） |
| 在历史中间偷偷修改或删除早期某条消息 | 修改点之后的所有历史缓存全部作废 | 历史保持 **Append-Only（只追加）**，只在触及阈值时批量触发 Compaction（第 8 章） |

---

## 3.2 算清缓存命中率对成本与延迟的量化影响

设一次 20 步任务中，累计输入 Token 为 $T_{\text{in}}$，缓存命中率为 $r \in [0, 1]$，原价输入单价为 $P$，缓存命中折扣系数为 $\alpha$（业界常见 $\alpha = 0.1$ 至 $0.25$），则实际输入费用为：

$$\text{Cost}_{\text{in}} = \frac{T_{\text{in}} \cdot P}{10^6} \cdot \Big[(1 - r) + \alpha r\Big]$$

当 $\alpha = 0.1$ 时：

- $r = 0.0$（缓存全灭）：支付 $100\%$ 原价；
- $r = 0.5$：支付 $55\%$ 原价；
- $r = 0.9$（优秀 Harness 的常态）：仅支付 **$19\%$ 原价**，直接省下 **81%** 输入成本，同时 Prefill 耗时大幅下降，TTFT 从数秒压回亚秒级。

---

## 3.3 从 0 实现：`ModelProvider`、`PromptCacheTracker` 与 `RetryingProvider`

在 [`code/mini_harness/provider.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/provider.py) 中，我们把模型出口拆为清晰的三层装饰器结构：

1. **协议接口 `ModelProvider`**：统一接收 `(messages, tools, reasoning_effort)`，返回标准化的 `ModelResponse`（包含 `text`、`tool_calls`、`usage`、`finish_reason`）。这样不管是真调用 OpenAI 兼容接口（`OpenAICompatibleProvider`，纯 `urllib.request` 零依赖实现），还是单测脚本（`ScriptedProvider`），抑或第 13 章的离线回放器（`RecordReplayProvider`），对 `AgentLoop` 来说完全透明。
2. **前缀缓存观测器 `PromptCacheTracker`**：把工具定义 + 每条消息按规范化 JSON 算 SHA-256 指纹，逐块与上一次请求比对，精确输出 `(input_tokens, cached_tokens, divergence_block_index)`。你在本地离线跑测试时，就能第一时间揪出“是哪一块改动击穿了缓存”！

```python
class PromptCacheTracker:
    def observe(
        self, messages: Sequence[Message], tools: Sequence[dict[str, Any]]
    ) -> tuple[int, int, int]:
        cur = self._serialize_blocks(messages, tools)
        matched_tokens = 0
        diverge_idx = 0
        for idx, (h, tok) in enumerate(cur):
            if idx < len(self._last_blocks) and self._last_blocks[idx][0] == h:
                matched_tokens += tok
                diverge_idx = idx + 1
            else:
                break
        total_tok = sum(tok for _, tok in cur)
        self._last_blocks = cur
        self.total_input_tokens += total_tok
        self.total_cached_tokens += matched_tokens
        return total_tok, matched_tokens, diverge_idx
```

3. **韧性包装器 `RetryingProvider`**：做两件绝不能漏掉的脏活累活：
   - **强制工具排序**：`sorted_tools = sorted(tools, key=lambda t: t.get("name", ""))`，彻底堵死调用方手抖传错工具顺序击穿缓存的漏洞；
   - **指数退避 + 随机抖动**：仅捕获 `TransientProviderError`（HTTP 429/500/502/503/504 与网络超时），按 $d_k = d_0 \cdot 2^k + \text{Uniform}(0, 0.25 d_0)$ 退避重试，避免多实例并发遇到限流时同时重撞（惊群效应 Thundering Herd）；而 HTTP 400/401 这类确定性错误立即快速失败（Fail-Fast），绝不空等。

```python
for attempt in range(self.max_retries + 1):
    self.attempts += 1
    try:
        return await self.inner.complete(
            messages, sorted_tools, reasoning_effort=reasoning_effort
        )
    except TransientProviderError as exc:
        last_err = exc
        if attempt == self.max_retries:
            break
        delay = self.base_delay_sec * (2**attempt) + random.uniform(
            0, self.base_delay_sec * 0.25
        )
        await asyncio.sleep(delay)
```

在 [`code/tests/test_part1_core.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py) 的 `test_retrying_provider_recovers_from_transient_errors_and_tracks_cache` 中，我们用断言直接复现了三种场景：
- 第 1 次遇到 `HTTP 429` 自动重试成功，且乱序传入的 `[z_tool, a_tool]` 被自动规整为 `[a_tool, z_tool]`；
- 第 2 次以只追加方式请求，缓存命中率超过 **70%**；
- 第 3 次故意修改 System Prompt 中的时间戳，断言 `cached_input_tokens` 立刻骤降——把缓存回归变成可自动化拦截的单元测试！

---

## 3.4 Reasoning Effort 与多协议差异的统一治理

新一代推理模型（o3 / GPT-5 / Claude Thinking / DeepSeek-R1 等）给模型适配层带来了三个额外挑战：

1. **推理预算分级（`reasoning_effort`）**：并不是每一步都需要高强度思考。给一句“列一下当前目录”开 `high` 推理会白白多等 10 秒、多花数千 Reasoning Tokens；而定位并发竞态 Bug 时却需要高推理深度。Provider 接口原生暴露 `reasoning_effort` 参数，为第 15 章的 `ModelRouter` 预留控制手柄。
2. **思考内容的回传规范**：部分 API（如 Responses API / Anthropic Extended Thinking）要求在多轮工具调用中保留或原样回传加密/签名的推理项（Encrypted Reasoning Items / Thinking Signature），否则会丢失跨步推理连续性或触发校验错误；切忌在适配层随意丢弃未知字段。
3. **无状态 Chat Completions vs 有状态 Responses API**：Chat Completions 每次由客户端全量发送历史消息，掌控感最强、迁移成本最低；Responses API 则支持服务端 `previous_response_id` 增量续接，能节省上行带宽。良好的 `ModelProvider` 抽象应当把具体传输协议藏在适配器后面，让上层 `AgentLoop` 保持纯粹。

---

## 3.5 工业级对照：真实 Harness 怎么榨干模型适配层

- **OpenAI Codex (`codex-api` / `codex-client`)**：深度适配 Responses API 的 SSE 事件流与 WebSocket 长连接复用，细粒度记录 `cached_input_tokens` 与 `reasoning_output_tokens`，针对 429 优先解析服务端返回的 `Retry-After` 响应头，并在上下文超限时触发自动 Compaction 而非直接报错。
- **Claude Code**：充分利用 Anthropic 显式 `cache_control: {"type": "ephemeral"}` 断点标记，将缓存断点精准打在「System + Tools 末尾」与「最近历史消息末尾」，把长会话缓存命中率稳定推到 85%–95% 以上，同时结合 Haiku/Sonnet/Opus 分层路由降低工具探索期开销。

---

## 3.6 反模式与排坑清单

1. **对 HTTP 400/401/403 做盲目重试**：格式错或 Key 失效重试 5 次只会让用户多等十几秒。只重试明确的瞬态错误（429 / 5xx / 网络断开）。
2. **只监控“总 Token 数”，不拆分 `cached_input_tokens`**：两个版本同样消耗 50 万输入 Token，一个命中率 90%、一个命中率 5%，真实成本差 5 倍以上。必须在账本里一等公民式地记录缓存命中率。
3. **在 `json.dumps` 序列化工具参数或 Schema 时不加 `sort_keys=True`**：不同运行环境下键序抖动会导致缓存命中率莫名波动，且破坏第 13 章的确定性回放指纹。

至此，第一篇「全局认知与最小闭环」已经完工：我们有了心脏（`AgentLoop`）和血管（`ModelProvider` + 缓存追踪）。下一篇，我们将给这颗心脏装上真正干活的双手——**工具系统（ACI）、代码编辑与 `apply-patch`、以及 Shell 执行引擎**。
