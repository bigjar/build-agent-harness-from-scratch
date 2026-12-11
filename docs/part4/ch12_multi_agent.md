# 第 12 章：多智能体编排——Subagent、Worktree 隔离与协同边界

> **本章配套源码**：[code/mini_harness/multi_agent.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/multi_agent.py) · [code/tests/test_part4_safety.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part4_safety.py)

---

## 引子：为什么“拉一个 6 人 Agent 群聊”往往比单个 Agent 更慢、更贵、还更差？

多智能体（Multi-Agent）是 AI 领域最容易让人产生架构错觉的方向之一。很多团队刚做出单 Agent，就迫不及待地按人类公司组织架构设计了一套“产品经理 Agent + 架构师 Agent + 后端 Agent + 前端 Agent + 测试 Agent + 评审 Agent”六角色流水线。

上线跑了一周，复盘数据惨不忍睹：

1. **Token 账单暴涨 5 倍**：每个子 Agent 都要重新读一遍代码库、各自冷启动一套系统提示词，还互相传了一大堆冗长客套话；
2. **传话筒信息失真（Telephone Game）**：架构师 Agent 漏说了一个边界条件，后端 Agent 按脑补写了实现，测试 Agent 按另一个脑补写了单测，结果两个互相吹捧“通过”的代码合在一起根本跑不起来；
3. **并行写文件互相覆盖**：两个 Worker Agent 在同一个工作目录同时编辑 `routes.py` 和 `package.json`，后写完的把先写完的改动覆盖得无影无踪！

多智能体的黄金法则其实无比克制：**能用一个干净的单 Agent 做好的事，绝不要拆多 Agent；只有当你真正需要“上下文隔离、权限隔离、并行吞吐或独立工作区”这四个刚需之一时，才引入 Subagent。**

---

## 12.1 什么时候该拆 Subagent？一张清晰的决策卡

| 场景 | 推荐方案 | 核心原因 |
| :--- | :--- | :--- |
| 定位并修复单个明确模块里的 Bug | **单 Agent** | 共享完整上下文与 KV Cache，零沟通损耗，最快最省 |
| 需要在大型仓库里翻阅 30 个文件做前期调研 | **只读 Subagent（Researcher）** | **上下文隔离**！30 个文件的翻找噪音留在子 Agent 一次性窗口里，主 Agent 只回收 20 行精炼结论 |
| 对 5 个独立模块并行做安全审计 / 测试覆盖分析 | **Fan-Out 并行 Subagents** | **吞吐加速**！无共享写状态，5 倍墙钟时间提速 |
| 两个独立大特性需要同时改代码并分别跑全量测试 | **Subagent + Git Worktree 隔离** | **文件系统隔离**！每个编辑者拥有独立分支与工作目录，通过正常 Git Merge 解决冲突 |
| 高度不确定、需要频繁互相推翻设计的探索性任务 | **单 Agent（或人工参与）** | 强耦合决策拆成多 Agent 会陷入无限扯皮与传话失真 |

请记住其中最具性价比、日常使用频率最高的模式——**「上下文隔离型只读 Subagent」**：

```mermaid
flowchart LR
    Main["主 Agent (Coordinator)<br/>保持极度干净的决策上下文"] -->|"派发只读调研任务"| Sub1["Subagent A (Researcher)<br/>读 15 个认证相关文件<br/>消费 45K 临时 Token"]
    Main -->|"派发只读调研任务"| Sub2["Subagent B (Researcher)<br/>读 12 个计费相关文件<br/>消费 38K 临时 Token"]
    Sub1 -->|"仅返回 300 Token 结构化结论"| Main
    Sub2 -->|"仅返回 300 Token 结构化结论"| Main
```

子 Agent 哪怕把自己的 60K 窗口填满各种 `grep` 和源码细节，任务结束瞬间连同上下文一起销毁；主 Agent 只收到 300 Token 的高纯度结论，**完美保护了主 Agent 的注意力预算，避免 Context Rot！**

---

## 12.2 从 0 实现：`SubagentOrchestrator`、最小权限裁剪与并行扇出

来看 [`code/mini_harness/multi_agent.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/multi_agent.py) 中极简却精准的多智能体编排器设计，核心包含三个关键约束：

### 1. 最小权限工具裁剪（`_scoped_registry`）

派发一个负责调研的 `Researcher` 子 Agent 时，**绝不能把主 Agent 的 `edit_file`、`apply_patch`、`delete_all` 等写工具透传给它**！`SubagentSpec` 显式声明 `allowed_tools` 白名单，`_scoped_registry` 构造出一个严格裁切后的独立 `ToolRegistry`：

```python
@dataclass(frozen=True)
class SubagentSpec:
    role: str
    system_prompt: str
    allowed_tools: tuple[str, ...]
    max_steps: int = 8
```

即使子 Agent 在调研外部代码时遭遇间接提示词注入，手里也根本没有写盘或删文件的武器！

### 2. 受控并发扇出（Bounded `fan_out`）

```python
async def fan_out(
    self, jobs: list[tuple[SubagentSpec, str]], *, max_concurrency: int = 4
) -> list[SubagentReport]:
    sem = asyncio.Semaphore(max_concurrency)

    async def _run_one(spec: SubagentSpec, task: str) -> SubagentReport:
        async with sem:
            return await self.run_subagent(spec, task)

    return list(await asyncio.gather(*(_run_one(s, t) for s, t in jobs)))
```

一定要用 `asyncio.Semaphore(max_concurrency)` 给并行子 Agent 加上**并发上限**！如果不限并发一次性扇出 30 个子 Agent，瞬间就能把模型 API 的 RPM / TPM 限流打穿，引发全员 429 重试风暴。

### 3. 结构化消息信箱（`AgentMailbox`）

父子 Agent 之间不共享可变的 `history` 列表，而是通过类型化的 `AgentMailbox` 收发摘要报告与指令，彻底避免并发读写同一个消息列表带来的竞态条件。

---

## 12.3 并行写代码的物理隔离：`git worktree`

只读调研可以共享同一个本地目录并行跑，但只要有超过 1 个子 Agent 需要**修改文件或运行会写盘的构建/测试**，共享目录就是灾难的开始。

在现代 Coding Harness 里，最轻巧、最零摩擦的隔离手段不是克隆整套巨大的仓库（太慢且占磁盘），而是 **Git Worktree**——共享同一份 `.git` 对象库，瞬间为每个 Worker 检出独立的分支与工作目录！

[`code/mini_harness/multi_agent.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/multi_agent.py) 中的 `plan_git_worktree` 为每个编辑 Worker 生成标准化的生命周期命令：

```python
# 1. 创建隔离工作区与专属分支
git worktree add -b agent/worker-a ../repo-wt-worker-a HEAD
# 2. Worker 在 ../repo-wt-worker-a 独立改代码、跑 pytest、提交 commit
# 3. Coordinator 审阅 diff 并合入主分支，最后清理临时工作区
git worktree remove --force ../repo-wt-worker-a
```

这一套“**独立 Worktree 修改 → 独立测试通过 → Coordinator 统一合并验收 → 销毁 Worktree**”模式，把多智能体并发冲突问题完全降维成了成熟的 Git 分支协作模型。

---

## 12.4 确定性 Workflow 编排 vs 自主 Swarm 协同的成本边界

在多智能体谱系里，存在两种风格迥异的编排范式：

| 维度 | 确定性代码编排（Workflow / Fan-out Pipeline） | 自主群聊协同（Autonomous Swarm） |
| :--- | :--- | :--- |
| **控制权** | 确定性脚本决定分片、并发度、汇聚与重试 | 多个 Agent 通过共享消息板互相 `@mention` 自主协作 |
| **成本与步数可预测性** | **极高**（每个任务有硬 `max_steps` 与明确预算） | 较低（容易出现互相推诿、反复评审、死循环空转） |
| **适用场景** | 批量文件迁移、多模块并审、分层流水线（90% 工程场景） | 跨领域开放式大项目，需要多角色在动态共享板上持续协商 |
| **必备护栏** | 并发信号量 + 单任务步数预算 + 汇总校验 | 必须配全局预算上限、防空转监控器（Monitor）与人工介入开关 |

> **实战建议**：从 **单 Agent** 起步 → 遇到上下文过载先加 **只读 Subagent** → 需要批量处理再上 **确定性 Fan-out / Pipeline** → 只有极少数超大跨领域项目才启用 **Swarm**，且必须为每个成员绑定严格的全局 Token/步数总闸。

---

## 12.5 工业级对照：Codex 与主流多 Agent Harness

- **OpenAI Codex (`codex-rs/agent-roles`, `agent-graph-store`, `agent-message-board-client`)**：内置了完整的角色模板、智能体图谱状态存储与消息板客户端，支持为子 Agent 分配独立角色与隔离工作区（`inherit` / `share` / `branch`），并将父子通信严格收敛为异步事件消息，父 Agent 无需轮询等待。
- **DeepAgents**：将 Subagent 委派作为一等工具（`task`）内建在核心 Harness 中，把主 Agent 的规划（Planning）与子 Agent 的上下文隔离无缝结合。

---

## 12.6 反模式与排坑清单

1. **无限递归派生（Subagent 套娃 Subagent）**：允许子 Agent 随意继续派生孙 Agent，很快就会触发指数级 Token 爆炸。除非有极强理由，默认禁止 Subagent 拥有再派生权限（深度限制 `max_depth = 1`）。
2. **把父 Agent 50,000 Token 的全部历史原样复制给每个子 Agent**：彻底丧失了“上下文隔离”的价值，还会让成本乘以 $N$ 倍。应当由父 Agent 提炼一份 10 行精炼任务 Brief 交给干净启动的子 Agent。
3. **只汇总成功结果、静默吞掉失败子任务**：`fan_out` 返回的 `SubagentReport` 必须显式包含 `status`、`steps` 和 `usage`；若 4 个子任务里挂了 1 个，主 Agent 必须清楚知道哪一块缺失，而不是假装全量完成。

至此，第四篇「安全沙箱、扩展生态与多智能体协同」全部落成！我们的 Harness 在功能与安全上已经羽翼丰满。但真正区分“酷炫玩具”与“可信赖工业系统”的最后一道关口，在于**看不见的工程基建**——线上出怪 Bug 怎么单步复现？改了一行提示词怎么证明真的变强了？怎么把它部署成同时支撑 CLI、IDE 与云端任务的生产服务？最后一篇，我们进入 **可观测性、评测飞轮与生产落地**！
