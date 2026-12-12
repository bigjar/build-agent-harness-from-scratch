# 第 15 章：产品形态与工程部署——TUI、IDE、Cloud 与远程执行

> **本章配套源码**：[code/mini_harness/server.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/server.py) · [code/tests/test_part5_prod.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part5_prod.py)

---

## 引子：CLI 刚在公司内部爆火一周，四个团队同时找上门要接入！

你的命令行版 Coding Agent 刚上线一周就成了团队明星工具。紧接着周一早会，四个需求方齐刷刷围住了你的工位：

- **后端老王**：“能不能做个炫酷的终端 TUI，支持流式 Diff 彩色高亮和快捷键审批？”
- **前端小美**：“我们全员用 VS Code，能不能装个 IDE 插件，选中一段代码右键一键重构？”
- **产品经理**：“我不会开终端啊，能不能给我个 Web 页面，在网页里也能给 Agent 派活看进度？”
- **DevOps 老张**：“CI/CD 流水线里能不能跑个 Headless 无头模式，每次提 PR 自动跑安全审计吐 JSON 报告？”

如果你的 Agent 循环当初像玩具一样写死在了终端 `print()` 和 `input()` 里，此刻你只有一条绝望的路——复制粘贴维护四套各自腐烂的代码库！

但正因为你从第 2 章起就死守了 **Submission / Event 前后厨分离**，今天你只需要在内核外面包一层不到 90 行的 **传输无关 JSON-RPC 2.0 协议层（`HarnessServer`）**，就能用**同一颗心脏**同时驱动 TUI、IDE、Web 与 CI 四端！

---

## 15.1 一核多端：Client-Server 架构与真实 JSON-RPC / NDJSON 报文

借鉴 LSP（Language Server Protocol）统一全球编辑器生态的经典架构，现代顶级 Harness 几乎清一色采用 **行分隔 JSON-RPC 2.0（NDJSON over stdio / Unix Socket / WebSocket）**：

```mermaid
flowchart LR
    C1["终端 TUI<br/>(stdio / Unix Socket)"] --> Srv
    C2["IDE 插件<br/>(VS Code / JetBrains)"] --> Srv
    C3["Web 控制台<br/>(WebSocket / SSE)"] --> Srv
    C4["CI Headless 脚本<br/>(单次管道输出 JSON)"] --> Srv

    subgraph Core["统一 HarnessServer 进程（一核多端）"]
        Srv["JSON-RPC 2.0 / NDJSON 路由层<br/>session.create / turn.run / history / close"]
        Mgr["SessionManager<br/>多会话状态 + Rollout 持久化"]
        Router["ModelRouter<br/>fast / balanced / deep_reasoning"]
        Engine["AgentLoop + Tools + Context + Sandbox"]
        Srv --> Mgr --> Engine
        Engine <--> Router
    end
```

看看 [`code/mini_harness/server.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/server.py) 中 `HarnessServer.handle_json_line()` 真实跑通的一次完整四步线缆对话：

```json
// 1. 客户端创建隔离会话
--> {"id": 1, "method": "session.create"}
<-- {"jsonrpc": "2.0", "id": 1, "result": {"session_id": "sess_a1b2c3d4"}}

// 2. 提交一轮任务，拿回终态、用量与有序事件流
--> {"id": 2, "method": "turn.run", "params": {"session_id": "sess_a1b2c3d4", "input": "Fix auth.py"}}
<-- {"jsonrpc": "2.0", "id": 2, "result": {"turn_id": "...", "status": "completed", "final_text": "...", "steps": 2, "usage": {"input_tokens": 930, "cached_input_tokens": 420, "output_tokens": 58}, "events": [...]}}

// 3. 前端刷新或重连后无缝拉取完整会话历史
--> {"id": 3, "method": "session.history", "params": {"session_id": "sess_a1b2c3d4"}}
<-- {"jsonrpc": "2.0", "id": 3, "result": {"messages": [...]}}

// 4. 释放会话资源
--> {"id": 4, "method": "session.close", "params": {"session_id": "sess_a1b2c3d4"}}
<-- {"jsonrpc": "2.0", "id": 4, "result": {"closed": true}}
```

这套解耦带来了三大降维打击优势：
1. **跨语言零成本**：内核用 Python 或 Rust（如 Codex）写，IDE 插件用 TypeScript、Web 用 React、桌面端用 Swift/Electron，彼此只认这份 JSON-RPC 契约；
2. **UI 崩溃不丢任务**：浏览器不小心关了、VS Code 卡死重启了，后台 `HarnessServer` 里的 Agent 照样稳稳干活，重连后按 `session_id` 与断点 `seq` 无缝接回画面；
3. **CI Headless 开箱即用**：在 GitHub Actions 里用一行管道喂入 `turn.run` JSON，直接用 `jq` 取出 `result.status` 与审计结果作为合入卡点！

---

## 15.2 成本与速度的终极杠杆：三级动态路由（`ModelRouter`）

上线跑满一个月后，老板一定会来问同一个问题：“质量不降的前提下，怎么把 API 账单再砍一半？”

答案是：**别拿 1,000 马力的旗舰推理模型去干“写 1 句 Commit 信息”和“总结 200 行日志”的杂活！**

[`code/mini_harness/server.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/server.py) 中的 `ModelRouter` 实现了生产中最实用、投资回报率最高的三级路由策略：

| 档位 | 适用子任务 | 推理档位 | 经济与延迟收益 |
| :--- | :--- | :--- | :--- |
| **`fast`（轻量快反档）** | Commit 信息生成、大日志摘要、上下文 Compaction、只读搜索汇总 | `low` | 首字延迟 `< 1s`，费用不到旗舰档的 **1/10** |
| **`balanced`（主力均衡档）** | 常规功能开发、日常 Bug 修复、单测编写（承接 ~80% 主循环流量） | `medium` | 代码能力与成本的最佳甜点区 |
| **`deep_reasoning`（深度攻坚档）** | 复杂架构方案、安全审计，以及**连续失败 $\ge 2$ 次自动升级（Escalation）** | `high` | 关键时刻拉满智商，绝不让中等模型在疑难杂症里空烧 20 步 |

!!! tip "切忌在同一个活跃对话主循环里每步频繁来回切换底层模型"
    因为不同模型的 Tokenizer 与服务端 KV Cache 互不互通，在主循环里第 1 步用小模型、第 2 步换大模型、第 3 步又切回小模型，会**把第 3 章辛苦攒下的 90% Prompt Cache 震成碎片**！
    正确做法是：**按会话或独立子任务（后台 Compaction、只读 Subagent、连败后整体升级）粒度路由**，既省大钱，又保缓存！

---

## 15.3 企业级云端异步 Agent（Cloud Tasks）：如何把 8 分钟冷启动压到 8 秒？

当团队想在云端同时派出 20 个异步 Agent 自动处理 GitHub Issue 并批量提 PR 时，本地开发机架构会立刻撞上四座大山：

1. **冷启动延迟（8 分钟 → 8 秒的秘密）**：每次拉起空容器从零 `git clone` + `pip install` + `npm ci` + `cargo build`，光准备环境就花 8 分钟！生产级云端 Harness 会定期为活跃仓库预构建 **文件系统预热快照（OverlayFS / Firecracker Snapshot）**——新任务进来直接秒级克隆快照，仅执行一次增量 `git fetch`，**8 秒内即可开始读代码**；
2. **强多租户安全隔离**：云端跑着任意外部 PR 代码，必须采用 **Firecracker / gVisor / Kata 微虚拟机** + 严苛的出网白名单代理（Egress Proxy）；
3. **凭据外置架构（Zero-Secret Container）**：**容器内部绝对不存放永久 Git Push Token 或生产密钥！** Agent 在断网容器里改完代码、跑完单测后只产出一份干净的 Git Patch；由容器外部的受控控制面审计 Diff 后，代为推送分支并创建 Pull Request；
4. **可抢占实例断点续传**：云端 Spot 实例随时可能被回收。借助第 8 章的 JSONL Rollout + 增量补丁定期同步对象存储，调度器在另一台机器 10 秒拉起新容器即可原位续跑。

---

## 15.4 生产上线前终极体检清单

在把你的 Agent Harness 正式交付给团队或外部用户前，逐项勾选这 8 条生命线：

- [ ] **KV Prompt Cache 命中率 $\ge 75\%$**：静态前缀固定、工具字典序锁定、动态状态甩至尾部、历史滞回压缩；
- [ ] **全链路流式与并发加速**：SSE 逐块吐字 + 碎片 Tool Call 容错拼装 + 连续只读工具并发批调度；
- [ ] **ACI 输出封顶**：所有工具与 MCP 返回强制头尾双保留截断 + 大日志落盘 + ANSI/进度条清洗；
- [ ] **事务级代码编辑**：采用 `apply-patch` 或乐观锁局部编辑，彻底禁用大文件整篇覆盖；
- [ ] **纵深安全就位**：Prefix 规则（拦截复合/重定向/换行符）+ OS 沙箱 + 默认断网 + 净室环境变量；
- [ ] **防失控总闸**：单 Turn `max_steps` + `LoopGuard` 熔断 + 会话/日级费用上限；
- [ ] **可透视可回放**：JSONL Trace 账本（拆分 `human_wait_ms`）+ 关键故障固化进 `RecordReplayProvider` CI 回归；
- [ ] **科学评测门禁**：私有回归题库 + 安全红队用例接入发版流水线，杜绝“凭感觉改 Prompt”。

---

## 15.5 工业级对照与本章动手实验

- **OpenAI Codex (`codex-rs/app-server` & `cloud-tasks`)**：完美印证了“一核多端 + 云端延伸”范式——同一套 Rust 核心通过 `app-server`（独立 `app-server-protocol` 定义的 JSON-RPC 协议）同时驱动终端 TUI、桌面端、IDE 扩展与外部 SDK，并通过 `cloud-tasks` 将完全一致的执行契约无缝延伸至云端沙箱池。
- **动手实验**：运行 `PYTHONPATH=code pytest code/tests/test_part5_prod.py -k test_harness_json_rpc -v`，试着在 `HarnessServer._dispatch` 里新增一个 `turn.steer` RPC 方法，让远程客户端可以在任务运行中途通过 JSON-RPC 动态纠偏！

---

## 延伸：从大厂云端集群，走向“完全属于你自己的 7×24 私人云端 Agent”

本章我们打通了一核多端与企业级云端容器集群。但对绝大多数个人开发者而言，手里并没有千机 Firecracker 集群——如何仅用一台月付几美元的 VPS 或家里常开的 Mac mini，在**零公网裸奔端口、防半夜刷爆信用卡、支持跨小时手机异步审批**的前提下，养出一个 7×24 在线、数据 100% 归你所有的私人云端数字分身？

让我们步入全书压轴终章：[第 16 章：私人云端 Agent——7×24 常驻架构、远程异步审批与数据主权](ch16_personal_cloud_agent.md)！
