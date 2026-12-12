# 序言与阅读指南

> **姊妹篇**：[《从 0 到 1 构建大语言模型》](https://bigjar.github.io/build-llm-from-scratch/)（造大脑） · **本书**：《从 0 到 1 构建 Agent Harness》（造运行时与工程护栏）

## 为什么今天必须系统理解 Agent Harness？

过去两年里，行业发生了一次静默却剧烈的重心迁移：

- 2023–2024 年，大家最关心的是「换一个更强的基座模型」；
- 2025–2026 年，越来越多工程团队发现：**同样的顶尖模型，套上不同的 Harness，在真实仓库修 Bug 的通过率可以相差 20 到 35 个百分点，Token 账单可以相差 5 到 10 倍，安全事故率可以相差两个数量级。**

所谓 **Agent Harness（智能体运行时框架/驾驭器）**，就是包裹在 LLM 之外、把一次次无状态 Token 采样编织成**可靠、安全、可控、可观测、低成本长程行动**的全部工程系统。

它不是 `while True: call_llm()` 这么简单。一个真正能上生产的 Harness，必须同时答好六个硬核工程问题：

```mermaid
flowchart LR
    M["大模型（无状态推理引擎）"] <--> H["Agent Harness 运行时"]
    H --> P1["1. 核心循环与事件流<br/>Loop / Steering / Cancel"]
    H --> P2["2. 模型适配与缓存经济学<br/>Provider / KV Cache 命中率"]
    H --> P3["3. 工具与代码操控引擎<br/>ACI / apply-patch / PTY"]
    H --> P4["4. 上下文与记忆引擎<br/>Assembly / Compaction / Rollout"]
    H --> P5["5. 纵深安全与扩展生态<br/>Sandbox / HITL / MCP / Skills / Hooks"]
    H --> P6["6. 可观测、评测与产品化<br/>Trace / Replay / Evals / Server"]
```

## 本书的写作方式：零黑盒、一条主线、工业对照

为了避免写成“把 API 文档翻译一遍”的概念汇编，本书严格遵守四条写作纪律：

1. **零 Agent 框架依赖**：同仓源码 [`code/mini_harness/`](https://github.com/bigjar/build-agent-harness-from-scratch/tree/main/code/mini_harness) 全部用 **纯 Python 3.11+ 标准库** 写成，不引入任何重型 Agent 框架，每一行循环、缓存追踪、补丁匹配、规则引擎、JSONL 回放、评测管线都完全透明。
2. **同一套 Harness 连续进化**：我们从第 2 章一个 100 行最小闭环起步，让它不断在真实工程场景里“撞墙”，再在后续章节逐个攻克补丁漂移、上下文腐化、命令失控、死循环与评测盲区。
3. **离线可验证的工程测试**：全书配有完整的 `pytest` 单元测试套件（`code/tests/`），借助离线 Mock 与 Record/Replay 机制，**无需花费一分钱模型 API 费用**就能跑通全部核心模块。
4. **每章直连工业级蓝本**：每一章结尾都设有「工业级对照」专栏，对照 **OpenAI Codex (`codex-rs`)、Claude Code、OpenHands、SWE-agent、DeepAgents** 等一线生产系统的真实取舍，讲清“教学版到工业版”的最后一公里差异。

## 全书地图与源码索引

| 篇目 | 章节 | 核心问题 | 配套源码 |
| :--- | :--- | :--- | :--- |
| **第一篇：全局认知与最小闭环** | [第 1 章](part1/ch01_overview.md) | 为什么模型之外的一切决定成败 | `examples/quickstart_loop.py` |
| | [第 2 章](part1/ch02_agent_loop.md) | Agentic Loop、事件协议、中断与引导 | `mini_harness/protocol.py`, `loop.py` |
| | [第 3 章](part1/ch03_provider_cache.md) | Provider 抽象、重试降级与 Prompt Cache 经济学 | `mini_harness/provider.py` |
| **第二篇：工具系统与代码操控引擎** | [第 4 章](part2/ch04_tool_aci.md) | ACI 设计、读写并行调度与错误自愈 | `mini_harness/tools.py` |
| | [第 5 章](part2/ch05_code_editing.md) | 代码搜索、Edit 与 Fuzzy `apply-patch` | `mini_harness/editing.py` |
| | [第 6 章](part2/ch06_shell_pty.md) | Shell 执行、持久会话、风控与大日志落盘 | `mini_harness/shell.py` |
| **第三篇：上下文工程与长程记忆** | [第 7 章](part3/ch07_context_engineering.md) | 分层上下文装配、前缀稳定性与注意力预算 | `mini_harness/context.py` |
| | [第 8 章](part3/ch08_compaction_rollout.md) | Pruning、Compaction、JSONL Rollout 与回溯 | `mini_harness/compaction.py` |
| | [第 9 章](part3/ch09_memory_retrieval.md) | 分层记忆、Agentic Search 与防污染 | `mini_harness/memory.py` |
| **第四篇：安全沙箱、扩展与多智能体** | [第 10 章](part4/ch10_sandbox_approval.md) | HITL 审批、Prefix 规则、OS 沙箱与注入防护 | `mini_harness/sandbox.py` |
| | [第 11 章](part4/ch11_mcp_skills_hooks.md) | MCP / Skills / Hooks 分工与工具懒加载 | `mini_harness/extensions.py` |
| | [第 12 章](part4/ch12_multi_agent.md) | 多智能体协同：Subagent、任务图租约、Worktree 与守望器 | `mini_harness/multi_agent.py` |
| **第五篇：可观测、评测与生产落地** | [第 13 章](part5/ch13_trace_replay.md) | Trace 账本、Record/Replay 与死循环熔断 | `mini_harness/observability.py` |
| | [第 14 章](part5/ch14_evals_flywheel.md) | Evals 体系、Pass@k 与 RLVR/GRPO 轨迹飞轮 | `mini_harness/evals.py` |
| | [第 15 章](part5/ch15_production_deployment.md) | Client-Server 多端协议、云端执行与模型路由 | `mini_harness/server.py` |
| | [第 16 章](part5/ch16_personal_cloud_agent.md) | 私人云端 Agent：7×24 常驻、远程异步审批与数据主权 | `mini_harness/personal_cloud.py` |
| **附录** | [附录 A](appendix/appendix_a_pitfalls.md) | 高频生产故障排坑与反模式手册 | `code/tests/` |
| | [附录 B](appendix/appendix_b_architecture_matrix.md) | 主流工业级 Harness 架构对比矩阵 | — |

## 快速开始

```bash
git clone https://github.com/bigjar/build-agent-harness-from-scratch.git
cd build-agent-harness-from-scratch

# 运行全书 5 篇对应的单元测试（纯 Python 标准库 + pytest，无需 API Key）
PYTHONPATH=code pytest code/tests -v

# 跑通第 1–2 章的 100 行最小闭环示例
PYTHONPATH=code python3 code/examples/quickstart_loop.py
```

准备好之后，让我们从 [第 1 章：什么是 Agent Harness](part1/ch01_overview.md) 出发。
