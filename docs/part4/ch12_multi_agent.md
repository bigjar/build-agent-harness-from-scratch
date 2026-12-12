# 第 12 章：多智能体协同——Subagent、任务图租约、Worktree 隔离与防内耗守望

> **本章配套源码**：[code/mini_harness/multi_agent.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/multi_agent.py) · [code/tests/test_part4_safety.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part4_safety.py)

---

## 引子：为什么“拉一个 6 人 Agent 群聊”往往比单个 Agent 更慢、更贵、还更差？

多智能体（Multi-Agent）是 AI 工程里最容易让人产生架构幻觉的领域。很多团队刚跑通单 Agent，就迫不及待地照搬人类公司组织架构，拉起一个“产品经理 Agent + 架构师 Agent + 后端 Agent + 前端 Agent + 测试 Agent + 评审 Agent”六角色群聊。

上线跑了一周，复盘数据惨不忍睹：

1. **Token 账单暴涨 5 倍**：每个子 Agent 都要重新读一遍代码库、各自冷启动系统提示词，还在群里互发了一大堆礼貌客套话；
2. **传话筒信息失真（Telephone Game）**：架构师漏说一个边界条件，后端按脑补写了实现，测试按另一个脑补写了断言，两个互相称赞“LGTM”的模块拼到一起根本编译不过；
3. **并行写文件互相覆盖**：两个 Worker 在同一个工作目录同时编辑 `routes.py` 和 `schema.py`，后写完的把先写完的改动覆盖得无影无踪；
4. **死锁与无限互审内耗**：Reviewer 挑了一个风格小刺 → Coder 改了一版 → Reviewer 又嫌命名不够优雅 → Coder 再改……两个模型来回互相客套了 14 轮，直接烧光整日配额却没合入一行代码！

多智能体工程的第一性原则极其克制：

> **能用一个干净的单 Agent 做好的事，绝不要拆多 Agent；只有当你真正需要「上下文隔离、最小权限隔离、并行吞吐或独立工作区」这四个刚需之一时，才引入多 Agent——而且协同必须建在确定性协调原语（任务图、路径租约、工件交接、停滞守望器）之上，而不是靠模型在群里自由聊天。**

---

## 12.1 什么时候该拆多 Agent？一张清晰的决策卡

| 场景 | 推荐方案 | 核心原因 |
| :--- | :--- | :--- |
| 定位并修复单个明确模块里的 Bug | **单 Agent** | 共享完整上下文与 KV Cache，零沟通损耗，最快最省 |
| 需要在大型仓库里翻阅 30 个文件做前期调研 | **只读 Subagent（Researcher）** | **上下文隔离**：30 个文件的翻找噪音留在子 Agent 一次性窗口里，主 Agent 只回收 20 行精炼结论 |
| 对 5 个独立模块并行做安全审计 / 测试覆盖分析 | **有界 Fan-Out 并行 Subagents** | **吞吐加速**：无共享写状态，5 倍墙钟时间提速 |
| 跨模块大重构（如先改 Schema，再并行改后端与前端，最后统一集成） | **SharedTaskBoard DAG + Git Worktree 隔离** | **依赖解耦 + 物理隔离**：按任务依赖与路径租约调度，杜绝踩文件与乱序合并 |
| 高度不确定、需要频繁推翻假设的探索性设计 | **单 Agent（或人工深度参与）** | 强耦合决策拆成多 Agent 只会放大传话失真与内耗 |

---

## 12.2 模式一：上下文隔离型 Subagent 与最小权限扇出

日常性价比最高的多智能体形态是**主从隔离型 Subagent**：主 Agent（Coordinator）保持极度干净的战略上下文，把脏活累活（大范围代码调研、日志排障、文档检索）外包给一次性只读 Subagent：

```mermaid
flowchart LR
    Main["主 Agent (Coordinator)<br/>保持极度干净的决策上下文"] -->|"派发只读调研 Brief"| Sub1["Subagent A (Researcher)<br/>读 15 个认证文件<br/>消费 45K 临时 Token"]
    Main -->|"派发只读调研 Brief"| Sub2["Subagent B (Researcher)<br/>读 12 个计费文件<br/>消费 38K 临时 Token"]
    Sub1 -->|"仅返回 300 Token 结构化结论"| Main
    Sub2 -->|"仅返回 300 Token 结构化结论"| Main
```

在 [`code/mini_harness/multi_agent.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/multi_agent.py) 中，`SubagentOrchestrator` 用三个硬约束保证这种派发既快又稳：

1. **最小权限工具裁剪（`_scoped_registry`）**：`SubagentSpec.allowed_tools` 显式声明工具白名单——派发 `Researcher` 时直接裁掉 `edit_file`、`apply_patch`、`run_shell`，即使子 Agent 在调研第三方代码时遭遇提示词注入，手里也完全没有破坏性武器；
2. **有界并发扇出（`asyncio.Semaphore(max_concurrency)`）**：防止一次性扇出 30 个子 Agent 把模型 API 的 RPM / TPM 限流瞬间打穿；
3. **类型化信箱（`AgentMailbox`）**：父子之间不共享可变 `history` 列表，彻底消灭并发读写竞态。

---

## 12.3 模式二：从“主从派活”到“平级协同”——四大核心原语

当任务升级为“多个 Agent 持续协作完成一个跨模块特性（Team / Swarm）”时，仅靠简单的 `fan_out` 远远不够。决定多 Agent 协同成败的，是以下**四个确定性协调原语**：

```mermaid
flowchart TD
    Board["1. SharedTaskBoard (任务图 DAG + 路径租约)<br/>t_schema (owned: api/schema.py)"] -->|"完成后释放租约并解锁"| B1["t_backend (owned: api/handler.py)<br/>Worktree A"]
    Board -->|"落盘契约工件<br/>api_contract.json"| B2["t_frontend (owned: web/client.ts)<br/>Worktree B"]
    B1 --> Gate["4. MergeGate (拓扑顺序集成验收)<br/>rebase -> 跨模块集成测试 -> merge"]
    B2 --> Gate
    Mon["3. StallMonitor (确定性守望器)<br/>巡检停滞超时 / 互审 ping-pong / 团队总预算"] -.->|"跳闸介入 / 升级 Coordinator"| Board
```

### 原语 1：共享任务图与文件所有权租约（`SharedTaskBoard`）

多 Agent 协同最大的根源性 Bug 是**“两个人不知情地同时改同一个文件”**。仅仅靠在提示词里嘱咐“你们商量好别改重了”在生产中一定会失效。

我们在 [`code/mini_harness/multi_agent.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/multi_agent.py) 中实现了确定性的 `SharedTaskBoard`：每个 `TaskNode` 显式声明 `depends_on`（前置依赖）和 `owned_paths`（修改路径租约）。

```python
class SharedTaskBoard:
    def claim(self, task_id: str, worker: str, *, now: float | None = None) -> TaskNode:
        node = self._tasks[task_id]
        missing_deps = [d for d in node.depends_on if self._tasks[d].status != "done"]
        if missing_deps:
            raise RuntimeError(f"Task '{task_id}' blocked by unfinished deps: {missing_deps}")
        active_paths = self._active_owned_paths(exclude_task_id=task_id)
        if self._paths_overlap(node.owned_paths, active_paths):
            raise RuntimeError(
                f"Path lease conflict for '{task_id}': {node.owned_paths} overlaps active {active_paths}"
            )
        node.owner = worker
        node.status = "in_progress"
        return node
```

注意 `_paths_overlap` 处理了**目录前缀包含关系**（例如 `api/` 与 `api/schema.py` 视作重叠冲突）：
- 当 `worker-1` 认领了 `t_schema`（租用 `api/schema.py`），另一个同样要改 `api/schema.py` 的 `t_overlap` 会自动从 `ready_tasks()` 中隐藏，强行认领也会直接抛出 `Path lease conflict`；
- 等 `worker-1` 调用 `complete("t_schema", artifacts=("docs/api_contract.json",))`，系统原子释放租约并立刻解锁下游 `t_backend`！

### 原语 2：工件驱动的无损交接（Artifact-Driven Handoff）

为什么人类研发团队也不靠“口头传话”协作，而是靠**接口文档、Proto/OpenAPI Schema、PR Diff 和测试报告**协作？

Agent 之间同理！让后端 Agent 用 500 字散文向前端 Agent 描述新接口，一定会漏字段、拼错枚举值；让它把机器可验证的 `docs/api_contract.json`（或类型定义文件）写入仓库并登记进 `TaskNode.artifacts`，下游 Agent 直接 `read_file` 读这份确定性工件，**传话筒失真直接归零**！

### 原语 3：停滞与内耗守望器（`StallMonitor`）

自主多 Agent 最隐蔽的风险不是“报异常崩溃”，而是**“静默空转烧钱”**：
- **死锁停滞（Worker Stalled）**：某个 Worker 卡在工具超时或互等消息上超过 5 分钟毫无进展；
- **互审乒乓（Review Ping-Pong）**：Coder 和 Reviewer 围绕一个细枝末节来回打回超过 3 轮，谁也不肯妥协；
- **团队预算失控（Team Budget Exceeded）**：单个 Agent 看起来都在预算内，但 5 个 Agent 加起来已经烧掉 60 万 Token！

[`code/mini_harness/multi_agent.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/multi_agent.py) 中的 `StallMonitor.inspect()` 独立于所有 Worker 运行（生产中由定时 Cron/Heartbeat 驱动），一旦检测到三类异常中的任意一种，立刻发射结构化 `StallAlert` 强制打断内耗，把裁决权升级回 Coordinator 或人类：

```python
alerts = monitor.inspect(board, total_team_tokens=15_000, now=1500.0)
# -> [StallAlert('budget_exceeded', ...), StallAlert('worker_stalled', ...), StallAlert('review_ping_pong', ...)]
```

### 原语 4：Git Worktree 物理隔离与拓扑顺序集成门禁

只要有 $\ge 2$ 个编辑型 Worker 同时写代码、跑单测，必须通过 `git worktree` 给每个 Worker 分配独立分支与目录（`plan_git_worktree`）：

```bash
# 1. 为每个并行 Worker 秒级创建共享 .git 对象库的隔离工作区
git worktree add -b agent/worker-a ../repo-wt-worker-a HEAD
# 2. Worker 在隔离目录内改代码、跑局部单测、提交 commit
# 3. Coordinator 按 SharedTaskBoard.topological_merge_order() 依次集成：
#    rebase 到最新主干 -> 跑跨模块集成测试 -> 通过则 merge，冲突则精准打回对应 Worker
# 4. 清理临时目录
git worktree remove --force ../repo-wt-worker-a
```

按 `topological_merge_order()` 逐个合入并过集成测试，把“多 Agent 写代码冲突”彻底降维为成熟、可回滚的软件工程 CI 合并门禁。

---

## 12.4 确定性 Workflow 编排 vs 自主 Swarm 协同的成本边界

| 维度 | 确定性代码编排（DAG Workflow / Fan-out） | 自主群聊协同（Autonomous Swarm） |
| :--- | :--- | :--- |
| **控制权** | 确定性代码决定分片、依赖、租约、并发度与合入顺序 | 多个 Agent 通过共享消息板 `@mention` 自主认领与协商 |
| **成本与步数可预测性** | **极高**（每个节点都有独立 `max_steps` 与明确工件契约） | 较低（极易出现互相客套、反复评审或范围蔓延） |
| **适用场景** | 跨模块特性拆分、批量迁移、多视角并审（覆盖 90% 工程需求） | 需求边界尚在演化、需要多专家在共享板上持续讨论的超大型项目 |
| **必备护栏** | `SharedTaskBoard` + `Semaphore` + `Worktree` | 必须在上述基础上叠加 **`StallMonitor` + 最大互审轮次 + 团队总预算硬闸** |

!!! tip "多智能体演进的四级阶梯"
    永远遵循渐进复杂度：**单 Agent** → 上下文过载时加 **只读隔离 Subagent** → 需要跨模块并行改造时加 **TaskBoard DAG + Worktree** → 只有极少数超大开放项目才引入 **自主 Swarm + StallMonitor**。跳过前两步直接上 Swarm，几乎必然得不偿失。

---

## 12.5 工业级对照：Codex 与主流多 Agent Harness

- **OpenAI Codex (`codex-rs/agent-roles`, `agent-graph-store`, `agent-message-board-client`)**：把多 Agent 能力拆成清晰的基础设施层——角色模板（Roles）、图状态存储（Agent Graph Store）、异步消息板客户端（Message Board）与隔离工作区（`inherit` / `share` / `branch`），支持由独立 Monitor 定时巡检停滞状态，并坚持“异步唤醒而非轮询等待”。
- **Claude Code / Antigravity Swarm**：主循环支持只读 Subagent 与 Worktree 隔离分支并行执行；在显式多 Agent 协同场景中，通过共享消息板 + 明确任务所有权（Brief 规定边界与完成标准）+ 独立 Monitor 防停滞实现高可控并发。
- **DeepAgents**：将 Subagent 委派（`task`）与外化任务列表作为一等原语内建在核心运行时里，降低主 Agent 编排心智负担。

---

## 12.6 反模式与排坑清单

1. **无限递归派生（Subagent 套娃 Subagent）**：允许子 Agent 随意继续派生孙 Agent，会迅速引发指数级 Token 爆炸。默认强约束 `max_depth = 1`，只允许 Coordinator 派发 Worker。
2. **用自然语言群聊代替共享任务板与路径租约**：两个模型在聊天记录里互相说“好，我来改 A，你来改 B”，三轮之后各自一压缩上下文就忘了约定，照样同时改同一个文件。所有权必须落在 `SharedTaskBoard` 确定性代码里。
3. **没有最大互审轮次限制（`max_review_rounds`）**：把 Coder Agent 和 Reviewer Agent 接成闭环却不设轮次上限，是生产中最容易烧出天价账单的多 Agent 事故之一；超过 3 轮未收敛必须强制升级裁决。
4. **把父 Agent 50,000 Token 的完整历史原样复制给每个子 Agent**：彻底毁掉“上下文隔离”价值且让费用乘以 $N$ 倍。永远通过“精炼 Brief + 确定性落盘 Artifact”交接。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part4_safety.py -k "subagent or task_board" -v`，重点观察 `test_shared_task_board_leases_dag_and_stall_monitor` 中：当 `worker-1` 认领 `t_schema` 后，`t_overlap` 如何因 `api/schema.py` 路径租约冲突被硬拦截，释放后如何同时解锁 `t_backend`，以及 `StallMonitor` 如何一次性揪出超时停滞、互审乒乓与团队预算超标；
2. 思考题：如果两个任务分别声明租用 `api/v1/` 和 `api/v1/auth.py`，我们的 `SharedTaskBoard._paths_overlap` 能正确拦住吗？如果遇到带 `./api/v1` 或 `api//v1` 的非规范路径呢？（提示：用 `PurePosixPath` 先做路径归一化！）

至此，第四篇「安全沙箱、扩展生态与多智能体协同」全部落成！最后一块拼图在于看不见的生产工程基建——下一篇，我们进入 **可观测与离线回放、Evals 与 RLVR 飞轮、多端部署，以及全书压轴实战：打造属于你的 7×24 私人云端 Agent**。
