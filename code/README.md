# `mini_harness` — 全书配套零框架 Python Agent Harness

本目录包含《从 0 到 1 构建 Agent Harness》第 1–16 章的全部可运行源码与离线单元测试。所有核心模块均仅依赖 **Python 3.11+ 标准库**，不引入任何黑盒 Agent 框架。

## 模块与章节映射

| 模块 | 对应章节 | 核心能力 |
| :--- | :--- | :--- |
| `mini_harness/cli.py` | 第 1–2 章 | 真实交互式 Coding Agent CLI（支持 `--demo` 离线体验与任意 OpenAI/DeepSeek API Key 实战） |
| `mini_harness/protocol.py` | 第 2 章 | `Message`、`ToolCall`、`Submission`、`Event` 协议定义 |
| `mini_harness/loop.py` | 第 2 章 | 异步事件流 Agentic Loop、流式增量推送、中断取消、运行中 Steering 注入 |
| `mini_harness/provider.py` | 第 2–3 章 | Provider 抽象、`SSEStreamAssembler` 碎片化流式拼装、指数退避重试、Prompt Cache 前缀追踪 |
| `mini_harness/tools.py` | 第 4 章 | `ToolSpec`、`ToolRegistry`、只读并行/写入串行调度、ACI 截断与结构化错误 |
| `mini_harness/editing.py` | 第 5 章 | 行号读取、`rg`/纯 Python 搜索、Search-Replace 与容错 Unified Patch (`apply_patch`) |
| `mini_harness/shell.py` | 第 6 章 | 短命令与持久化后台会话、危险命令静态风控、进程组超时清理与大输出落盘摘要 |
| `mini_harness/context.py` | 第 7 章 | 分层上下文装配（System / Developer / `AGENTS.md` / Env / History）与前缀稳定性保护 |
| `mini_harness/compaction.py` | 第 8 章 | 工具输出裁剪（Pruning）、语义压缩（Compaction）、JSONL Rollout 持久化/Fork/Rewind |
| `mini_harness/memory.py` | 第 9 章 | 工作/项目/用户三层记忆、BM25-like 词法+标签混合检索、去重/TTL/防注入 |
| `mini_harness/sandbox.py` | 第 10 章 | HITL 审批策略、Prefix 规则引擎、路径策略、Seatbelt/Bubblewrap 沙箱包装与注入检测 |
| `mini_harness/extensions.py` | 第 11 章 | MCP 工具桥接、Skills 渐进式披露、Hooks 确定性拦截器、LazyToolIndex |
| `mini_harness/multi_agent.py` | 第 12 章 | 上下文隔离 Subagent、`SharedTaskBoard` DAG 与路径租约、`StallMonitor` 与 Worktree 隔离 |
| `mini_harness/observability.py` | 第 13 章 | TraceCollector 成本与缓存账本、Record/Replay 离线确定性回放、LoopGuard 熔断器 |
| `mini_harness/evals.py` | 第 14 章 | 确定性评测器、Rubric 打分、Pass@k 与轨迹指标、RLVR/GRPO 训练数据导出 |
| `mini_harness/server.py` | 第 15 章 | Client-Server NDJSON/JSON-RPC 协议服务端、多会话管理、模型路由 |
| `mini_harness/personal_cloud.py` | 第 16 章 | 私人云端 Agent：Webhook HMAC 验签与防重、无人值守预算熔断、跨小时 Suspend/Resume 异步审批 |

## 运行测试与示例

```bash
PYTHONPATH=code pytest code/tests -v
PYTHONPATH=code python3 code/examples/quickstart_loop.py
```
