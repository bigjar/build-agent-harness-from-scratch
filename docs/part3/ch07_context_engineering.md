# 第 7 章：Context Engineering——上下文装配与注意力预算

> **本章配套源码**：[code/mini_harness/context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/context.py) · [code/tests/test_part3_context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py)

---

## 引子：为什么 200K 上下文的模型，在第 25 步就“变傻”了？

很多团队第一次做长程 Agent 时，都会迷信“超大上下文窗口”——既然模型支持 200K Token，那我把整个项目的 README、30 个工具的详细说明书、当前 Git 状态、所有读过的文件和历史日志全都塞进去，模型不就什么都知道了吗？

上线后他们立刻撞上了一堵看不见的墙——业界称之为 **Context Rot（上下文腐化）**：

- 前 5 轮对话，Agent 逻辑清晰、严格遵守仓库规范；
- 到了第 25 轮（上下文刚用到 95K，连窗口一半都没到），它突然**忘记了 System Prompt 里写死的“不要修改数据库迁移文件”**，开始反复重新读取 10 轮前已经读过的文件，甚至把已经修好的代码又改回旧 Bug！

原因并不神秘。从 Transformer 注意力机制的本质来看（回顾姊妹篇《从 0 到 1 构建大语言模型》第 6 章），SoftMax 归一化的注意力权重总和永远为 $1$：

$$\sum_{j=1}^{L} \alpha_{i,j} = 1$$

当上下文长度 $L$ 里混入了 80% 的过时测试日志、无关文件内容和重复提示词时，真正关键的指令与代码变更轨迹分摊到的注意力密度被严重稀释，叠加经典的 **Lost-in-the-Middle（中间迷失）** 效应，模型表现自然断崖式下滑。

于是，AI 工程的重心从 2023 年的 *Prompt Engineering（雕琢一句提示词）*，全面升级为今天的 **Context Engineering（上下文工程）**：

> **在每一轮推理的有限注意力预算里，以最低的成本、最高的 KV Cache 命中率，精确编排「此刻模型真正需要看到的最小充分信息集合」。**

---

## 7.1 分层上下文装配：静态前缀与动态尾注的严格隔离

一个生产级 Harness 发给模型的消息列表，绝不是一锅乱炖的字符串，而是按**“变化频率从低到高”**严格分层的精密结构：

```mermaid
flowchart TD
    subgraph Static["🔒 静态可缓存前缀（Prefix-Stable，极少变动，KV Cache 命中区）"]
        L0["Layer 0: 工具 Schema 集合（按名称严格排序）"]
        L1["Layer 1: System Prompt（角色边界与不可变安全宪法）"]
        L2["Layer 2: Developer Instructions + 仓库规范（AGENTS.md / CLAUDE.md）"]
        L3["Layer 3: 只追加历史对话（Append-Only Conversation History）"]
        L0 --> L1 --> L2 --> L3
    end
    subgraph Dynamic["⚡ 动态尾注（Volatile Tail，每轮可刷新，不破坏前方缓存）"]
        L4["Layer 4: 实时环境状态（git branch / 打开文件 / 当前时钟）"]
        L5["Layer 5: 外化活跃计划（Active Plan / Todo Checklist）"]
        L4 --> L5
    end
    Static --> Dynamic
```

请重点体会这个布局的一石二鸟之妙：

1. **完美兼顾第 3 章的 KV Cache 经济学**：因为时钟、Git 变更、当前活跃计划等高频变化信息被精准放置在**序列最末尾的动态尾注**里，前方的 Tools + System + `AGENTS.md` + 历史消息逐字节零改动，缓存命中率稳稳维持在 80%–95%！
2. **顺应 Recency Bias（近因偏置）治好“遗忘症”**：模型对序列最开头（Primacy）和最末尾（Recency）的注意力最强。把**不变的宪法放最头**，把**当前任务进度 `<active_plan>` 放最尾**，即使跑到第 40 步，模型每一步都能在离生成位置最近的地方看到“我现在做到第几步了、最终目标是什么”，彻底消灭长程任务漂移！

---

## 7.2 从 0 实现：`ContextAssembler` 与 `ContextBudget`

在 [`code/mini_harness/context.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/context.py) 中，我们先用 `ContextBudget` 算清每一轮的注意力与容量硬账：

```python
@dataclass
class ContextBudget:
    context_window: int = 128_000
    reserved_output_tokens: int = 8_000
    compaction_trigger_ratio: float = 0.78

    @property
    def usable_input_tokens(self) -> int:
        return self.context_window - self.reserved_output_tokens

    @property
    def compaction_threshold(self) -> int:
        return int(self.usable_input_tokens * self.compaction_trigger_ratio)
```

为什么要把压缩触发阈值设在可用输入窗口的 **75%–80%**，而不是等到 99% 才报警？
- 既要为下一次工具可能返回的突发大输出（如 8,000 字符的测试报告）留足安全余量，避免请求直接撞上 API 的 `context_length_exceeded` 硬错；
- 又要在 Context Rot 显著恶化前提前把旧噪音清出去，保持模型始终工作在“高智商舒适区”。

再看 `ContextAssembler.assemble()` 如何实现静态前缀加载（自动发现仓库根目录下的 `AGENTS.md` / `CLAUDE.md`）与动态尾注分离：

```python
def assemble(
    self,
    history: Sequence[Message],
    *,
    volatile_env: dict[str, str] | None = None,
    active_plan: str = "",
) -> ContextSnapshot:
    static_msgs = self.build_static_prefix()
    body = [m for m in history if m.role not in (Role.SYSTEM, Role.DEVELOPER)]
    prefix_msgs = static_msgs + body

    tail_msgs: list[Message] = []
    tail_sections: list[str] = []
    if volatile_env:
        env_lines = "\n".join(f"- {k}: {v}" for k, v in sorted(volatile_env.items()))
        tail_sections.append(f"<environment_state>\n{env_lines}\n</environment_state>")
    if active_plan:
        tail_sections.append(f"<active_plan>\n{active_plan.strip()}\n</active_plan>")
    if tail_sections:
        tail_msgs.append(
            Message(role=Role.DEVELOPER, content="\n\n".join(tail_sections), metadata={"volatile": True})
        )
    ...
```

在 [`code/tests/test_part3_context.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py) 的 `test_context_assembler_preserves_cache_prefix_when_volatile_env_changes` 中，我们配合第 3 章的 `PromptCacheTracker` 做了一个精准断言：当下一轮的 `clock` 从 `10:00:01` 变为 `10:00:09`、`active_plan` 从 `Step 1` 变为 `Step 2` 时，**前缀断裂点精确落在最后一条消息（`diverge_idx == len(messages) - 1`）**，前方全部静态指令、仓库规范与历史记录 100% 命中缓存！

---

## 7.3 渐进式披露（Progressive Disclosure）：对抗信息过载的核心武器

除了“放哪里”，Context Engineering 还要回答**“什么时候放”**。

面对一个包含 100 篇文档、50 个业务 Skill 和 40 个外部 MCP 工具的大型工作区，最糟糕的做法是在会话第 1 步就把所有文档和工具定义全塞进上下文（启动还没说话就烧掉 40,000 Token）。

正确范式是 **渐进式披露（Progressive Disclosure）**——模仿人类查资料的方式，把信息拆成三层按需加载：

| 层级 | 加载时机 | 典型 Token 开销 | 内容示例 |
| :--- | :--- | :--- | :--- |
| **L1：目录索引（Always-on）** | 会话启动注入静态前缀 | 极小（20–50 tokens/项） | 仓库顶层 `AGENTS.md`、可用 Skill 名称与一句话简介 |
| **L2：按需拉取（On-demand）** | 模型识别相关任务后调用工具加载 | 中等（500–2,000 tokens） | 具体某份 `SKILL.md` 正文、子目录局部规范、激活特定 MCP 工具 Schema |
| **L3：精准切片（Targeted）** | 具体执行阶段按行号/关键词拉取 | 受控（截断上限内） | 目标源码的 50–150 行切片、落盘大日志的 `grep` 命中片段 |

这个原则不仅贯穿本章的 `ContextAssembler`，也是第 11 章 `SkillRegistry` 与 `LazyToolIndex` 的共同灵魂。

---

## 7.4 工业级对照：Codex 与 Claude Code 的分层指令与上下文策略

- **OpenAI Codex (`codex-rs/context-fragments` & `core`)**：实现了从全局 `~/.codex/AGENTS.md` → 仓库根 `AGENTS.md` → 当前工作子目录 `AGENTS.md` 的**层级继承与就近覆盖**；把运行环境、工作目录、Git 分支与沙箱权限作为结构化上下文片段统一管理，并在上下文逼近阈值时自动切换压缩策略。
- **Claude Code**：同样采用 `CLAUDE.md` 分层发现机制，利用 `<system-reminder>` 标签在尾部注入当前状态、文件变更提醒与 Todo 列表；通过“只展示轻量目录 + 按需读文件/Skill”把初始冷启动开销压到极低，极大延长单会话的高质量工作寿命。

---

## 7.5 反模式与排坑清单

1. **把所有子目录的文档在启动时一股脑全塞进 System Prompt**：不仅浪费首轮 Token，还会让前端文档的规则去干扰后端任务的判断。坚持“根规范常驻 + 子目录按需加载”。
2. **在多轮历史里不断往最前面动态插入“最新提醒”**：每往前插一次，后面整段对话的 KV Cache 全部报废。任何动态变化的状态必须永远追加在尾部（或只替换最末尾那条 volatile 消息）。
3. **不给模型留足 `reserved_output_tokens`**：用满 126K/128K 才想起压缩，会导致模型连一次完整的 `apply_patch` 输出空间都不够，回复被生生截断在半截 JSON 里。

既然我们已经能优雅地“装入上下文”，那么当长任务真的跑了 40 轮、`needs_compaction` 亮起红灯时，该怎么安全地“卸载旧包袱”而不失忆、不破坏协议？下一章我们进入 **上下文压缩（Compaction）、检查点与 JSONL 会话回溯**。
