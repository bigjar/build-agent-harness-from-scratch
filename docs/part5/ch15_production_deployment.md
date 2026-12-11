# 第 15 章：产品形态与工程部署——TUI、IDE、Cloud 与远程执行

> **本章配套源码**：[code/mini_harness/server.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/server.py) · [code/tests/test_part5_prod.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part5_prod.py)

---

## 引子：为什么优秀的 Harness 团队，只需要写一套核心引擎？

当你的命令行版 Coding Agent 在公司内部爆火之后，产品需求会在一个月内从四面八方涌来：

- 后端同事想要酷炫的 **终端 TUI**（支持实时流式 Diff 高亮与快捷键审批）；
- 前端和移动端同事想要 **VS Code / JetBrains IDE 插件**（支持选中代码一键对话、内联接受修改）；
- 架构师和 PM 想要 **Web 控制台**（手机上也能丢一个异步任务，让 Agent 在云端改完直接提 GitHub PR）；
- DevOps 想要 **CI/CD Headless 模式**（每次 PR 提交自动触发安全审计和单测补全，输出机器可读 JSON）。

如果你当初在第 2 章把循环写死在了终端 `print()` 里，现在就得维护四套彼此分裂、Bug 各异的 Agent 逻辑！

相反，因为我们从第 2 章起就坚持了 **Submission / Event 事件流解耦**，现在只需要在内核外面包一层薄薄的 **Client-Server 协议层（JSON-RPC 2.0 / NDJSON）**，就能用**同一套 Harness 内核**无缝驱动所有四种产品形态！

---

## 15.1 一核多端：Client-Server 架构与 JSON-RPC / NDJSON 协议

```mermaid
flowchart LR
    C1["终端 TUI 客户端<br/>(stdio / Unix Socket)"] --> Srv
    C2["IDE 插件<br/>(VS Code / JetBrains)"] --> Srv
    C3["Web UI 控制台<br/>(WebSocket / SSE)"] --> Srv
    C4["CI/CD Headless 脚本<br/>(单次 JSON 管道)"] --> Srv

    subgraph Core["统一 HarnessServer 进程"]
        Srv["JSON-RPC 2.0 / NDJSON 路由层<br/>session.create / turn.run / steer / cancel"]
        Mgr["SessionManager<br/>多会话状态 + Rollout 持久化"]
        Router["ModelRouter<br/>fast / balanced / deep_reasoning"]
        Engine["AgentLoop + Tools + Context + Sandbox"]
        Srv --> Mgr --> Engine
        Engine <--> Router
    end
```

为什么工业界不约而同选择了 **行分隔 JSON-RPC（NDJSON over stdio / Unix Socket / WebSocket）** 作为 Harness 的标准通信协议（类似于 LSP 语言服务器协议）？

1. **跨语言零门槛**：内核可以用 Rust（如 Codex）或 Python（如 `mini_harness`）写，IDE 插件用 TypeScript 写，Web 前端用 React 写，彼此只认标准 JSON-RPC 契约；
2. **原生流式与双向通信**：客户端随时可以发送 `turn.steer` 或 `turn.cancel`，服务端随时可以反向推送 `assistant.text_delta`、`tool.started` 或 `approval.request` 请求前端弹窗；
3. **进程隔离与热重启**：前端 UI 崩溃或刷新页面不会杀掉正在云端/后台运行的 Agent 会话，重连后拉取 `session.history` 和断点 `seq` 即可无缝续接！

来看 [`code/mini_harness/server.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/server.py) 中 `HarnessServer` 的传输无关实现：它接收一行 JSON-RPC 字符串，分发至 `session.create`、`turn.run`、`session.history`、`session.close`，返回标准 JSON-RPC 2.0 响应（包含完整事件列表与 Token/Cache 账本）。无论外面接的是 `stdin/stdout` 管道、TCP/Unix Socket 还是 FastAPI WebSocket，内核代码一行都不用改。

---

## 15.2 成本与速度的终极杠杆：分级模型路由（`ModelRouter`）

在真实生产流量里，如果把所有任务——从“总结 5 行 `git diff` 写提交信息”到“排查分布式死锁”——全部无脑打到最贵、最慢的旗舰高推理模型，既浪费 60% 预算，又把简单操作的响应速度拖慢 5 倍。

[`code/mini_harness/server.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/server.py) 中的 `ModelRouter` 展示了生产中最实用的**三级动态路由策略**：

| 模型档位 | 适用子任务 | 典型推理档位 | 核心价值 |
| :--- | :--- | :--- | :--- |
| **`fast`（轻量快速档）** | Commit 信息生成、大日志摘要、上下文 Compaction、只读搜索汇总 | `low` | 延迟 `< 1s`，成本不到旗舰模型的 1/10 |
| **`balanced`（主力均衡档）** | 常规功能开发、常规 Bug 修复、单测编写（覆盖 ~80% 主循环步数） | `medium` | 性价比与代码能力最佳平衡点 |
| **`deep_reasoning`（深度推理档）** | 架构方案设计、安全审计、以及**连续失败 $\ge 2$ 次自动升级（Escalation）** | `high` | 专治疑难杂症，绝不让弱模型在死胡同里白烧 20 步 |

> [!TIP]
> **切忌在同一个活跃对话主循环里每步频繁来回切换底层模型！** 因为不同模型的 Tokenizer 与 KV Cache 互不共享，频繁换模型会击穿第 3 章辛苦攒下的 Prompt Cache。正确做法是：**按会话/子任务粒度路由**（例如主循环稳定跑在 `balanced`，后台 Compaction 和独立只读 Subagent 跑在 `fast`，遇到连败升级或疑难规划切换至 `deep_reasoning`）。

---

## 15.3 云端异步 Agent（Cloud Tasks）：从本机助手到 7×24 工程团队

本机 CLI/IDE Agent 解决的是“开发者坐在电脑前的实时副驾驶”；而 **Cloud Async Agent（云端异步后台任务）** 则把 Harness 推向了“同时派 10 个数字工程师去后台修 10 个 Issue 并提交 PR”的全新范式。

把本地 Harness 搬上云端，必须额外解决四个生产基础设施难题：

1. **冷启动速度（Container Snapshot / Pre-warmed Pool）**：如果每个任务都要从零 `git clone` + `pip install` + `npm ci` + 编译依赖，光准备环境就要等 8 分钟！生产级云端 Harness 会定期为目标仓库构建**预热快照（Filesystem Snapshot / OverlayFS / Firecracker Snapshot）**，新任务拉起时仅执行增量 `git fetch`，10 秒内即进入编码状态；
2. **强多租户安全隔离**：云端环境跑着不同项目/不同用户的任意代码与测试命令，OS 级 `bwrap` 不够，必须采用 **独立微虚拟机（Firecracker / Kata Containers / gVisor）+ 严格出网白名单代理（Egress Proxy）**，并在容器内绝不存放永久 Git 凭据——容器外由宿主机控制面统一审核 diff 并代为创建 Pull Request；
3. **幂等与断点续传**：云端容器可能因抢占式实例回收或 OOM 意外重启。借助第 8 章的 JSONL Rollout + 对象存储定期同步工作区增量补丁，调度器可以在新容器里秒级续跑未完成任务；
4. **结构化验收交付物**：云端异步任务没有人类实时盯屏，交付物必须是一份自证清白的“工程验收包”——干净的 Git Diff / PR 链接、完整的测试通过日志、Trace 成本摘要与人工审阅重点清单。

---

## 15.4 生产级性能与成本优化终极检查清单

上线前，用这张 8 项清单给你的 Agent Harness 做一次全面体检：

- [ ] **KV Prompt Cache 命中率 $\ge 75\%$**：静态前缀固定、工具名严格排序、动态状态后置尾部、历史只追加 + 滞回压缩；
- [ ] **首字延迟（TTFT）与并发 IO**：全链路流式 SSE 输出；连续只读工具批量并行；禁止无谓同步阻塞；
- [ ] **ACI 输出封顶**：每个工具输出有硬字符/Token 上限 + 头尾双保留截断 + 大日志落盘；
- [ ] **编辑事务安全**：采用 `apply-patch` 或带内容指纹校验的局部编辑，禁止整文件覆盖；
- [ ] **纵深安全就位**：默认工作区写隔离 + 默认断网沙箱 + 复合操作符强制人工审批 + 环境变量白名单脱敏；
- [ ] **防失控护栏**：单 Turn `max_steps` + `LoopGuard` 死循环熔断 + 单会话/单日 Token 费用总闸；
- [ ] **可调试可回放**：全链路 JSONL Trace 落盘 + 关键故障入库 Record/Replay 离线回归测试；
- [ ] **评测门禁**：核心回归集 + 安全红队用例接入 CI/发版流水线，杜绝“凭感觉改 Prompt”。

---

## 15.5 工业级对照：Codex `app-server` 与云端任务体系

- **OpenAI Codex (`codex-rs/app-server` & `cloud-tasks`)**：完美诠释了本章的“一核多端 + 云端延伸”架构——底层一套 Rust 核心引擎，往上通过 `app-server`（JSON-RPC 协议 + 独立 `app-server-protocol` schema 定义）同时服务 CLI TUI、桌面端、IDE 扩展与外部 SDK；并通过 `cloud-tasks` 将同样的执行契约无缝延伸至云端隔离容器，自动跑完任务并生成可一键拉回本地的 Diff / PR。
- **Claude Code / OpenHands**：同样提供交互式终端、IDE 集成、CI Headless（`--print` / 结构化 JSON 输出）以及云端沙箱异步执行形态，让同一个 Harness 内核覆盖从个人编码到团队自动化研发的全场景。

---

## 全书结语：造完“大脑”与“躯干”之后

回顾我们走过的旅程：
- 在姊妹篇《从 0 到 1 构建大语言模型》里，我们用纯 PyTorch 从一行行随机数炼出了会推理的大脑；
- 在这本《从 0 到 1 构建 Agent Harness》里，我们用零依赖纯 Python 从 100 行事件循环起步，一层层亲手造出了工具 ACI、事务补丁、Shell 引擎、分层上下文、两级压缩与回溯、抗投毒记忆、OS 沙箱、MCP/Skills/Hooks、多智能体协同、确定性回放调试、Evals/RLVR 飞轮以及多端 JSON-RPC 服务端。

大模型能力每个季度都在刷新上限，但**好架构的工程原理历久弥新**：确定性边界、高信噪比界面、前缀缓存经济学、纵深安全隔离与数据驱动评测，永远是把前沿智能转化为可靠生产力的真正基石。

接下来，两份浓缩实战手册将作为你日常开发的案头参考：
- [附录 A：Agent Harness 排坑与反模式手册](../appendix/appendix_a_pitfalls.md)
- [附录 B：主流工业级 Harness 架构对比矩阵](../appendix/appendix_b_architecture_matrix.md)
