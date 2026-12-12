# 第 7 章：Context Engineering——上下文装配与注意力预算

> **本章配套源码**：[code/mini_harness/context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/context.py) · [code/tests/test_part3_context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py)

---

## 引子：标称 200K 上下文的顶级模型，为什么跑到第 25 步就患上了“健忘症”？

很多团队第一次搭长程 Coding Agent 时，都有一种朴素的“土豪心态”：

> “现在的模型支持 200K Token，差不多能装下整本《三体》了！我把公司 15 份架构文档、30 个工具的详尽手册、当前 Git 状态、所有打开过的文件和历史测试日志全塞进去——它信息最全，岂不是最聪明？”

上线实测不到两天，所有人傻眼了——模型上演了一出经典的**“高开低走”**：
- **第 1–5 步（上下文 12K）**：才华横溢，严格遵守“禁止修改数据库迁移脚本”的规矩，改代码干净利落；
- **第 25 步（上下文 95K，连窗口一半都没到！）**：画风突变——它忘了 20 分钟前刚刚读过 `auth.py`，又把它重读一遍；忘了“别动迁移脚本”的禁令，顺手改了 `0014_init.sql`；甚至把第 8 步刚刚修好的一个边界判断又改回了旧 Bug！

业界给这种诡异的退化起了一个极其传神的名字：**Context Rot（上下文腐化）**。

为什么模型还没撞上 200K 的硬天花板，智商就先打了对折？

回顾姊妹篇 [《从 0 到 1 构建大语言模型》](https://bigjar.github.io/build-llm-from-scratch/) 第 6 章的注意力公式：无论上下文塞了 5,000 个 Token 还是 150,000 个 Token，每个 Query 位置经过 SoftMax 归一化后，分配给所有历史 Token 的注意力总和**永远恒等于 $1$**：

$$\sum_{j=1}^{L} \alpha_{i,j} = 1$$

你可以把注意力想象成**一盏亮度固定的聚光灯**：
- 舞台上只有 5 件关键道具（精确的代码片段、核心需求、当前计划），每件道具照得纤毫毕现；
- 舞台上堆满了 80,000 个 Token 的过期日志、全量依赖表和 15 份不相关的文档，灯光被摊薄成一片昏暗的雾霾；再叠加经典的 **Lost-in-the-Middle（中间迷失）**——模型对序列最开头（Primacy）和最末尾（Recency）的记忆最清晰，而对夹在中间几万字里的关键约束视而不见！

这就是为什么 AI 工程在 2025–2026 年完成了从 *Prompt Engineering（抠字眼写提示词）* 到 **Context Engineering（上下文工程）** 的跃迁：

> **Context Engineering 的本质，是在有限的注意力预算里，用最高的 KV Cache 命中率、最低的信噪比损耗，为模型在「此刻这一步」精准装配出最小充分信息集合。**

---

## 7.1 黄金布局：为什么必须把“静态宪法”钉在开头，把“动态状态”甩到末尾？

如果同时让你满足两个看似矛盾的要求，你该怎么排布发给模型的 `messages` 列表？
- **要求 A（省钱提速）**：第 3 章讲过，前面前缀只要变动 **1 个字节**，后面整段历史的 KV Cache 全部报废；
- **要求 B（保持清醒）**：每跑一步，Git 分支状态、当前打开文件、任务进度清单 `<active_plan>`、甚至当前时钟都在变，而且模型必须在离生成位置最近的地方看到当前做到哪一步了！

答案优雅得令人拍案叫绝——**按“变化频率从低到高”严格分层，把一切高频变动信息驱逐到序列最末尾的动态尾注（Volatile Tail）**：

```mermaid
flowchart TD
    subgraph Static["🔒 静态可缓存前缀（Prefix-Stable，KV Cache 90%+ 命中区）"]
        L0["Layer 0: 工具 Schema（按字典序永久锁定）"]
        L1["Layer 1: System Prompt（角色宪法与不可变安全底线）"]
        L2["Layer 2: Developer Instructions + 仓库规范（AGENTS.md / CLAUDE.md）"]
        L3["Layer 3: 只追加历史对话（Append-Only History）"]
        L0 --> L1 --> L2 --> L3
    end
    subgraph Dynamic["⚡ 动态尾注（Volatile Tail，每轮刷新，绝不击穿前方缓存！）"]
        L4["Layer 4: 实时环境快照（git branch / clock / modified files）"]
        L5["Layer 5: 外化活跃计划（Active Plan / Todo Checklist）"]
        L4 --> L5
    end
    Static --> Dynamic
```

请细细品味这个布局的**一石二鸟**之妙：

1. **完美守住 KV Cache**：哪怕下一轮的 `clock` 从 `10:00:01` 变成 `10:00:09`、`active_plan` 从 `Step 1` 更新成 `Step 2`，变化只发生在最后那一条 `metadata={"volatile": True}` 的尾部消息上——前方几万 Token 的工具、宪法、仓库规范与历史对话**逐字节零改动，缓存 100% 命中**！
2. **顺应 Recency Bias（近因偏置）专治健忘症**：把“绝对不许动数据库迁移”这类不变宪法放最开头，把“当前总目标 + 已完成 1/2/3 + 正在做第 4 步”的 `<active_plan>` 放在紧贴模型输出的最末尾——即使任务跑到了第 40 步，模型每一步抬眼就能看到最清晰的路标，绝不会跑偏！

---

## 7.2 从 0 实现：`ContextBudget` 与 `ContextAssembler`

在 [`code/mini_harness/context.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/context.py) 中，我们先用 `ContextBudget` 为每一轮推理画好三条红线：

```python
@dataclass
class ContextBudget:
    context_window: int = 128_000
    reserved_output_tokens: int = 8_000     # 必须给模型留足吐出大补丁的输出空间！
    compaction_trigger_ratio: float = 0.78  # 78% 即亮黄灯，绝不等 99% 撞墙

    @property
    def usable_input_tokens(self) -> int:
        return self.context_window - self.reserved_output_tokens

    @property
    def compaction_threshold(self) -> int:
        return int(self.usable_input_tokens * self.compaction_trigger_ratio)
```

为什么要提前在 **78%** 触发压缩，而不是用满 98%？
- 第一，**安全垫**：下一轮万一某个测试工具吐出 8,000 字符报错，没留安全垫会直接撞上 API 的 `context_length_exceeded` 硬错；
- 第二，**智商舒适区**：绝大多数模型在上下文超过 75%–80% 后注意力稀释会急剧加速，提前瘦身等于让模型始终保持满血状态。

再看 `ContextAssembler.assemble()` 如何自动装载仓库级规范（`AGENTS.md` / `CLAUDE.md`），并把动态状态安全隔绝在尾部：

```python
tail_sections: list[str] = []
if volatile_env:
    # 同样必须 sorted(volatile_env.items()) 保证确定性输出！
    env_lines = "\n".join(f"- {k}: {v}" for k, v in sorted(volatile_env.items()))
    tail_sections.append(f"<environment_state>\n{env_lines}\n</environment_state>")
if active_plan:
    tail_sections.append(f"<active_plan>\n{active_plan.strip()}\n</active_plan>")
if tail_sections:
    tail_msgs.append(
        Message(role=Role.DEVELOPER, content="\n\n".join(tail_sections), metadata={"volatile": True})
    )
```

在 [`code/tests/test_part3_context.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py) 的 `test_context_assembler_preserves_cache_prefix_when_volatile_env_changes` 中，我们把 `ContextAssembler` 和第 3 章的 `PromptCacheTracker` 接在一起做了一次精准手术级验证：当 `clock` 和 `active_plan` 连续变化时，**前缀断裂点精确等于 `len(messages) - 1`（最后一条动态消息）**，前方全部前缀与历史 100% 稳稳命中！

---

## 7.3 渐进式披露（Progressive Disclosure）：别在起跑线上背 50 斤砖头

搞定了“信息放哪儿”，下一个决定成败的问题是**“什么时候放”**。

设想一个大型企业仓库有 40 份团队规范文档、30 个专项 Skill、50 个 MCP 外部工具。如果在会话第 1 步就把它们全部塞进 System Prompt，还没等用户说出“帮我改一下 README 里的错别字”，就已经白烧了 40,000 Token！

顶级 Harness 普遍采用 **三层渐进式披露（Progressive Disclosure）**——就像人类工程师接手新项目，先看目录，需要哪块再翻哪页：

| 披露层级 | 注入时机 | 单项 Token 预算 | 典型载体 |
| :--- | :--- | :--- | :--- |
| **L1：目录索引（Always-on）** | 启动即装入静态前缀 | 极轻（20–50 tokens/项） | 仓库根 `AGENTS.md`（控制在 100 行内）、Skill 一句话索引表 |
| **L2：按需全文（On-demand）** | 模型判定相关后显式拉取 | 中等（500–2,000 tokens） | 具体 `SKILL.md` 正文、子目录局部 `AGENTS.md`、激活指定 MCP 工具 |
| **L3：精准切片（Targeted）** | 执行阶段按行号/正则精确读取 | 严格受控（ACI 截断内） | 目标源码 80 行切片、落盘大日志的 `grep` 命中片段 |

---

## 7.4 源码级工业解剖：翻开 `codex-rs/core/src/agents_md.rs` 看路径发现的安全细节

你以为“加载仓库里的 `AGENTS.md`”就是一句 `Path("AGENTS.md").read_text()`？翻开工作区里真实的 `codex-rs/core/src/agents_md.rs` 顶部文档注释，你会看到一线工程师踩完无数坑后沉淀出的精妙设计：

```text
1. 从当前工作目录（cwd）向上回溯，寻找 `project_root_markers`（默认为 `.git`）确定项目根目录；
   如果找不到任何标记，只检查当前目录。
2. 从项目根目录「自顶向下」一路走到当前工作目录（含两头），按顺序拼接沿途所有 `AGENTS.md`！
3. 绝对不会越过项目根目录继续往上爬（We do **not** walk past the project root）！
4. 配置文件中自定义 `project_doc_fallback_filenames` 时，任何包含操作系统路径分隔符（`/` 或 `\`）的条目
   在探测文件系统之前就会被直接丢弃！
```

看看这四条里暗藏的**两个神级工程考量**：
- **自顶向下拼接（根规范 → 子服务规范）**：越靠近子目录的 `AGENTS.md` 排在越后面，天然利用大模型的近因权重实现**“前端子目录规范覆盖 Monorepo 全局规范”**；
- **绝不越过 `.git` 根 + 严禁 fallback 文件名带路径分隔符**：防止你在 `/tmp/untrusted-repo` 里跑 Agent 时，它一路往上爬把你 `/Users/you/AGENTS.md` 里的私人信息读进去，也防止恶意配置里写 `../../.ssh/config` 借机套取宿主机文件！

另一边的 **Claude Code** 同样采用 `CLAUDE.md` 分层发现，并通过尾部 `<system-reminder>` 动态注入打开文件、Git 变更与 Todo 进度，与本章的 `ContextAssembler` 异曲同工。

---

## 7.5 反模式与本章动手实验

### 三大上下文装配反模式
1. **往仓库根 `AGENTS.md` 里贴进 4,000 字百科全书**：每句话都要在每一次对话的每一轮里重复计费和抢占注意力。全局 `AGENTS.md` 只放“每次必用”的硬规则，专项 SOP 全部拆成第 11 章的按需 Skill。
2. **把动态时钟、随机 Trace ID 或会频繁变化的进度条插在 System Prompt 头部**：等于亲手把第 3 章辛苦保住的 90% KV Cache 砸了个粉碎。
3. **只算输入窗口，不算 `reserved_output_tokens`**：输入塞到 126K / 128K 时，模型连吐出一个完整 3,000 Token 的多文件补丁的空间都没了，输出直接在半截 JSON 处被生生腰斩。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part3_context.py -k test_context_assembler -v`，试着在测试里把 `volatile_env` 故意拼进 `system_prompt` 里，观察 `PromptCacheTracker` 返回的 `diverge_idx` 如何瞬间从末尾退回第 0 块；
2. 思考题：仿照 `codex-rs/core/src/agents_md.rs`，给 `ContextAssembler._load_repo_instructions` 加上“从 `cwd` 向上找到 `.git` 根、再自顶向下按顺序拼接沿途所有 `AGENTS.md`”的 Monorepo 支持，同时确保绝不越过 `.git` 根目录。

我们已经学会了如何把信息优雅地“装进上下文”。可哪怕再精打细算，一个复杂重构任务跑到第 40 轮时，`needs_compaction` 终究还是会亮起红灯——下一章，我们拆解如何安全地“卸载旧包袱”、保留完整时间线，甚至赋予 Agent **分叉试探（Fork）与时间倒流（Rewind）**的超能力！
