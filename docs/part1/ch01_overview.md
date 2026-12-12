# 第 1 章：什么是 Agent Harness——为什么「模型之外的一切」决定成败

> **本章配套源码**：[code/examples/quickstart_loop.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/examples/quickstart_loop.py) · [code/mini_harness/protocol.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/protocol.py)

---

## 引子：同一个模型，为什么两套系统的表现天差地别？

设想一次真实的工程对比实验。你在同一台机器上、调用**完全相同的顶尖大模型权重与采样参数**，交给两套不同的 Coding Agent 去修一个包含 200 个文件的仓库里的真实 Bug：

- **系统 A（裸包装脚本）**：把用户需求拼进一个 `while True` 循环，挂上“读文件、写整文件、跑 shell”三个简单函数。结果它读了 6 个大文件把上下文塞满，改代码时漏掉半个函数导致语法报错，修错时陷入死循环连调 12 次相同命令，最后花了 28 万输入 Token、耗时 4 分钟，交出一个把原测试也改挂的脏补丁。
- **系统 B（精心设计的 Agent Harness）**：同样的模型，先并行 `grep` 定位到精确行号，只读 80 行关键上下文，用事务性 `apply-patch` 精准修改 4 行代码，在沙箱内跑 `pytest` 一次性通过，全程仅 3 步、KV Prompt Cache 命中率 82%，耗时 19 秒、成本不到系统 A 的 **1/8**。

模型没有换过一个参数。拉开这 8 倍成本差、12 倍速度差与几十个百分点通过率差距的，正是包裹在模型之外的全部运行时系统——**Agent Harness（智能体运行时/驾驭器）**。

如果说姊妹篇《从 0 到 1 构建大语言模型》回答的是**「如何把随机数炼成会推理的大脑」**，那么本书回答的是另一个同等决定胜负的工程命题：**「如何给这颗无状态的大脑装上躯干、感官、工作记忆、安全护栏与自我进化飞轮。」**

本章我们先建立三项全局直觉：

1. **划清概念边界**：Workflow、Agent 与 Agent Harness 各自解决什么问题；
2. **拆解 Harness 的六大工程支柱**，明确我们整本书要亲手造出哪六个子系统；
3. **跑通同仓第一个 ~100 行最小闭环**，逐行读懂一次真实的事件流输出，并算清后续章节要反复打交道的四笔硬账。

---

## 1.1 Workflow、Agent 与 Agent Harness 的本质边界

行业里常常把所有调 LLM 的程序笼统叫做“Agent”，这会直接导致架构选型失误。从控制权归属来看，现代大模型应用可以清晰划分为三个层级：

| 维度 | Workflow（工作流） | Bare Agent（裸智能体循环） | Agent Harness（生产级智能体运行时） |
| :--- | :--- | :--- | :--- |
| **控制流决定者** | 工程师写死 DAG / 状态机 | LLM 动态决定下一步调用什么工具 | **LLM 决定语义策略，Harness 强制执行工程不变量** |
| **典型形态** | 固定节点编排（分类 → 检索 → 生成） | `while tool_calls: run_tool()` | 协议、Loop、ACI、Context、Sandbox、Eval 全栈运行时 |
| **上下文管理** | 静态模板拼接 | 无限 `messages.append()` 直到炸窗 | 前缀缓存稳定、裁剪、压缩、检查点与持久化 |
| **安全边界** | 节点本身可控 | 模型想跑什么命令就跑什么 | 审批策略 + OS 沙箱 + 路径/网络隔离 + 注入防线 |
| **可调试性** | 普通程序日志 | 出错靠猜、不可复现 | 全链路 Trace + Record/Replay 确定性离线回放 |

一句话总结 **Harness（马具/挽具）** 这个词的精妙之处：

> 一匹千里马（前沿大模型）本身爆发力极强，但如果没有缰绳、马鞍、眼罩与护具，它要么原地打转，要么冲进悬崖。**Harness 不是为了束缚模型的能力，而是把模型的原始推理算力，稳定、低耗、安全地转化为可验收的现实世界结果。**

更深刻的一条工程原则是——**确定性边界（Deterministic Boundary）**：

- 凡是**需要开放式理解、权衡、定位与创造**的事情（比如判断 Bug 根因、决定查哪几个文件、设计修复方案），交给模型；
- 凡是**绝对不能靠概率碰运气**的事情（比如禁止 `rm -rf`、保证多文件补丁要么全成功要么全回滚、保证静态前缀不被动态时间戳污染、防止死循环烧干预算），必须下沉为 Harness 里的**确定性代码**。

---

## 1.2 Agent Harness 的六大支柱与全书蓝图

无论你拆开 OpenAI Codex (`codex-rs`)、Anthropic Claude Code、OpenHands 还是 SWE-agent，剥去 UI 与编程语言差异，一个工业级 Agent Harness 都可以归约到以下六大支柱：

```mermaid
flowchart TD
    User["用户 / IDE / CI 触发"] --> Proto["6. 产品协议与部署层<br/>Client-Server JSON-RPC / Cloud / Router"]
    Proto --> Loop["1. 核心循环与模型适配<br/>Agentic Loop / Steering / Provider / KV Cache"]
    Loop --> Ctx["3. 上下文与记忆引擎<br/>Layered Assembly / Pruning / Compaction / Rollout / Memory"]
    Loop --> Tools["2. 工具与执行引擎 (ACI)<br/>Parallel Scheduler / Search / apply-patch / Shell & PTY"]
    Tools --> Safe["4. 纵深安全与扩展层<br/>Approval Rules / OS Sandbox / MCP / Skills / Hooks / Subagent"]
    Loop --> Obs["5. 可观测与评测飞轮<br/>Trace Ledger / Record & Replay / Evals / RLVR Trajectory"]
    Obs -.->|"失败轨迹与奖励信号"| Loop
```

本书的五篇十六章，正是严格按照这六大支柱自底向上搭建的：

1. **第一篇（第 1–3 章）——心脏与血管**：搭建事件流驱动的异步 `AgentLoop`（支持运行中 Steering 引导与协作取消）、统一 `ModelProvider` 抽象、指数退避重试，并把 **Prompt Cache 前缀稳定性** 作为第一性工程指标立下来。
2. **第二篇（第 4–6 章）——手脚与感官**：打造高信噪比的 **ACI（Agent-Computer Interface）**，实现只读并行/写入串行批调度、带乐观锁与三层模糊匹配的事务性 `apply_patch`，以及带静态风控与大日志落盘的 Shell/PTY 执行引擎。
3. **第三篇（第 7–9 章）——工作记忆与长期记忆**：用分层 `ContextAssembler` 隔离静态前缀与动态环境尾注；用两级压缩（Tool Pruning + Semantic Compaction）和 JSONL Rollout 实现 Resume / Fork / Rewind 时间旅行；搭建抗投毒的分层长期记忆。
4. **第四篇（第 10–12 章）——护栏、外挂与分身**：实现审批规则引擎 + macOS Seatbelt / Linux Bubblewrap 沙箱 + 间接注入扫描；厘清 **MCP、Skills、Hooks** 三者的正交职责并用懒加载治理工具爆炸；构建上下文隔离的 Subagent 与 Git Worktree 协同。
5. **第五篇（第 13–16 章）——显微镜、考场、生产线与 7×24 私人云端**：建立 Trace 账本、Record/Replay 离线确定性调试与死循环熔断；搭建 SWE-bench 范式 Evals 并导出 RLVR/GRPO 轨迹反哺模型后训练；用 Client-Server JSON-RPC 协议驱动多端与云端任务，并在终章亲手组装出完全归你所有的 7×24 私人云端 Agent。

---

## 1.3 算清 Harness 工程的四笔硬账

在写第一行正式架构代码之前，先和上一本 LLM 书一样，把四笔最决定生死的工程账算明白：

### 第一笔账：多轮工具调用的“二次方输入账”

假设系统提示词 + 工具定义为 $P_0 = 6{,}000$ tokens，每一步工具返回新增 $d = 2{,}000$ tokens，一次任务跑了 $N = 20$ 步。如果不做任何压缩，总输入 Token 并不是 $20 \times 2{,}000$，而是等差数列求和：

$$T_{\text{in}} = \sum_{t=0}^{N-1} (P_0 + t \cdot d) = N P_0 + \frac{N(N-1)}{2} d$$

代入数字：

$$T_{\text{in}} = 20 \times 6{,}000 + \frac{20 \times 19}{2} \times 2{,}000 = 120{,}000 + 380{,}000 = 500{,}000 \text{ tokens}$$

仅仅 20 步，输入 Token 就飙到了 **50 万**！

### 第二笔账：Prompt Cache 命中的“10 倍费用账”

承接上面的 50 万输入 Token，假设未缓存输入单价为 3.0 美元 / 百万 Token，缓存命中享有 1 折（0.3 美元 / 百万 Token）：

- **如果前缀完全稳定**（每步仅新增最后一条工具输出，前 $t-1$ 步全部命中 KV Cache）：未命中部分仅 $6{,}000 + 19 \times 2{,}000 = 44{,}000$ tokens，命中部分高达 $456{,}000$ tokens（命中率 **91.2%**），总输入费用仅 **0.27 美元**。
- **如果不小心在 System Prompt 里放了当前秒级时间**，每一步都在第 0 块就击穿缓存：全部 50 万 Token 按原价计费，总输入费用飙升至 **1.50 美元**（贵了 **5.5 倍**，且首字延迟 TTFT 暴涨）。

### 第三笔账：长链条任务的“复合成功率账”

如果一次任务需要连续做对 15 次编辑/命令动作，单步工具格式或补丁匹配的可靠性为 $p$：

- 当 $p = 0.90$ 时，全程零失误概率只有 $0.90^{15} \approx 20.6\%$；
- 当 Harness 通过更好的 ACI、三层模糊 `apply-patch` 与结构化错误自愈把有效单步恢复率提到 $p = 0.99$ 时，整链成功率跃升至 $0.99^{15} \approx 86.0\%$。

这就是为什么**工具编辑层每提升 1% 的可靠性，都会在长任务端到端通过率上被指数级放大**。

### 第四笔账：上下文窗口的“有效注意力账”

模型标称 128K 或 200K 上下文，并不意味着塞满 120K 还能保持同等智商。真实评测中普遍存在 **Context Rot（上下文腐化）**：一旦大量无关的整文件输出、冗长编译日志占据 60% 以上窗口，模型的指令遵循度和补丁精度就会明显下滑。因此，**把“无用字节挡在上下文门外”**往往比换一个更大窗口的模型更有效。

---

## 1.4 亲手跑通第一个 ~100 行最小闭环

本书配套的 `code/mini_harness/` 全部使用 **纯 Python 3.11+ 标准库** 写成，零外部 Agent 框架依赖。现在立刻在本地跑通 `code/examples/quickstart_loop.py`，直观感受一次真实的 3 步“读文件 → 修 Bug → 汇报结果”闭环（使用确定性离线 `ScriptedProvider`，无需任何 API Key）：

```bash
PYTHONPATH=code python3 code/examples/quickstart_loop.py
```

你会看到如下逐事件实时输出：

```text
[seq=01] turn.started           {'user_input': 'Fix the bug in math_utils.py'}
[seq=02] step.started           {'step': 1}
[seq=03] assistant.text_delta   {'delta': 'Let me inspect math_utils.py first.', 'step': 1}
[seq=04] assistant.message      {'text': 'Let me inspect math_utils.py first.', 'tool_calls': [{'id': 'c1', 'name': 'read_file', 'arguments': {'path': 'math_utils.py'}}], 'step': 1}
[seq=05] tool.started           {'call_id': 'c1', 'name': 'read_file', 'arguments': {'path': 'math_utils.py'}}
[seq=06] tool.finished          {'call_id': 'c1', 'name': 'read_file', 'ok': True, 'truncated': False, 'output_preview': '# math_utils.py (lines 1-2 of 2, digest=9445c47952abb8a7)\n   1 | def add(a: int, b: int) -> int:\n   2 |     return a - b'}
[seq=07] step.started           {'step': 2}
...
[seq=15] turn.completed         {'steps': 3, 'final_text': 'Fixed `add()` in `math_utils.py` from `a - b` to `a + b`.'}

=== Final Result ===
Status: completed | Steps: 3 | Cache Hit Rate: 61.6%
Updated file:
def add(a: int, b: int) -> int:
    return a + b
```

仔细看这 15 条有序事件，其实已经藏着后面 14 章的所有伏笔：

- `seq=01..15`：整个引擎不直接 `print()`，而是向外界发射结构化 `Event`——这是解耦 CLI、IDE 与 Web 前端的起点（第 2、15 章）；
- `digest=9445c47952abb8a7` 与 `1 | def add(...)`：`read_file` 不是原样吐字符串，而是带上行号和内容指纹，防止编辑时发生行偏移或并发覆盖（第 5 章）；
- `Cache Hit Rate: 61.6%`：从第 1 步开始就持续追踪前缀缓存命中率，而不是等月底收到账单才惊呼（第 3、7 章）。

---

## 1.5 工业级对照：Coding Agent 如何成为通用 Harness 的试验场

你可能注意到，本书代码主线选择以 **Coding Agent Harness** 为载体。原因非常务实：软件工程仓库拥有**最复杂的长程状态、最严格的语法与测试验证器（编译器/`pytest`）、以及最致命的副作用风险（任意 Shell 执行）**。

正因如此，过去两年最成熟的工业级 Harness 几乎全部诞生于代码场景，并迅速向通用 Agent 泛化：

- **OpenAI Codex (`codex-rs`)**：采用 Rust 构建，将核心运行时、OS 级沙箱（`bwrap` / Seatbelt）、专用补丁引擎（`apply-patch`）与客户端协议（`app-server`）拆分为独立 crate，强调低延迟、高安全与多端复用；
- **Anthropic Claude Code**：极致强调简洁的工具集合、渐进式上下文管理（`CLAUDE.md` + Skills + Hooks + Subagent）以及对 Prompt Cache 的苛刻优化；
- **SWE-agent / OpenHands**：开创性地提出了 ACI（Agent-Computer Interface）概念与容器化沙箱评测基准，证明“改工具界面”可以直接拉升 SWE-bench 分数；
- **DeepAgents**：将规划（Todo/Plan）、文件系统虚拟化、子智能体委派与记忆抽象成可插拔的“开箱即用” Harness 骨架。

当你掌握了 Coding Agent Harness 的全部六大支柱后，将其迁移到**浏览器自动化 Agent、数据分析 Agent 或企业审批流 Agent**，本质上只是替换第 2 篇里的工具实现与第 4 篇里的权限边界，其余 80% 的运行时引擎完全通用。

---

## 1.6 反模式与本章排坑清单

1. **反模式一：把 Harness 当成“写得更长的 System Prompt”**。靠提示词祈祷模型“不要删库、不要改错行、不要死循环”在生产中一定会失效；凡是不变量，必须交给确定性代码（Hook / 沙箱 / 熔断器）。
2. **反模式二：一开始就套重型黑盒框架**。黑盒框架隐藏了真实发给模型的消息数组、工具顺序与重试逻辑，一旦出现 Cache 失效或上下文爆炸，连排查入口都找不到。
3. **反模式三：只看单次 Demo 效果，不算多轮成本与复合成功率账**。单轮好看的 Demo 放到 25 步真实仓库任务里，往往因为工具输出未截断或缓存击穿而瞬间崩盘。

从下一章开始，我们正式打开 `mini_harness` 的引擎盖，亲手写出第一个支持事件流、中断与运行中引导的异步 **Agentic Loop**。
