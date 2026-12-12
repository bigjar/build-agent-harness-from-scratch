# 第 8 章：上下文压缩（Compaction）、检查点与会话回溯

> **本章配套源码**：[code/mini_harness/compaction.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/compaction.py) · [code/tests/test_part3_context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py)

---

## 引子：一行“偷懒的滑动窗口” `messages[-10:]`，如何同时制造两场灾难？

终于，你的 Agent 在一个棘手的多模块重构任务里跑到了第 28 步，输入 Token 冲破了 100K 警戒线。赶工的工程师心想：“超长了？切掉前面旧的，只留 System Prompt 和最近 10 条消息不就行了！”于是敲下这行看似机智的代码：

```python
if total_tokens > LIMIT:
    history = [history[0]] + history[-10:]
```

不到十分钟，线上同时炸出了两场极具喜剧色彩的悲剧：

1. **悲剧一（当场 HTTP 400 暴毙）**：`history[-10]` 恰好砍在了一条 `Role.TOOL(tool_call_id="call_19")` 上，而发出 `call_19` 的那条 `Role.ASSISTANT` 被无情丢在了第 `-11` 位！下一次发请求，模型 API 直接冷酷回绝：`HTTP 400: Invalid 'messages': role 'tool' must follow a preceding message with 'tool_calls'`；
2. **悲剧二（严重失忆症“土拨鼠之日”）**：就算运气好没切在 `TOOL` 上，第 1 步的用户原始需求、第 4 步找到的根因、第 9 步已经改过且通过测试的 3 个文件全被切没了。模型瞬间变成电影《记忆碎片》里的主角——睁开眼发现自己在改 `auth.py`，完全不记得为什么要改，又把前 15 步重跑了一遍！

还有一个更隐蔽的**悲剧三（隐藏在 `ContextAssembler` 联调里的暗坑）**：如果你在第 7 章把 `<environment_state>` 和 `<active_plan>` 作为 `Role.DEVELOPER(metadata={"volatile": True})` 放到了序列末尾，而压缩函数傻傻地写了一句 `pinned = [m for m in messages if m.role in (SYSTEM, DEVELOPER)]`，就会把**动态尾注一把拽到静态前缀最前面**，亲手击穿 KV Cache！

本章我们用两件工业级兵器彻底终结这三场灾难：**两级滞回压缩（Tier-1 Tool Pruning → Tier-2 Boundary-Safe Compaction）**，以及**不可变 JSONL Rollout 时间旅行日志（Resume / Fork / Rewind）**。

---

## 8.1 破局策略：先“拧干 70% 的水分”，再“语义折叠”

拿放大镜统计真实 Coding Agent 跑完 30 步的上下文成分表，结果往往出人意料：

| 消息类型 | 占比（典型 30 步 Coding 会话） | 时效性 | 压缩策略 |
| :--- | :--- | :--- | :--- |
| System + Tools + `AGENTS.md` | 6%–10% | 永久有效 | **严禁压缩**（保持静态前缀） |
| 用户提问与关键决策对话 | 10%–15% | 高价值，决定方向 | 仅在 Tier-2 折叠为结构化摘要 |
| **10 轮前读过的文件全文与旧测试日志** | **65%–80%！** | **几乎完全过时** | **Tier-1 零成本瞬间拧干！** |

看明白这张账单，你就懂了为什么一流 Harness 绝不会动不动就调大模型做全量总结——而是分**两级递进瘦身**：

```mermaid
flowchart LR
    Full["上下文水位突破 78%<br/>(滞回上限触发)"] --> T1["Tier 1: Tool-Output Pruning<br/>保留最近 K=4 条工具原文<br/>更早的大输出替换为 1 行存根<br/>⚡ 0 LLM 费用 · 毫秒级"]
    T1 --> Check{"水位已降至 50% 以下?"}
    Check -->|"是"| Go["继续主循环<br/>享受下一波连续高 Cache 命中"]
    Check -->|"仍偏高"| T2["Tier 2: Semantic Compaction<br/>在合法非 TOOL 边界切分旧历史<br/>折叠为结构化 Checkpoint 摘要<br/>保留静态前缀与末尾 volatile 尾注"]
    T2 --> Go
```

### Tier 1：零成本“拧干水分”（`prune_old_tool_outputs`）

在 [`code/mini_harness/compaction.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/compaction.py) 中，`prune_old_tool_outputs` 完整保留每一条 `Role.TOOL` 消息骨架与 `tool_call_id`（**永远不破坏配对不变量！**），只把倒数第 `keep_recent_tool_messages` 条之前的冗长正文压缩成极短的一行存根：

```python
stub = (
    f"[Pruned verbose output from tool '{msg.name}' ({len(msg.content)} chars). "
    f"Head: {first_line!r}]"
)
```

- **零额外模型调用、0.1 毫秒执行完毕**；
- 往往一刀就能砍掉 **55%–75%** 的废话 Token；
- 模型依然能从存根里看清“我 12 轮前读过 `auth.py`”，真要重看随时再读就是了！

!!! tip "滞回压缩（Hysteresis）：为什么绝对不能“每跑一步就裁剪一次”？"
    这是一个极容易踩中的经济陷阱：如果你写成了“每走一步就把倒数第 5 条工具输出裁剪掉”，看似每次上下文都特别清爽，实则**每一步都在篡改历史中部，导致后面的 KV Prompt Cache 步步全部失效，账单反而暴涨 4 倍！**
    正确做法像空调恒温器一样设置**滞回区间**：涨到 **78%** 才触发一次大扫除，一口气清回 **40%**，然后接下来十几步保持纯 Append-Only，稳稳吃满 90%+ 的缓存折扣！

### Tier 2：边界安全的语义折叠（`compact_history`）

当连裁剪旧工具输出都压不住水位时，才启动 Tier-2 语义压缩。这里必须焊死两条代码级不变量（见 [`code/mini_harness/compaction.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/compaction.py)）：

1. **绝不拆散 `ASSISTANT` 与 `TOOL` 配对**：
   ```python
   cut = len(body) - keep_recent_messages
   while cut > 0 and body[cut].role == Role.TOOL:
       cut -= 1  # 宁可多留几条最近消息，绝不制造孤儿 TOOL！
   ```
2. **绝不把尾部 `volatile=True` 动态消息提拔进静态前缀**：
   ```python
   pinned = [m for m in messages if m.role in (Role.SYSTEM, Role.DEVELOPER) and not m.metadata.get("volatile")]
   volatile_tail = [m for m in messages if m.role in (Role.SYSTEM, Role.DEVELOPER) and m.metadata.get("volatile")]
   new_msgs = pinned + [summary_msg] + recent + volatile_tail
   ```

### 压缩提示词怎么写才不会“越压越糊涂”？

在生产中传给 `compact_history(..., summarizer=...)` 的 LLM 摘要提示词，**严禁写成“请总结以上对话”**！自由散文总结一定会把最值钱的精确文件路径、函数名和报错堆栈全抹平。必须强制使用**五槽位结构化模板**：

```text
1. [Original Goal & Hard Constraints] 用户的核心目标与明确禁令（原样保留关键约束）
2. [Files Modified & Key Decisions] 已修改的文件路径、核心改动摘要，以及为什么放弃了备选方案
3. [Verified Facts & Errors] 已经确认的根因、精确报错原文、已通过/仍失败的测试命令与结果
4. [Open Questions / Blockers] 尚未解决的阻塞点
5. [Immediate Next Step] 恢复上下文后紧接着要执行的第一步动作
```

---

## 8.2 外化真相：为什么超长任务不能只押宝“对话记忆”？

即使摘要模板写得像诗一样工整，经过 4 次连续压缩（摘要的摘要的摘要的摘要），细节仍会像 JPEG 反复重压一样逐渐模糊。

工业界跑通 100 步超大重构任务的终极心法叫做 **State Externalization（状态外化）**：
- 把易碎的短期对话记忆，持续同步到工作区外化状态（如 `plan.md` / 结构化 `TaskState` / Git Commit 历史），并通过第 7 章的尾部 `<active_plan>` 挂在每轮视野最前方；
- 哪怕会话压缩了 5 次，甚至进程重启换了个全新空会话，Agent 读一眼外化计划 + `git diff`，1 秒钟就能恢复 100% 战斗力！

---

## 8.3 给 Agent 装上“时间机器”：不可变 JSONL Rollout（Resume / Fork / Rewind）

请严格区分两份数据：
- **内存里的 `history`**：是可以被 Pruning、被 Compaction 瘦身的**工作视图（Working View）**；
- **磁盘上的 `rollout.jsonl`**：是只追加、永不涂改的**完整真相账本（Immutable Source of Truth）**！

来看 [`code/mini_harness/compaction.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/compaction.py) 中仅 72 行的 `RolloutStore` 如何用最朴素的 JSONL 文件赋予 Agent 三大超能力：

```mermaid
gitGraph
    commit id: "seq=1 User Goal"
    commit id: "seq=2..4 Explore Code"
    commit id: "seq=5 Root Cause Found"
    branch fork_plan_b
    checkout fork_plan_b
    commit id: "seq=6b 试探方案 B：引入适配器"
    checkout main
    commit id: "seq=6a 方案 A：原地最小修改"
    commit id: "seq=7a Tests Pass ✅"
```

1. **Resume（崩溃秒级续命）**：每步事件实时追加一行 JSON，哪怕电脑突然没电或终端断连，重启后 `store.resume_messages()` 原样接续；
2. **Rewind（后悔药时间倒流）**：Agent 在第 12 步走入死胡同把代码改乱了？调用 `store.rewind_to(seq=5)`（先写 `.jsonl.tmp` 再原子 `os.replace` 防断电损文件），配合 `git checkout`，一秒回到健康检查点重新决策；
3. **Fork（平行宇宙分叉试探）**：重构遇到两条路拿不准？`store.fork_to("branch_b.jsonl", up_to_seq=5)` 零成本克隆一份会话分叉，同时跑通两种方案择优录取！

---

## 8.4 源码级工业解剖：`codex-rs` 的精细压缩体系

如果你去翻看工作区里的 `codex-rs/core/src/`，会惊讶地发现仅仅围绕“上下文压缩”这一件事，OpenAI 就写了近十个专用文件：`compact.rs`、`compact_token_budget.rs`、`compact_remote_history.rs`、`compact_retained_tool_outputs.rs`、`compact_model_fallback.rs`……

其中一个极妙的真实细节藏在 `compact_retained_tool_outputs.rs` 里：不是所有工具输出都一刀切删掉，对于带有 `client_authored` 标记的关键合成工具输出，系统会在 Token 预算内采取**“整块保留或整块丢弃”**策略，避免把半截关键上下文留在历史里误导模型；此外，当主模型压缩失败时还有 `compact_model_fallback.rs` 兜底降级！

**Claude Code** 同样采用两级瘦身（微压缩清旧工具输出 + 全量 `/compact` 摘要），并将完整会话沉淀为本地 JSONL transcript 支持 `--resume` 与检查点回滚。

---

## 8.5 反模式与本章动手实验

### 三大压缩与持久化反模式
1. **压缩后直接覆写覆盖原 JSONL 文件**：压缩是有损的！磁盘上的真相日志必须保留完整原始记录，否则事后排错和第 14 章的训练轨迹挖掘都会丢失关键现场。
2. **滑动窗口盲切 `history[-N:]`**：轻则丢失原始目标，重则切出孤儿 `Role.TOOL` 直接把整个会话送进 HTTP 400 坟墓。
3. **在压缩时把尾部动态 `DEVELOPER` 消息提拔到头部**：静默摧毁下几轮的全部 KV Cache 命中率。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part3_context.py -k test_pruning -v`，重点观察最后一个断言：`assert compacted[-1].metadata.get("volatile") is True`，确认动态尾注纹丝不动留在末尾，且没有任何孤儿 `Role.TOOL` 产生；
2. 思考题：如果在磁盘 `RolloutStore` 上记录“压缩事件”而不覆盖历史，你会怎么设计 JSONL 的事件类型（提示：追加一条 `{"type": "compaction_checkpoint", "replaces_up_to_seq": 18, "summary": "..."}`），让 `resume_messages()` 既能加载瘦身后的快速工作视图，又能随时按需回看 `seq=1..18` 的完整原始记录？

单次会话的短期工作记忆已经能自由伸展、压缩与穿越时空。可第二天你打开一个全新会话时，Agent 还是会把昨天踩过的环境坑再踩一遍——下一章，我们打造跨会话的 **长期记忆、Agentic Search 与防投毒信任门禁**！
