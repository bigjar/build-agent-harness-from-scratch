# 第 1 章：什么是 Agent Harness——为什么「模型之外的一切」决定成败

> **本章配套源码**：[code/examples/quickstart_loop.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/examples/quickstart_loop.py) · [code/mini_harness/cli.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/cli.py) · [code/mini_harness/protocol.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/protocol.py)

---

## 引子：周五晚上 11 点的两份账单

周五晚上 11 点，你对着一个 200 个文件的后端仓库叹了口气——线上报了一个诡异的权限校验 Bug，你决定让 AI 帮你修完跑通测试再睡觉。

你手上调用的是**完全同一款顶尖前沿大模型**（一模一样的权重、温度和系统硬件），但你把同一个任务分别丢给了两套不同的程序：

### 案发现场 A：某教程抄来的 40 行“裸 Agent”

它就是一个 `while True`，挂着“读整文件、写整文件、跑 shell”三个朴素函数。接下来 4 分钟里，你眼睁睁看着它表演了一场教科书级的**多米诺骨牌式翻车**：

```text
[Step 01] list_files(".") -> 返回了 1,840 个文件（含 node_modules 与 .venv），瞬间吃掉 14,000 tokens
[Step 02] read_file("package-lock.json") -> 误读锁文件，62,000 字符原样塞进历史，上下文直接红灯
[Step 05] write_file("auth.py", full_text) -> 写到第 180 行模型偷懒输出 "# ... rest of file unchanged ..."
                                              结果你后端最重要的 240 行鉴权逻辑被物理清空！
[Step 06] run_shell("pytest") -> 语法错误 + 42 个用例全红，输出 38,000 字符堆栈
[Step 07..18] 死循环：连改 12 次同一个报错，每次都把 120K 脏上下文全量重算一遍（Prompt Cache 命中 0%）
-------------------------------------------------------------------------------------------------
最终战果：耗时 4 分 18 秒 | 消耗 310,000 输入 Token | 账单 0.96 美元 | 仓库被改得面目全非
```

### 案发现场 B：套上专业 Agent Harness 的同一个模型

模型一个参数都没换，只是换了一层外壳：

```text
[Step 01] 并行只读 batch：grep("verify_token") + read_file("auth.py", start_line=110, end_line=165)
          -> 仅返回 55 行带行号与内容指纹的精准代码（~600 tokens），耗时 120ms
[Step 02] apply_patch（事务性无行号上下文补丁）-> 精准修改 4 行代码，零误伤其余 400 行
[Step 03] run_shell("pytest tests/test_auth.py -q")（在默认断网的 OS 沙箱内执行）-> 14 passed in 0.41s
-------------------------------------------------------------------------------------------------
最终战果：耗时 19 秒 | 消耗 14,200 输入 Token（KV Cache 命中率 82.4%）| 账单 0.03 美元 | 一次通过
```

把这两份成绩单并排放在一起：

| 指标 | 裸 Agent（A） | 专业 Agent Harness（B） | 差距 |
| :--- | :--- | :--- | :--- |
| 端到端耗时 | 258 秒 | **19 秒** | **快 13.6 倍** |
| 单次任务费用 | 0.96 美元 | **0.03 美元** | **省 32 倍** |
| 仓库破坏风险 | 清空了 240 行生产代码 | 事务级 4 行精准 Diff | **本质代差** |

这就是过去两年 AI 工程界最深刻的一次认知翻转：**当你已经买到了一台 1,000 马力的 F1 发动机（顶尖大模型），决定你能夺冠还是直接冲出护栏起火的，不再是发动机本身，而是底盘、变速箱、刹车片、防滚架和遥测系统。**

这套包裹在无状态大模型之外、把“概率性的 Token 预测”锻造成“可靠、安全、低耗、可验收的长程工程行动”的完整运行时系统，就叫做 **Agent Harness（智能体驾驭器 / 运行时框架）**。

如果说姊妹篇 [《从 0 到 1 构建大语言模型》](https://bigjar.github.io/build-llm-from-scratch/) 讲的是**如何从随机数炼出那台 F1 发动机（造大脑）**，那么本书要干的事，就是用**零黑盒依赖的纯 Python**，把整台 F1 赛车的底盘、神经系统、记忆宫殿、安全防滚架和赛道遥测，一颗螺丝一颗螺丝地亲手造出来。

---

## 1.1 先划清界线：Workflow、Bare Agent 与 Agent Harness

行业里最容易让人犯迷糊的一件事，是把所有“调了大模型 API 的程序”统统叫成 Agent。这就像把自行车、摩托车和装甲车都叫成“带轮子的东西”一样，会直接导致架构选型跑偏。

从**控制权（Control Flow）归属**来看，现代大模型系统有三条极其清晰的分界线：

| 维度 | Workflow（确定性工作流） | Bare Agent（裸循环智能体） | Agent Harness（生产级运行时） |
| :--- | :--- | :--- | :--- |
| **谁决定下一步做什么？** | 工程师用代码写死 DAG 节点 | 模型在 `while True` 里裸奔决定 | **模型决定语义策略，Harness 强制守住工程不变量** |
| **典型形态** | 分类 → 检索 → 摘要 → 入库 | 40 行循环 + 3 个工具函数 | 协议、事件循环、ACI、压缩、沙箱、评测全栈内核 |
| **出了错怎么收场？** | 走固定的 `except` 重试分支 | 进程崩溃，或陷入死循环烧钱 | 结构化报错自愈 + 熔断器 + 事务回滚 + 时间倒流 |
| **安全靠什么保证？** | 节点本身能力受限 | 靠 System Prompt 祈祷“请别删库” | 规则引擎 + 复合符拦截 + OS 内核沙箱 + 默认断网 |
| **适合什么场景？** | 流程完全固定的表单/ETL 管线 | 演示 Demo、一次性玩具脚本 | 开放式复杂任务（Coding、排障、多端助手、7×24 云端） |

这背后的核心哲学，我把它称为 **「确定性边界原则（The Deterministic Boundary）」**——它是贯穿全书 16 章的第一设计铁律：

- **凡是需要开放式理解、推理、权衡与创造的事，大胆交给模型**：比如判断线上报错根因、决定该搜哪几个关键词、权衡两种重构设计方案；
- **凡是绝对不能靠概率碰运气的事，必须写成 Harness 里的确定性代码**：比如禁止 `rm -rf`、保证多文件补丁要么全成功要么 0 字节落盘、保证工具列表排序不破坏 Prompt Cache、防止凌晨 3 点的定时任务刷爆你的信用卡。

记住一句大白话：**不要用祈祷（Prompt）去替代锁（Code）。** 哪怕最聪明的模型在 99.9% 的时候都很听话，只要跑够 1,000 次，那 0.1% 的走神就足以删掉你的数据库。

---

## 1.2 解剖一台生产级 Harness：六大支柱与真实工业解剖

如果我们拿手术刀剖开一台真正的工业级 Coding Agent Harness——比如当前工作区里 OpenAI 开源的 Rust 版 **Codex (`codex-rs`)**，你会发现它的 `core/src/` 目录里躺着一堆极其诚实的模块名：

- `codex_thread.rs` & `event_mapping.rs` → **异步事件流与状态机**（不是 `print()`！）
- `apply_patch.rs` → **专用代码补丁引擎**（不是整文件覆盖！）
- `agents_md.rs` & `context_manager/` → **分层上下文装配**
- `compact.rs`、`compact_retained_tool_outputs.rs`、`compact_token_budget.rs` → **精细到字节的两级上下文压缩**
- `exec.rs`、`exec_env.rs`、`exec_policy.rs`、`command_canonicalization.rs` → **命令规范化、环境变量隔离与执行策略**
- 独立的 `bwrap/`、`app-server/`、`codex-mcp/`、`ansi-escape/`、`agent-roles/` crates → **OS 沙箱、多端 JSON-RPC 服务端、MCP 桥接、ANSI 清洗与多智能体角色**

没有哪一个模块是多余的装饰——**每一个模块，都是工程团队在真实生产环境里被坑哭之后长出来的铠甲。**

把这些工业级模块抽象收敛，任何生产级 Agent Harness（无论 Codex、Claude Code、OpenHands 还是 SWE-agent）都立在完全相同的**六大工程支柱**之上：

```mermaid
flowchart TD
    User["人类 / IDE / Webhook / Cron 触发"] --> P6["支柱 6：协议、多端与 7×24 常驻部署<br/>JSON-RPC Server / ModelRouter / 私人云端挂起恢复"]
    P6 --> P1["支柱 1：核心循环与模型适配<br/>异步事件流 Loop / SSE 拼装 / 重试 / KV Cache 经济学"]
    P1 --> P2["支柱 2：工具与执行引擎 (ACI)<br/>只读并行调度 / 事务 apply-patch / Shell & PTY"]
    P1 --> P3["支柱 3：上下文工程与长程记忆<br/>静态前缀隔离 / Pruning & Compaction / JSONL 回溯 / 抗投毒记忆"]
    P2 --> P4["支柱 4：纵深安全、扩展与协同<br/>Prefix 规则 / Seatbelt & bwrap / MCP-Skills-Hooks / 任务图与 Worktree"]
    P1 --> P5["支柱 5：可观测、评测与数据飞轮<br/>Trace 账本 / Record & Replay / Evals / RLVR 反哺模型"]
    P5 -.->|"失败轨迹归因 & 可验证奖励信号"| P1
```

本书的五篇十六章，正是严格按照这六大支柱自底向上建造的：

1. **第一篇（第 1–3 章）——造心脏与血管**：手写事件流异步 `AgentLoop`、真实 **SSE 碎片化 Tool Call 拼装器**与可连真模型的交互式 CLI，算透能省 80% 费用的 Prompt Cache 经济学；
2. **第二篇（第 4–6 章）——装灵巧的手脚**：打造高信噪比 **ACI**、只读并行/写入屏障批调度器、带乐观锁与三层模糊匹配的事务性 `apply_patch`，以及带进程组清理与大日志落盘的 Shell/PTY 引擎；
3. **第三篇（第 7–9 章）——建工作记忆与长期记忆**：用静态前缀/动态尾注隔离保住缓存；用两级压缩（Pruning → Compaction）和不可变 JSONL Rollout 实现 Resume / Fork / Rewind 时间旅行；搭建防投毒的三层长期记忆；
4. **第四篇（第 10–12 章）——加防滚架、外挂与分身**：筑起审批规则 + 复合符拦截 + OS 沙箱 + 默认断网四层防线；厘清 **MCP / Skills / Hooks** 正交分工并治理工具爆炸；用 **SharedTaskBoard DAG、路径租约、StallMonitor 与 Worktree** 驯服多智能体协同；
5. **第五篇（第 13–16 章）——装遥测、建考场、上云常驻**：用 Trace 账本 + Record/Replay 把玄学调 Agent 变成确定性调试；用 SWE-bench 范式 Evals 导出 RLVR/GRPO 轨迹（**与姊妹篇 LLM 书首尾合龙**）；用 JSON-RPC 服务端一核多端，并在终章亲手组装出一台 **7×24 在线、支持跨小时手机审批的私人云端 Agent**。

---

## 1.3 上手前先算清四笔“硬账”：老司机如何一眼看穿玩具设计？

就像《从 0 到 1 构建大语言模型》第 1 章先带大家用小学四则运算算清参数账与显存账一样，搞 Agent Harness 之前，也必须把四笔最容易让人破产或翻车的工程账刻在脑子里。

### 第一笔账：多轮对话的“二次方输入雪球账”

很多新手误以为：“每一步工具返回 2,000 Token，跑 20 步总共也就 $20 \times 2{,}000 = 40{,}000$ Token 吧？”

错得离谱！因为大模型 API 是**无状态**的——第 1 步要传历史，第 2 步要传第 1 步 + 第 2 步，第 20 步要把前 19 步全量重传一遍！设初始系统提示词 + 工具定义为 $P_0 = 6{,}000$ tokens，每步新增 $d = 2{,}000$ tokens，跑 $N = 20$ 步的真实累计输入 Token 是等差数列求和：

$$T_{\text{in}} = \sum_{t=0}^{N-1} (P_0 + t \cdot d) = N P_0 + \frac{N(N-1)}{2} d$$

代入数字算一笔账：

$$T_{\text{in}} = 20 \times 6{,}000 + \frac{20 \times 19}{2} \times 2{,}000 = 120{,}000 + 380{,}000 = 500{,}000 \text{ tokens}$$

**不是 4 万，是整整 50 万！** 如果某一步不小心读了一个 20,000 Token 的 `package-lock.json` 还没截断，后面每跑一步都要为这坨垃圾再付一次 20,000 Token 的过路费——15 步下来单单一个误读文件就多烧掉 **30 万 Token**！

### 第二笔账：Prompt Cache 的“一行代码 5.5 倍价差账”

承接上面那 50 万输入 Token，假设输入原价为 3.0 美元 / 百万 Token，命中 KV Prefix Cache 享 1 折优惠（0.3 美元 / 百万 Token）：

- **前缀纹丝不动（优秀 Harness）**：每步仅最后一个新增块未命中，总未命中仅 $6{,}000 + 19 \times 2{,}000 = 44{,}000$ tokens，其余 $456{,}000$ tokens 全部命中缓存（命中率 **91.2%**），总输入账单仅 **0.27 美元**；
- **System Prompt 里塞了一行 `当前时间: 23:01:42`（缓存杀手）**：因为第 0 块每秒都在变，50 万 Token 全部原价重算，账单瞬间飙至 **1.50 美元**（贵 **5.5 倍**），而且每次首字延迟（TTFT）从 0.5 秒恶化到 6 秒！

### 第三笔账：长链条任务的“指数放大成功率账”

设一次真实修 Bug 任务需要连续做对 15 次文件读取、补丁编辑和命令动作，单步有效可靠性为 $p$：

- 如果编辑工具粗糙、报错含糊，单步成功率 $p = 0.90$：整链零失误概率只有 $0.90^{15} \approx 20.6\%$——**5 次里翻车 4 次**；
- 如果通过行号锚定、三层模糊 `apply-patch` 与结构化自愈把单步有效可靠性提到 $p = 0.99$：整链成功率跃升至 $0.99^{15} \approx 86.0\%$——**产品体验直接从“人工智障”跨入“真能干活”**！

这就是为什么在 Harness 里，**哪怕只把补丁匹配成功率提升 2%，在端到端 SWE-bench 榜单上都可能拉开 15 个百分点的代差。**

### 第四笔账：上下文窗口的“有效注意力稀释账”

厂商宣传的 200K 上下文窗口是**硬件容量上限**，绝不等于**满载智商上限**。SoftMax 注意力总权重永远恒等于 $1$——当你把 100K 的历史冗余日志、过时文件内容塞进窗口后，真正决定成败的那 5 行需求约束分摊到的注意力被稀释到尘埃里，模型在第 25 步就会出现明显的 **Context Rot（上下文腐化）**。因此，**一流 Harness 从不比谁往窗口里塞得多，而是比谁把噪音挡在门外最狠。**

---

## 1.4 立刻动手：把本书配套的 `mini_harness` 跑起来！

光说不练假把式。本书同仓的 [`code/mini_harness/`](https://github.com/bigjar/build-agent-harness-from-scratch/tree/main/code/mini_harness) 全部使用 **Python 3.11+ 标准库** 写成——**0 行 LangChain、0 行黑盒框架、0 外部运行时依赖**。

你现在就可以用两条命令，亲自体验本书亲手打造的真实运行时：

### 体验 1：离线零成本跑通交互式 CLI（自带四件套真实工具）

```bash
PYTHONPATH=code python3 -m mini_harness.cli --demo
```

你会看到它在一个临时工作区里自动完成「读取有 Bug 的 `calc.py` → 原子打入 Codex 风格补丁 → 汇报结果与缓存命中率」的完整流式终端输出：

```text
Checking calc.py first...
  -> [tool] read_file({'path': 'calc.py'})
  <- [ok] read_file: '# calc.py (lines 1-2 of 2, digest=a1771acdc3bf93cc)\n   1 | def divide(a, b):\n   2 |     return a * b'
Found `*` instead of `/`; patching atomically...
  -> [tool] apply_patch({'patch': '*** Begin Patch\n*** Update File: calc.py\n@@\n def divide(a, b):\n-    return a * b\n+    return a / b\n*** End Patch\n'})
  <- [ok] apply_patch: 'Applied patch:\nM calc.py'
Patched `divide()` in `calc.py` to use `/`.

[done in 3 step(s)]
[summary] status=completed cache_hit=61.8% tokens=1438
```

### 体验 2：直接接上你自己的真实大模型 API Key，让它现场干活！

只要配置任意 OpenAI 兼容接口（OpenAI / DeepSeek / 本地 vLLM / Ollama），同一套 `mini_harness` 立刻变身真正能读、能搜、能打补丁、能跑命令的实战 Coding Agent：

```bash
# 例：接入 DeepSeek 或 OpenAI，在任意本地项目目录启动交互式对话
export OPENAI_API_KEY="sk-你的密钥"
export OPENAI_BASE_URL="https://api.openai.com/v1"   # 或 https://api.deepseek.com/v1
export OPENAI_MODEL="gpt-4.1-mini"                   # 或 deepseek-chat

PYTHONPATH=code python3 -m mini_harness.cli --workspace /path/to/your/repo
```

### 体验 3：用“显微镜”查看底层原始事件流

再跑一遍 `quickstart_loop.py`，把引擎内部发射的每一条结构化 `Event` 裸露在终端上：

```bash
PYTHONPATH=code python3 code/examples/quickstart_loop.py
```

```text
[seq=01] turn.started           {'user_input': 'Fix the bug in math_utils.py'}
[seq=02] step.started           {'step': 1}
[seq=03] assistant.text_delta   {'delta': 'Let me inspect math_utils.py first.', 'step': 1}
[seq=04] assistant.message      {'text': '...', 'tool_calls': [{'id': 'c1', 'name': 'read_file', ...}]}
[seq=05] tool.started           {'call_id': 'c1', 'name': 'read_file', 'arguments': {'path': 'math_utils.py'}}
[seq=06] tool.finished          {'call_id': 'c1', 'name': 'read_file', 'ok': True, 'truncated': False, ...}
...
[seq=15] turn.completed         {'steps': 3, 'final_text': 'Fixed `add()` in `math_utils.py`...'}
```

像侦探一样盯住这 15 条输出里的三个微小细节，它们全是后面 15 章的伏笔：
1. **`seq=01..15`**：引擎核心从不调用 `print()`，而是只吐出带单调序号的不可变事件——这就是第 2 章与第 15 章“一套内核同时驱动 TUI、IDE、Web 与 CI”的秘密；
2. **`digest=a1771acdc3bf93cc` 与 `1 | def divide(a, b):`**：文件读取自带行号和 SHA-256 乐观锁指纹——这就是第 5 章消灭“盲改覆盖”的武器；
3. **`cache_hit=61.8%`**：从第 1 步起就把缓存命中率写进一等公民指标——这就是第 3 章和第 7 章省下 80% 账单的罗盘。

---

## 1.5 为什么选 Coding Agent 作为全书主线？它能泛化到其他 Agent 吗？

读者常问：“我做的是数据分析 Agent / 客服审批 Agent / 浏览器 Agent，学 Coding Agent Harness 有用吗？”

**不仅有用，而且 Coding Agent 是整个 Agent 领域最硬核的“珠峰试验场”**：
- 它的状态空间最复杂（数百个相互引用的文件 + Git 历史 + 依赖树）；
- 它的容错率最低（少写一个冒号或缩进错两格就立刻报错）；
- 它的破坏半径最大（手握任意 Shell 执行权，随时可能删文件或泄密）；
- 它的验收标准最客观（编译器和单元测试绝不跟你讲人情）。

当你亲手造出一套能稳稳驾驭代码仓库的 Harness 后，迁移到其他任何领域，**80% 的核心底座（事件循环、SSE 拼装、Prompt Cache、上下文压缩、Rollout 回溯、沙箱审批、Hooks/Skills、Record/Replay、Evals、私人云端挂起恢复）完全通用**——你只需要把第 2 篇里的代码编辑/Shell 工具，换成对应的 SQL 查询工具、浏览器 DOM 工具或企业 CRM MCP 接口即可。

---

## 1.6 反模式与本章动手实验

### 三大入门反模式
1. **反模式一：把 Harness 当成“越写越长的 System Prompt”**。写 3,000 字“请一定遵守、千万不要……”无法消除小概率违背；把硬规则下沉为确定性代码（Hook / 沙箱 / 熔断器），把宝贵的 Prompt 留给真正需要语义判断的引导。
2. **反模式二：Day 1 就套重型黑盒 Agent 框架**。黑盒框架把发给模型的真实 `messages`、工具顺序、重试逻辑和截断策略藏得严严实实——等线上出现 Cache 命中 5% 或莫名 HTTP 400 时，你连抓包对比的入口都没有。
3. **反模式三：只测 1 轮“Hello World”就宣布成功**。单轮好看的 Demo 放进 25 步真实长任务里，往往在二次方 Token 雪球、上下文腐化和死循环的三重夹击下瞬间解体。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests -v`，确认全书 18 项离线单元测试在 0.3 秒内全部跑绿；
2. 打开 [`code/mini_harness/cli.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/cli.py)，尝试给 `--demo` 里的 `calc.py` 故意制造一个多行 Bug，或配置你自己的 `OPENAI_API_KEY` 在一个测试仓库里让它真实执行一次修复，观察终端里每一轮的 `cache_hit` 变化曲线。

热身结束。下一章，我们直接掀开引擎盖，直面一个“10 行 `while True` 上线第一天就收到的 5 张病危通知单”——亲手打造生产级异步事件流 **Agentic Loop** 与 **SSE 碎片化流式拼装器**。
