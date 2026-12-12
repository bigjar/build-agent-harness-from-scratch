# 《从 0 到 1 构建 Agent Harness：核心循环、上下文工程、沙箱安全与生产级架构》

> *Building an Agent Harness from Scratch: Agentic Loops, Context Engineering, Sandboxing, and Production Architecture*

[![Test & Deploy Book](https://github.com/bigjar/build-agent-harness-from-scratch/actions/workflows/deploy.yml/badge.svg)](https://github.com/bigjar/build-agent-harness-from-scratch/actions/workflows/deploy.yml)

本书是一本**零黑盒框架、代码驱动、直通生产架构**的 Agent Harness 开源电子书。如果说姊妹篇 [《从 0 到 1 构建大语言模型》](https://bigjar.github.io/build-llm-from-scratch/) 讲的是如何从随机数炼出「大脑」，本书讲的就是如何为大模型装上**躯干、神经系统、记忆宫殿、安全护栏与评测飞轮**。

- **在线阅读（GitHub Pages）**：https://bigjar.github.io/build-agent-harness-from-scratch/
- **同仓零依赖 Python 源码**：[`code/mini_harness/`](code/mini_harness/)（全套模块均配离线可运行的 `pytest` 单元测试）
- **姊妹篇电子书**：[《从 0 到 1 构建大语言模型》](https://github.com/bigjar/build-llm-from-scratch)

## 全书结构

- **第一篇：全局认知与最小闭环**（第 1–3 章）：Agent Harness 架构全景、100 行事件流 Agentic Loop、Provider 抽象与 Prompt Cache 经济学
- **第二篇：工具系统与代码操控引擎**（第 4–6 章）：ACI 工具设计与错误自愈、Search/Edit/`apply-patch` 代码编辑引擎、Shell 与持久化终端会话
- **第三篇：上下文工程与长程记忆**（第 7–9 章）：分层上下文装配与注意力预算、Tool Pruning / Compaction 与 JSONL Rollout 回溯、跨会话长期记忆与检索
- **第四篇：安全沙箱、扩展生态与多智能体协同**（第 10–12 章）：审批策略与 OS 级沙箱（Seatbelt / Bubblewrap）、MCP / Skills / Hooks 正交分工、Subagent / 任务图租约 / 守望器与 Worktree 协同
- **第五篇：可观测性、评测体系与生产落地**（第 13–16 章）：Trace 账本与 Record/Replay 确定性调试、SWE-bench 范式 Evals 与 RLVR 数据飞轮、Client-Server 多端与云端部署、7×24 私人云端 Agent（远程异步审批与数据主权）
- **附录 A & B**：Agent Harness 排坑与反模式手册、主流工业级 Harness（Codex / Claude Code / OpenHands / SWE-agent / DeepAgents）架构对比矩阵

## 本地运行源码测试与预览电子书

```bash
pip install -r requirements.txt

# 1. 离线运行全书配套 mini_harness 单元测试（无需 API Key）
PYTHONPATH=code pytest code/tests -v

# 2. 离线体验交互式 Coding Agent CLI（或配置 OPENAI_API_KEY 接入真实模型）
PYTHONPATH=code python3 -m mini_harness.cli --demo

# 3. 本地实时预览电子书
mkdocs serve
```

浏览器打开 `http://127.0.0.1:8000` 即可阅读。
