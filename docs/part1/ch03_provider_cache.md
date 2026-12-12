# 第 3 章：模型适配层、退避重试与 Prompt Cache 经济学

> **本章配套源码**：[code/mini_harness/provider.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/provider.py) · [code/tests/test_part1_core.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py)

---

## 引子：一行“贴心代码”，怎么让团队月底多掏了 6 倍真金白银？

某研发团队自研了一套内部 Coding Agent，上线第一周好评如潮——大家觉得这玩意儿改代码又快又稳。结果月底财务把云端 API 账单拍在桌上，负责人差点从椅子上弹起来：**原预算 2,000 美元，实际烧了 12,400 美元，超支 6.2 倍！** 而且大家吐槽一件事：明明第一轮 1 秒就吐字，跑到第 15 步时每次发完请求都要对着转圈圈发呆 7 秒！

团队排查了整整两天，翻遍了日志，最后揪出来的罪魁祸首居然是架构师在组装 System Prompt 时写的一行极其“贴心”的代码：

```python
system_prompt = f"""
You are a senior software engineer.
Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
Workspace files: {set(os.listdir(workspace))}
"""
```

看着人畜无害，对吧？可正是这两行位于整段输入**索引第 0 位**的代码，亲手发动了一场教科书级的**「KV 缓存大屠杀」**：

- 每隔 1 秒，`Current time` 就变一个字符；
- 每次进程重启，`set(...)` 遍历出的文件顺序还会随机漂移；
- 服务端推理引擎的 **KV Prefix Cache（前缀缓存）** 每一步都在第 0 块惨遭击穿——原本第 15 步只需要为最新一条 300 Token 的工具返回做 Prefill 计算，结果被迫把前面 35,000 Token 的系统指令、工具 Schema 和 14 轮历史**全部按原价从头重算一遍**！

这就是现代 Agent Harness 里的第一条财务铁律：

> **在聊天机器人里，Prompt Cache 是可有可无的“锦上添花”；但在动辄 20–50 步工具调用的 Agent Harness 里，Prompt Cache 命中率直接决定你的产品能不能活过第一个账单周期。**

本章我们就围绕 `AgentLoop` 唯一通向大模型的出口，打透三块硬骨头：**KV Prefix Cache 底层原理与断裂点破案、确定性缓存追踪与防抖重试适配层，以及多协议与推理预算（Reasoning Effort）的统一治理。**

---

## 3.1 撕开黑盒：KV Prefix Cache 到底怎么命中，又为什么一碰就碎？

回顾姊妹篇 [《从 0 到 1 构建大语言模型》](https://bigjar.github.io/build-llm-from-scratch/) 第 15 章：单次推理生成第 $t$ 个 Token 时，模型不需要重新计算前面 $t-1$ 个 Token 的 Key 和 Value 矩阵，而是直接从显存里复用缓存好的 $K_{1:t-1}, V_{1:t-1}$。

现代云端推理引擎（vLLM Automatic Prefix Caching、SGLang RadixAttention、OpenAI / Anthropic Prompt Caching）把这套戏法升维到了**跨请求共享**：把近期所有请求的前缀 Token 组织成一棵前缀树（Radix Tree）。只要你的新请求与树上某个历史节点的前 $L$ 个 Token **逐字节一模一样**，GPU 就能跳过前 $L$ 个位置的全部 Prefill 矩阵乘法，直接从第 $L+1$ 个 Token 接着往下算！

把这棵前缀树想象成一排骨牌：

```mermaid
flowchart LR
    subgraph Step1["第 1 步（冷启动：0% 命中，建立前缀树）"]
        A1["Tools Schema<br/>(字典序固定)"] --> B1["System + AGENTS.md"] --> C1["User Turn 1"]
    end
    subgraph Step2["第 2 步（前缀纹丝不动：86% 命中 ✅）"]
        A2["Tools Schema ✅"] --> B2["System + AGENTS.md ✅"] --> C2["User Turn 1 ✅"] --> D2["Assistant + Tool 1<br/>(GPU 只算这一小块!)"]
    end
    subgraph Boom["反派现场（System 塞了秒级时钟：雪崩 ❌）"]
        A3["Tools Schema ✅"] --> B3["System 12:00:09 ❌<br/>第 1 块就断裂!"] --> C3["User Turn 1 ❌<br/>被迫全量重算"] --> D3["Assistant + Tool 1 ❌<br/>被迫全量重算"]
    end
```

为什么第 1 块改了 **1 个字节**，后面 35,000 个完全没动过的字节也要全部重算？

因为 Transformer 的**因果自注意力（Causal Self-Attention）**是严格向后传递依赖的：位置 $i$ 的隐藏状态 $h_i$ 取决于 $0 \dots i-1$ 的全部 Key/Value。只要位置 $k$ 变了，所有位置 $j \ge k$ 的 $K_j, V_j$ 张量在数学上都发生了改变，**缓存树只能在第 $k$ 块之前截断，后面全盘作废**！

### 线上最常见的“五大缓存杀手”通缉令

| 缓存杀手（真实高频踩坑） | 表面看起来多合理 | 实际造成的惨状 | 根治手段 |
| :--- | :--- | :--- | :--- |
| **1. System Prompt 放实时时间戳 / UUID** | “告诉模型现在几点挺贴心的” | 每步第 0 块断裂，命中率跌至 **0%–5%** | 精确到日期放静态区，秒级时钟扔到末尾动态尾注（第 7 章） |
| **2. 工具列表从 `set` / 无序注册直接序列化** | “反正是给模型看的列表，顺序无所谓” | 工具区在最前缀，顺序一漂全历史缓存归零 | `Provider` 出口强制按 `tool["name"]` 排序 + `json.dumps(..., sort_keys=True)` |
| **3. 每步按需动态增删 `tools` 数组** | “这步只需 3 个工具，少传几个省钱” | 每换一次工具集就击穿一次整段历史，反而**贵 3 倍** | 核心工具集固定不动，扩展工具用固定元调用器或低频激活（第 11 章） |
| **4. 每跑一步就裁剪/改写早期历史消息** | “每轮删掉 300 字旧日志省窗口” | 改写点之后的全部缓存轮轮作废 | 历史坚持 **Append-Only（只追加）**，采用滞回区间批量压缩（第 8 章） |
| **5. 同一主循环里每步随机切换底层模型** | “简单步切小模型、难步切大模型” | 不同模型 KV 空间完全不互通，每切一次缓存归零 | 按会话或独立子任务（Subagent/Compaction）粒度路由（第 15 章） |

---

## 3.2 算清两笔账：缓存命中率如何直接改写财务报表与首字延迟？

设一次 20 步真实修 Bug 任务累计输入 $T_{\text{in}} = 500{,}000$ tokens，输入原价为 $P = 3.0$ 美元 / 百万 Token，缓存命中折扣系数为 $\alpha = 0.1$（即 1 折，主流厂商常见 $\alpha \in [0.1, 0.25]$），实际输入费用公式为：

$$\text{Cost}_{\text{in}} = \frac{T_{\text{in}} \cdot P}{10^6} \cdot \Big[(1 - r) + \alpha r\Big]$$

看看不同缓存命中率 $r$ 下的残酷对比：

| 缓存命中率 $r$ | 典型系统状态 | 单次 20 步输入费用 | 相对原价支付比例 | 典型第 15 步 TTFT |
| :--- | :--- | :--- | :--- | :--- |
| **$0\%$** | System 放了秒级时间，或每步删改历史 | **1.50 美元** | $100\%$ | 5.0–8.0 秒（重算全量 Prefill） |
| **$50\%$** | 偶尔改动工具顺序或频繁局部裁剪 | **0.83 美元** | $55\%$ | 2.5–4.0 秒 |
| **$90\%$** | 严格前缀稳定 + 只追加历史（优秀 Harness） | **0.29 美元** | **$19\%$（立省 81%！）** | **0.4–0.9 秒**（丝滑如聊天） |

**省钱只是附赠品，真正让用户直呼“好用”的是 TTFT 从 6 秒掉到 0.5 秒！** 一次 20 步任务，光首字等待就能省下整整 1 分钟以上。

---

## 3.3 从 0 实现：`PromptCacheTracker`、`RetryingProvider` 与零依赖 HTTP 适配

在 [`code/mini_harness/provider.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/provider.py) 中，我们没有把 HTTP 请求、重试逻辑和缓存监控揉成一团意大利面，而是用经典的**装饰器洋葱模型**拆为三层：

```mermaid
flowchart LR
    Loop["AgentLoop"] --> Retry["RetryingProvider<br/>1. 强制工具字典序排序<br/>2. PromptCacheTracker 抓断裂点<br/>3. 瞬态故障指数退避 + 抖动"]
    Retry --> Inner["具体 Provider 实现<br/>OpenAICompatibleProvider (HTTP/SSE)<br/>ScriptedProvider (离线单测)<br/>RecordReplayProvider (第 13 章回放)"]
```

### 1. 把“前缀缓存回归”变成可自动化断言的 `PromptCacheTracker`

为什么等月底收到账单才发现缓存崩了？**把服务端的前缀匹配逻辑在本地客户端复刻一遍，每次 CI 跑单元测试就能第一时间抓出“是谁动了前缀”！**

`PromptCacheTracker` 把规范化排序后的 `tools` 块 + 每一条 `Message` 逐块计算 SHA-256 指纹，并与上一次请求逐项比对，精确返回 `(total_tokens, cached_tokens, divergence_block_index)`：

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
        ...
        return total_tok, matched_tokens, diverge_idx
```

只要某次代码改动意外导致 `diverge_idx == 1`（系统提示词块断裂）而不是 `len(cur) - 1`（仅尾部新增块变化），单元测试立刻亮红灯！

### 2. 懂分寸的重试：Fail-Fast vs 指数退避 + 随机抖动（Jitter）

网络世界里，最蠢的重试是 `except Exception: time.sleep(1); retry()`：
- 遇到 **HTTP 400（消息格式错）或 401（API Key 错）** 还连重试 5 次？除了让用户多白等 30 秒，毫无意义——这类确定性错误必须 **Fail-Fast（立即失败）**；
- 遇到 **HTTP 429（限流）或 502/503/504（上游抖动）** 时，如果 50 个并发用户同时按固定 2 秒重试，2 秒后 50 个请求再次齐刷刷撞上网关，引发经典的**惊群效应（Thundering Herd）**把限流彻底打死！

因此 `RetryingProvider` 只捕获明确的 `TransientProviderError`，采用带随机抖动的指数退避：

$$d_k = d_0 \cdot 2^k + \text{Uniform}(0, 0.25 d_0)$$

并在转发请求前强制执行 `sorted_tools = sorted(tools, key=lambda t: t.get("name", ""))`——**从入口彻底焊死调用方传错工具顺序击穿缓存的可能！**

### 3. 零依赖的双模式 HTTP 适配器（`OpenAICompatibleProvider`）

为了兑现“零黑盒依赖”的承诺，`OpenAICompatibleProvider` 仅靠 Python 标准库 `urllib.request` + `asyncio.to_thread` 就同时支持：
- **非流式模式**（`on_text_delta=None`）：直接同步解析完整 JSON；
- **真实 SSE 流式模式**（`on_text_delta` 非空）：自动附加 `"stream": true, "stream_options": {"include_usage": true}`，逐行喂给第 2 章实现的 `SSEStreamAssembler`，一边实时向终端吐字，一边容错拼装多工具参数并精确回收尾包 `cached_tokens`！

---

## 3.4 推理模型时代的新考题：Reasoning Effort 与协议差异

2025–2026 年，带内建思维链的推理模型（o3 / GPT-5 / Claude Extended Thinking / DeepSeek-R1 等）成了 Coding Agent 的主力引擎，也给 Provider 层带来了三个必须正视的工程细节：

1. **按需调节推理档位（`reasoning_effort`）**：让模型查一句 `git status` 开 `high` 推理，它会原地深思 12 秒、烧掉 3,000 个 Reasoning Tokens，纯属大炮打蚊子；而面对一个隐藏在异步竞态里的并发死锁，开 `low` 推理又会反复猜错根因。因此 `ModelProvider.complete()` 必须把 `reasoning_effort` 暴露为一等参数，交由第 15 章的 `ModelRouter` 动态调档；
2. **严禁擅自丢弃“加密思考项 / Thinking Signature”**：在 OpenAI Responses API 或 Anthropic Extended Thinking 中，多轮工具调用之间模型可能依赖上一轮产出的签名思考块维持推理连贯性；适配器必须原样透传或规范化保存，绝不能在 `Message` 转换时随手 `drop` 掉未知字段；
3. **无状态 Chat Completions vs 有状态 Responses API**：Chat Completions 由客户端每次携带全量历史，迁移自由度最高、最适合多厂商切换与第 13 章离线回放；Responses API 则支持服务端增量续接与原生压缩，节省上行带宽。好的 `ModelProvider` 抽象应当把具体协议锁在适配器内部，让 `AgentLoop` 永远只认一套干净的 `Message / ModelResponse`。

---

## 3.5 工业级对照：一线 Harness 如何把 Provider 层榨到极致

- **OpenAI Codex (`codex-rs/codex-api` & `core/src/client.rs`)**：原生对接 Responses API 的 SSE 与 WebSocket 长连接复用，细粒度拆分 `input_tokens`、`cached_input_tokens`、`output_tokens`、`reasoning_output_tokens`；遇到 HTTP 429 时优先解析响应头中的 `Retry-After` 精确等待；遇到 `context_length_exceeded` 时不会直接报错退出，而是向上抛出特定信号触发第 8 章的自动 Compaction 降维自救。
- **Anthropic Claude Code**：精准掌控 Anthropic 显式 `cache_control: {"type": "ephemeral"}` 断点标记，将缓存断点牢牢钉在「工具定义 + System Prompt 末尾」与「最近一轮历史末尾」，配合严格的静态前缀纪律，把长会话缓存命中率长期稳定在 **85%–95%**，单次长任务成本直降近一个数量级。

---

## 3.6 反模式与本章动手实验

### 四大 Provider 与缓存反模式
1. **只看总 Token 数，不看 `cached_input_tokens`**：两套 Harness 同样消耗 50 万输入 Token，一套命中 90%、一套命中 5%，真实成本差 5 倍、体感速度差 8 倍。缓存命中率必须作为每个 Turn 的核心指标打印与监控。
2. **用 `json.dumps(args)` 而不加 `sort_keys=True`**：不同运行环境或字典插入顺序的细微漂移，不仅悄悄击穿 KV Cache，还会让第 13 章的离线回放指纹频繁误报。
3. **把所有网络异常都一把梭无限重试**：没有区分 4xx/5xx、没有上限、没有随机抖动，轻则卡死终端，重则触发账号封禁。
4. **在测试环境必须连真 API 才能跑单测**：没有 `ModelProvider` 协议抽象 + `ScriptedProvider` 离线替身，团队没人敢频繁跑回归测试。

### 本章动手实验
1. 打开 [`code/tests/test_part1_core.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part1_core.py) 中的 `test_retrying_provider_recovers_from_transient_errors_and_tracks_cache`，动手打印出 `r1`、`r2`、`r3` 三次调用的 `cache_hit_rate` 和 `tracker.estimated_input_cost_usd()`，亲眼看看“System Prompt 里改一个时间戳”是如何把命中率一刀砍断的；
2. 思考题：如果上游 API 连续返回 3 次 HTTP 429，而且响应头里带有 `Retry-After: 4`，你应该怎么改造 `RetryingProvider` 让它既尊重 `Retry-After`，又保留一点随机抖动避免惊群？

第一篇至此全部收官！现在我们的 Harness 已经有了强健的心脏（`AgentLoop` + SSE 拼装）与精打细算的血管（`RetryingProvider` + Prompt Cache 经济学）。下一篇，我们正式给它装上灵巧而稳健的双手——从 **ACI 工具设计哲学** 出发，亲手打造代码编辑引擎与 Shell/PTY 执行器。
