# 附录 B：主流工业级 Harness 架构对比矩阵

> 本附录将全书反复对照的五大代表性工业级/开源 Agent Harness 与本书配套的 `mini_harness` 放在同一张工程坐标系中逐项对比，方便你在做技术选型或自研架构评审时快速参考。

---

## B.1 六大 Harness 核心架构横向对比

| 维度 | **OpenAI Codex (`codex-rs`)** | **Anthropic Claude Code** | **OpenHands** | **SWE-agent** | **DeepAgents** | **本书 `mini_harness`** |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **核心语言与形态** | Rust 多 crate 模块化架构（CLI / TUI / `app-server` / Cloud） | TypeScript / Node.js（Ink TUI / IDE / Headless / Cloud） | Python（服务端 + Docker 运行时 + Web/CLI） | Python（研究与评测导向 CLI + 容器环境） | Python / TS（面向 LangGraph/通用 Agent 的 Batteries-Included Harness） | **纯 Python 3.11+ 零外部依赖教学运行时** |
| **循环与解耦协议** | 异步 `SQ`/`EQ` 双队列 + `app-server` JSON-RPC 2.0 协议 | 流式异步事件总线 + 内部 SDK 协议 | 事件流架构（EventStream + Action/Observation） | 经典 ReAct 步进循环 + 环境状态机 | 状态图/循环内核 + 中间件管线 | `Submission` / `Event` 异步 `AgentLoop` + JSON-RPC `HarnessServer` |
| **核心代码编辑引擎** | 专用 `apply-patch` crate（无行号多文件事务补丁，与模型协同训练） | `Edit` / `MultiEdit`（唯一上下文串替换 + 强制先读后改） | 行号编辑 / `str_replace_editor` + Bash | 自研窗口化文件编辑器 + 语法校验 ACI | 虚拟文件系统后端 + 局部编辑工具 | `read_file_numbered`（带 digest 锁）+ `search_and_replace` + 3 级模糊原子 `apply_patch` |
| **终端与执行层** | 统一 PTY 会话池 + 非交互环境变量 + `ansi-escape` 清洗 | 前台短命令 + 后台异步任务 + 输出流控与落盘 | Docker 容器内持久 Bash 会话（tmux/PTY） | Docker 隔离容器内交互式 Shell | 可插拔本地/沙箱后端执行器 | `ShellExecutor`（静态风控 + 超时 + 大日志落盘）+ `ManagedSession` |
| **上下文与压缩策略** | 分层 `AGENTS.md` + `context-fragments` + 自动/手动 Compaction + JSONL Rollout | 分层 `CLAUDE.md` + 显式 KV 缓存断点 + 微压缩/全量 `/compact` + Rollout | 事件流冷凝器（Condenser）自动摘要历史 | 历史观测滑动摘要与窗口化控制 | 上下文中间件 + 外化 Todo/Plan + 文件卸载 | `ContextAssembler`（前缀/尾注严格隔离）+ Tier1 Pruning + Tier2 Compaction + JSONL Fork/Rewind |
| **安全沙箱与权限** | **行业标杆**：Linux `bwrap`/Landlock + macOS Seatbelt + Windows 沙箱 + Prefix 规则引擎 | 工具权限规则 + 本地沙箱 + 危险命令审批 + Pre/Post Hooks | 全容器化 Docker / 远程云端沙箱强隔离 | Docker 容器隔离执行 | 中间件审批拦截 + 后端沙箱隔离 | `PrefixRuleEngine`（防复合符逃逸）+ `bwrap`/Seatbelt 包装 + 间接注入扫描 |
| **扩展生态体系** | MCP（STDIO/HTTP）+ Skills + TOML 分层配置 | MCP（含懒加载）+ Skills + Pre/Post Hooks + Plugin 打包 | 自定义 Tool/Action + MCP 集成 | YAML 工具包配置（Tool Bundles） | 插件化中间件 + Tools + Skills | `InMemoryMCPServer` + `LazyToolIndex` + `SkillRegistry` + `HookManager` |
| **多智能体协同** | `agent-roles` + `agent-graph-store` + 消息板 + 隔离工作区 | 上下文隔离 Subagent + 并行只读调研 + Worktree 支持 | Delegate Action 分层委托 | 单 Agent 深度优化为主 | 内置 `task` Subagent 委派 + 状态隔离 | `SubagentOrchestrator` + `SharedTaskBoard`（DAG 与路径租约）+ `StallMonitor` + `plan_git_worktree` |
| **可观测与评测飞轮** | OpenTelemetry + 内部回归评测 + 与模型 RLVR 深度协同 | Trace / 成本统计 + 内部评测基准 + 轨迹优化 | 完整事件流日志 + 原生 SWE-bench 评测框架 | 行业开创性 SWE-bench 评测与轨迹分析 | LangSmith / OpenTelemetry 追踪集成 | `TraceCollector` + `RecordReplayProvider` + `LoopGuard` + `evals.py`（`pass@k` + RLVR JSONL 导出） |

---

## B.2 自研 Harness 架构选型速查指南

如果你正准备为自己或公司搭建一套新的 Agent Harness，可以按团队阶段直接套用这份路线图：

1. **MVP 阶段（第 1–2 周，单人验证价值）**
   - 优先选用 **Python 或 TypeScript**，写一个 300 行以内的透明 `AgentLoop`（绝不引入黑盒框架）；
   - 配齐 **4 个核心工具**即可开工：`read_file`（带行号）、`grep`、`edit_file`/`apply_patch`、`run_shell`（带超时和头尾截断）；
   - 从第一天起就做好 **工具名排序 + 静态前缀不可变**（保住 Prompt Cache）和 **JSONL 事件落盘**。
2. **团队内测阶段（第 3–6 周，真实仓库日用）**
   - 补齐 **安全底线**：`PrefixRuleEngine` + 环境变量白名单 + 本机 OS 沙箱（macOS Seatbelt / Linux `bwrap`）+ 默认断网；
   - 补齐 **长程稳定性**：Tier-1 Tool Pruning + Tier-2 Compaction + `LoopGuard` 死循环熔断；
   - 搭建 **15–30 道真实业务回归 Eval 题库** + `RecordReplayProvider` 磁带测试。
3. **规模化生产阶段（第 2–3 月，多端与企业落地）**
   - 用 **JSON-RPC / NDJSON `HarnessServer`** 统一驱动 CLI、IDE 插件、Web UI 与 CI Headless；
   - 引入 **MCP 懒加载 + Skills + Pre/Post Hooks** 承接企业内部系统与合规红线；
   - 按需引入 **只读 Subagent + Git Worktree** 加速复杂调研与并行修改；
   - 针对云端/私人常驻场景：个人开发者按第 16 章用 **Mac mini / VPS + 零端口隧道 + `SuspendedApprovalStore` + `BudgetCircuitBreaker`** 搭建 7×24 私人云端 Agent；企业团队按第 15 章升级至 **容器预热快照 + 微虚拟机隔离 + 分级 `ModelRouter`**，并打通失败轨迹与模型后训练飞轮。

---

## B.3 延伸阅读与姊妹篇联动

- **造大脑（模型层）**：姊妹篇 [《从 0 到 1 构建大语言模型：原理、架构与全链路工程实践》](https://bigjar.github.io/build-llm-from-scratch/) —— 深入 KV-Cache 内存布局（对应本书第 3 章 Prompt Cache）、Attention 注意力机制（对应本书第 7 章 Context Rot）以及 SFT / DPO / GRPO / RLVR 后训练（对应本书第 14 章数据飞轮）。
- **核心开源参考仓库**：
  - [openai/codex](https://github.com/openai/codex)：工业级 Rust Coding Agent Harness 蓝本
  - [SWE-agent/SWE-agent](https://github.com/SWE-agent/SWE-agent)：ACI 理论与代码评测开创性工作
  - [All-Hands-AI/OpenHands](https://github.com/All-Hands-AI/OpenHands)：事件流架构与容器化全栈 Agent 平台
  - [Model Context Protocol (MCP)](https://modelcontextprotocol.io/)：智能体连接外部工具与数据的开放协议标准
