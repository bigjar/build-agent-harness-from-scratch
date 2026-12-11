# 第 8 章：上下文压缩（Compaction）、检查点与会话回溯

> **本章配套源码**：[code/mini_harness/compaction.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/compaction.py) · [code/tests/test_part3_context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py)

---

## 引子：粗暴的 `messages[-10:]` 为什么会让 Agent 瞬间崩溃？

当会话 Token 撞上 78% 警戒线时，很多工程师写出的第一版“上下文裁剪”代码是这样的：

```python
if total_tokens > LIMIT:
    history = [history[0]] + history[-10:]  # 滑动窗口截断！
```

只要跑一次真实多步任务，这行代码立刻会引发两类灾难：

1. **协议直接报 HTTP 400 崩溃**：如果 `history[-10]` 恰好落在了某条 `Role.TOOL` 消息上，而触发它的那条 `Role.ASSISTANT(tool_calls=[...])` 被切在了第 `-11` 位丢掉了，API 会立刻因为“孤儿 `tool_call_id`”拒收整条请求！
2. **严重失忆与重复返工**：最开始的原始需求、第 3 步定位到的根因、第 7 步已经改过且通过测试的文件清单全在 `history[1:-10]` 里被无情抹掉；模型瞬间失忆，把刚修好的代码又当成新问题重新翻查一遍。

真正的生产级长程 Harness，绝不用粗暴的滑动窗口切头，而是采用**「两级递进压缩（Pruning → Compaction）+ 不可变 JSONL Rollout 日志」**的组合拳——既能把工作记忆压缩 70% 以上，又能在磁盘上 100% 无损保留完整时间线，随时支持 **Resume（断点续跑）、Fork（分叉试探）与 Rewind（时间倒流）**。

---

## 8.1 两级压缩策略：先“拧干水分”，再“语义折叠”

统计真实 Coding Agent 的多轮上下文构成，你会发现一个惊人的分布：**大约 65%–80% 的 Token 并不是用户的提问或模型的推理，而是早期已经过时的冗长工具输出**（比如 15 轮前读过的一整个配置文件、早就修完的报错堆栈）。

因此，上下文瘦身应当按成本从低到高分为两级：

```mermaid
flowchart LR
    H["当前历史超预算<br/>needs_compaction = True"] --> T1["Tier 1: Tool-Output Pruning<br/>保留最近 K 条工具输出<br/>更早的大输出替换为单行存根"]
    T1 --> Check{"已回到安全水位?"}
    Check -->|"是（零额外 LLM 调用！）"| Done["继续执行下一轮"]
    Check -->|"仍超阈值"| T2["Tier 2: Semantic Compaction<br/>在合法边界切分旧历史<br/>折叠为结构化 Checkpoint 摘要"]
    T2 --> Done
```

### Tier 1：工具输出裁剪（Tool-Output Pruning）

在 [`code/mini_harness/compaction.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/compaction.py) 中，`prune_old_tool_outputs` 完整保留 `Role.TOOL` 消息节点与 `tool_call_id` 配对结构，只把倒数第 `keep_recent_tool_messages` 条之前的冗长正文替换成一行极短存根：

```python
stub = (
    f"[Pruned verbose output from tool '{msg.name}' ({len(msg.content)} chars). "
    f"Head: {first_line!r}]"
)
```

这样做有三个立竿见影的好处：
- **零 LLM 调用成本、毫秒级完成**；
- **模型依然知道自己调过什么工具、读过哪个文件**，需要时可以按需重读；
- **绝不会破坏 `tool_call_id` 配对不变量**，往往一次就能瞬间回收 50%–70% 的无效 Token！

> [!TIP]
> **关于 Pruning 与 Prompt Cache 的权衡**：注意修改历史里的旧消息会让修改点之后的 KV Cache 失效一次。因此**绝对不要每跑一步就裁剪一次**！正确做法是把 Pruning 与 Compaction 设为“滞回区间（Hysteresis）”——例如涨到 **78%** 才触发一次大扫除，一口气清回 **40%**，然后接下来十几轮再次享受 90%+ 的连续高缓存命中！

### Tier 2：边界安全的语义压缩（Semantic Compaction）

当即使裁剪完旧工具输出，对话历史依然逼近窗口上限时，才触发 Tier 2 的 `compact_history`：

1. **永不拆散工具调用对**：在计算切分点 `cut = len(body) - keep_recent_messages` 后，加入一行极其关键的守护循环：
   ```python
   # 只要切分点落在 TOOL 消息上，就继续往前挪，保证 ASSISTANT(tool_calls) 与其全部 TOOL 结果同进同退！
   while cut > 0 and body[cut].role == Role.TOOL:
       cut -= 1
   ```
2. **结构化摘要提示词（Structured Compaction Prompt）**：在生产环境里，传给 `compact_history(..., summarizer=...)` 的应当是一次专门的 LLM 摘要调用，并强制要求按固定槽位输出，绝不允许自由散文式总结：
   - **原始目标与硬约束**：用户最初要做什么、有哪些禁止事项；
   - **已修改的文件与关键决定**：改了哪几个文件、为什么选这个方案而非另一个方案；
   - **当前进度与未解问题**：哪些测试已过、当前卡在哪个具体报错与行号；
   - **下一步明确行动**：紧接着要做的第一件事是什么。

---

## 8.2 外化状态：为什么不能只靠“对话记忆”管长任务？

哪怕 Compaction 写得再精细，经过 3 次连续压缩（摘要的摘要的摘要），细节仍不可避免地衰减。

应对超长任务（如跨 30 个文件的大重构）的终极技巧是 **State Externalization（状态外化）**：把易碎的短期对话记忆，落成工作区或会话存储里的一份结构化真相文件（例如任务清单 `TaskState`、设计文档 `plan.md`、或者第 7 章挂在尾部的 `<active_plan>`）：

- 每次完成一个子里程碑，更新外化计划状态；
- 哪怕上下文压缩了 5 次，甚至进程重启换了一个全新的模型实例，只要重新读取外化计划 + `git diff`，Agent 就能在 1 秒内精确恢复战斗状态，彻底告别“做到第 4 步忘了第 1 步”。

---

## 8.3 从 0 实现：不可变 JSONL Rollout 持久化与时间旅行

内存里的 `self.history` 是易失且被压缩过的**工作视图（Working View）**；而在磁盘上，一个负责任的 Harness 必须同时维护一份**只追加、永不覆盖的真相日志（Append-Only JSONL Rollout Store）**。

来看 [`code/mini_harness/compaction.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/compaction.py) 中的 `RolloutStore`，不到 80 行代码就赋予了 Agent 三大超能力：

1. **Resume（崩溃秒级恢复）**：每产生一条消息即追加写入一行 JSONL（`{"seq": ..., "timestamp": ..., "message": ...}`）；即使机器断电或终端意外关闭，重启后 `resume_messages()` 原样恢复现场；
2. **Rewind（时间倒流回溯）**：Agent 在第 12 步走入死胡同把代码改乱了？调用 `rewind_to(seq=8)`（采用写 `.jsonl.tmp` 再原子 `replace` 的安全落盘方式），配合 `git checkout`，瞬间把对话与工作区一起倒带回健康检查点；
3. **Fork（会话分叉试探）**：面对两种重构方案拿不准？用 `fork_to("branch_b.jsonl", up_to_seq=6)` 从同一个检查点零成本分叉出两条独立会话分别验证，互不污染！

```mermaid
gitGraph
    commit id: "seq=1 User Goal"
    commit id: "seq=2..4 Explore Repo"
    commit id: "seq=5 Root Cause Found"
    branch fork_plan_b
    checkout fork_plan_b
    commit id: "seq=6b Refactor via Adapter"
    checkout main
    commit id: "seq=6a Patch in Place"
    commit id: "seq=7a Tests Pass"
```

在 [`code/tests/test_part3_context.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py) 中，我们完整验证了：
- Tier 1 Pruning 一次性回收超过 500 字符旧工具输出，同时保留最新一条工具结果完好；
- Tier 2 Compaction 显著降低总 Token 数，且逐条断言**绝不产生孤儿 `Role.TOOL` 消息**；
- `RolloutStore` 的 `append` → `resume_messages` → `fork_to` → `rewind_to` 全链路无损通过。

---

## 8.4 工业级对照：Codex 与 Claude Code 的压缩与持久化

- **OpenAI Codex (`codex-rs`)**：将每次会话完整记录为 `~/.codex/sessions/.../rollout-*.jsonl` 事件流，原生支持 `codex resume` 与 `codex fork`；在上下文接近上限时支持手动 `/compact` 与自动 Compaction，并利用 Responses API 原生压缩能力保留关键推理状态。
- **Claude Code**：内置两级上下文瘦身（微压缩清理旧工具输出 + 全量 `/compact` 摘要压缩），支持 `--resume` / `--continue` 与 Rewind 回滚检查点，同时借助外化的 Todo/Plan 工具在压缩前后保持任务进度不丢。

---

## 8.5 反模式与排坑清单

1. **边压缩边覆写原始日志文件**：压缩是有损操作！磁盘上的 JSONL Rollout 必须永远保留压缩前的完整历史（或把压缩事件作为新条目追加记录），否则一旦摘要漏掉关键细节，连人工排错和第 14 章的轨迹回溯都会永久丢失数据。
2. **每轮都轻微裁剪旧历史**：看似每轮省了 500 Token，实则让前方 KV Cache 轮轮失效，最终账单反而暴涨 4 倍。务必坚持“高水位触发 → 一次性降回低水位”的滞回策略。
3. **压缩时忘记给 `summarizer` 指定“保留精确文件路径、函数名、报错原文”**：空泛的“我修复了认证模块的若干问题”对后续步骤毫无用处，必须强制保留可验证的硬标识符。

解决了单个会话内部的“短期工作记忆与压缩回溯”，最后一个上下文难题随之而来：**今天好不容易踩坑总结出的“这个仓库必须用 `PYTHONPATH=code pytest` 跑测试”，明天开一个新会话，Agent 怎么才能记住，又不被恶意网页投毒？** 下一章我们进入 **长期记忆、代码检索与跨会话学习**。
