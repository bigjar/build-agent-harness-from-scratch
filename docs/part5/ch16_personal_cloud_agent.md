# 第 16 章：私人云端 Agent——7×24 常驻架构、远程异步审批与数据主权

> **本章配套源码**：[code/mini_harness/personal_cloud.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/personal_cloud.py) · [code/tests/test_part5_prod.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part5_prod.py)

---

## 引子：当你关掉笔记本盖子之后，你的 Agent 也在跟着睡觉吗？

前 15 章里，我们已经造出了一套非常强悍的 Agent Harness，甚至在第 15 章讨论了大厂级的云端多租户容器集群。但对于绝大多数个人开发者和极客团队而言，真正击中痛点的日常场景其实是下面这三件事：

1. **下班地铁上灵光一闪**：你在手机上发一条消息——“帮我把 `payments` 仓库里昨天那条 Issue #42 复现一下，修好跑通 `pytest`，提个 Draft PR，明早我来看”；
2. **凌晨 2 点的无人值守巡检**：CI 夜间构建挂了、或者线上日志冒出新的 500 错误，Webhook 自动唤醒你家里 Mac mini 或私人 VPS 上 7×24 在线的 Agent，先在只读沙箱里定位根因、写好复现测试和修复补丁；
3. **绝对的数据主权与睡眠安心**：代码、私有笔记、API Key 和跨会话记忆 **100% 留在你自己的机器里**，绝不交给第三方 SaaS 托管；半夜遇到 `git push` 或改配置等高危动作时，自动挂起等你早上起床在手机上点“批准”；就算凌晨 3 点某个定时任务陷入异常，硬性美元熔断闸也会立刻切断运行，绝不让你一觉醒来收到 200 美元账单！

这就是 2026 年最迷人也最实用的 Agent 落地形态——**私人云端 Agent（Personal Cloud / Always-On Agent）**。它不需要几百台服务器，只需要一台 **月付 5–10 美元的 4C8G VPS，或者家里常开的 Mac mini / NAS**，就能把本书前 15 章造出的全部积木组装成一台真正 7×24 运转的数字工程助理。

---

## 16.1 从“交互式本地 CLI”到“7×24 私人云端”的五大架构跃迁

把本机 CLI 简单丢到 `tmux` 或 `nohup` 里常驻后台，**绝不等于**私人云端 Agent。当 Harness 脱离你的实时盯屏进入 7×24 无人值守态，以下五个新工程问题会立刻浮出水面：

```mermaid
flowchart LR
    subgraph Inputs["1. 多源触发入口（零公网裸奔端口）"]
        IM["手机 IM / Web<br/>(经 Tailscale / P2P Tunnel)"]
        WH["GitHub / 监控 Webhook<br/>(HMAC-SHA256 + 幂等去重)"]
        CRON["Cron / Heartbeat 定时巡检"]
    end

    subgraph Runtime["2. 单机私人云端 Harness 守护进程 (Mac mini / VPS)"]
        GW["TriggerRouter + BudgetCircuitBreaker<br/>小时/日级美元熔断闸"]
        Core["按项目隔离的 AgentLoop + OS Sandbox<br/>(Bubblewrap / Seatbelt · 默认断网)"]
        Apr["SuspendedApprovalStore<br/>跨小时 Suspend -> 释放内存 -> 远程 Resume"]
        Store["本地主权存储<br/>RolloutStore (JSONL) + MemoryStore + Vault"]
        GW --> Core
        Core <--> Apr
        Core <--> Store
    end

    Inputs --> GW
    Apr -.->|"手机推送审批卡片<br/>6 小时后点击批准"| GW
```

这五个核心问题，每一个都必须用确定性代码解决：

1. **多源异步唤醒与幂等防重**（IM / Webhook / Cron）；
2. **跨小时级的异步挂起与恢复（Suspend & Resume HITL）**；
3. **零公网端口的零信任安全接入**；
4. **无人值守美元预算熔断器**；
5. **个人数据主权、多项目隔离与单机运维蓝图**。

---

## 16.2 多源触发网关：HMAC 验签与幂等防重

本地 CLI 只有一种入口（你在终端敲回车）；私人云端 Agent 则同时面对三类来源迥异的触发事件（[`code/mini_harness/personal_cloud.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/personal_cloud.py) 中的 `TriggerEvent`）：

- **`im`（远程人类指令）**：来自私有 Web UI、Telegram/Slack/飞书私有机器人，拥有最高交互优先级；
- **`webhook`（外部事件驱动）**：来自 GitHub Issue/PR 评论、CI 失败回调或告警系统；
- **`cron`（定时主动巡检）**：例如每天凌晨 3 点检查依赖安全漏洞、整理昨日提交周报、跑慢速回归测试。

接入 Webhook 和移动网络时，必须守住两条底线：

1. **恒定时间 HMAC-SHA256 验签（`verify_webhook_signature`）**：绝不能直接信任发往 Webhook URL 的 HTTP POST！使用 `hmac.compare_digest` 校验签名（兼容 GitHub `X-Hub-Signature-256`），防止时序侧信道攻击与伪造任务注入；
2. **幂等键去重（`TriggerDeduplicator`）**：GitHub Webhook 超时未收到 200 会自动重试 3 次，弱网下的手机端也会重复发包；如果不对 `idempotency_key`（如 `gh-issue-42-delivery-uuid`）去重，你的 Agent 会同时拉起 3 个一模一样的并发任务烧 3 份钱！

---

## 16.3 跨小时异步审批：Suspend & Resume 状态机

这是私人云端 Agent 与本机 CLI **最本质的运行时差异**：

- **本机 CLI**：模型请求执行 `git push origin fix/issue-42`，你在屏幕前 3 秒内敲下 `y`，协程原地唤醒继续跑；
- **私人云端 Agent**：凌晨 2:15 巡检任务修完 Bug、跑通全部单测，走到了最后一步 `git push`（被第 10 章的 `PrefixRuleEngine` 判为 `ASK`）。此时你正在熟睡——你不可能让一个 Python 进程和沙箱容器死等 7 个小时，更不能因为等不到回复就干脆把 `git push` 设为自动放行！

正确的工程解法是 **跨小时挂起与恢复状态机（`SuspendedApprovalStore`）**：

```mermaid
sequenceDiagram
    participant Cron as 凌晨 02:15 定时任务
    participant Loop as AgentLoop + Sandbox
    participant Store as RolloutStore + SuspendedApprovalStore
    participant Phone as 主人手机 (08:30 起床)

    Cron->>Loop: 修复 Issue #42 并跑通 pytest
    Loop->>Loop: 触发高危动作 git push -> PrefixRule = ASK
    Loop->>Store: 1. 完整历史刷盘 Rollout JSONL
    Loop->>Store: 2. 生成 AsyncApprovalTicket (TTL=12h) 并原子落盘
    Note over Loop: 3. 优雅退出，释放全部内存与沙箱进程！
    Store-->>Phone: 推送待审批摘要（含 Diff 链接 + 命令 + 风险说明）
    Phone->>Store: 08:30 点击「批准 (apr_xxx)」
    Store->>Store: 校验状态为 pending 且未超 TTL，原子置为 approved
    Store->>Loop: 拉起新进程 -> RolloutStore.resume_messages() -> 执行批准命令并汇报完成！
```

来看 [`code/mini_harness/personal_cloud.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/personal_cloud.py) 中 `SuspendedApprovalStore` 的核心保障：
- **原子落盘持久化**：采用 `.json.tmp` 写完再 `replace` 的原子替换，即使宿主机半夜断电重启，重启后从磁盘重载（`SuspendedApprovalStore(store_path)`）审批单依然完好无损；
- **强一次性与 TTL 过期保护**：同一个 `ticket_id` 绝不允许被重复批准（防重放攻击）；超过 `ttl_sec`（如 12 小时）仍未处理的陈旧审批单自动标记 `expired` 拒收，避免三天前过时的环境指令被误点放行！

---

## 16.4 无人值守防刷爆护栏：`BudgetCircuitBreaker`

允许 Agent 在你睡觉时自主干活，最大的心理障碍就是：**“万一凌晨 2 点有个 Cron 触发了死循环，早上起来 API 账单欠费 300 美元怎么办？”**

第 2 章的 `max_steps` 只能管住单次 Turn，第 13 章的 `LoopGuard` 只能拦住重复报错——如果是一个每 15 分钟触发一次的坏 Webhook，每次正常跑 10 步花 1 美元，一晚上依然能烧掉 32 美元！

因此，私人云端 Agent 必须在最外层网关架设**基于滑动时间窗的硬性费用熔断器（`BudgetCircuitBreaker`）**：

```python
breaker = BudgetCircuitBreaker(
    hourly_limit_usd=2.0,     # 任意连续 1 小时封顶 2 美元
    daily_limit_usd=10.0,     # 任意连续 24 小时封顶 10 美元
    max_cron_runs_per_day=24, # 防止配置错误的分钟级 Cron 疯狂空转
)
ok, reason = breaker.check_allowed(source="cron", estimated_usd=0.5)
```

一旦触及任一红线，熔断器直接拒绝启动新的后台任务，并向你的手机发送一条低噪告警；直到你人工复核或滑动窗口自然重置后才恢复。有了这道确定性闸门，你才能真正睡得踏实。

---

## 16.5 零公网端口与数据主权：安全接入私人云端 Agent

**私人云端 Agent 的头号安全忌讳：千万不要把它的 HTTP / JSON-RPC 服务直接监听在 `0.0.0.0:8080` 裸奔到公网 IP 上！** 互联网扫描器平均不到 3 分钟就会扫到你的端口并开始爆破。

个人开发者最推荐的三层零信任私有部署防线：

1. **网络层——零公网端口暴露**：
   - 将 `HarnessServer` 严格绑定在 `127.0.0.1` 环回地址；
   - 手机、笔记本与家里的 Mac mini / VPS 通过 **Tailscale / WireGuard 私有组网**，或**零公网端口的端到端加密 P2P 隧道**互联；
   - 仅当确需接收 GitHub Webhook 时，通过只暴露单一 `/webhooks/github` 路径的反向代理（如 Cloudflare Tunnel / Caddy）转入，且强制经过 `verify_webhook_signature` 验签。
2. **凭据层——主机保险箱与最小范围注入**：
   - API Key、Git Token 存放在系统 Keychain / 加密 `.env`（权限 `0600`）中，仅由宿主机外层进程持有；
   - Agent 内部沙箱子进程（Bubblewrap / Seatbelt）**永远拿不到主人的 SSH 私钥和云厂商 Admin Key**；需要 `git push` 或提 PR 时，由沙箱外受控控制面使用作用域仅限单个仓库的 Fine-Grained Token 代为提交。
3. **数据主权层——单用户多项目隔离**：
   - 每个项目拥有独立的目录结构：`~/.personal-agent/projects/<name>/{workspace, rollouts/, memory.json, policy.toml}`；
   - 个人跨项目偏好（`user` 作用域记忆）与单项目知识（`project` 作用域记忆）严格分离，整套状态全是纯文本 JSONL / JSON / Markdown，用 `git` 或加密 `restic` / `syncthing` 几秒即可完成跨设备备份与迁移，永远不被任何厂商锁定！

---

## 16.6 单机部署蓝图：用一台 Mac mini 或 4C8G VPS 半小时跑起来

| 组件 | 推荐方案（Mac mini 自宅版） | 推荐方案（Linux 4C8G VPS 版） | 资源开销 |
| :--- | :--- | :--- | :--- |
| **进程托管与自启** | `launchd` (`~/Library/LaunchAgents/*.plist`) | `systemd` User Service (`Restart=on-failure`) | `< 50 MB` RAM |
| **执行沙箱** | macOS Seatbelt (`sandbox-exec`) + 默认断网 | Linux `bwrap` (Bubblewrap) / Rootless Docker | 近乎零启动延迟 |
| **远程访问** | Tailscale / 零端口加密隧道（无需公网 IP） | Tailscale / Caddy + 仅开放单一验签 Webhook | 0 裸奔端口 |
| **存储与回溯** | 本地 SSD（JSONL Rollout + JSON Memory + SQLite） | 本地盘 + 每日加密快照至对象存储 | 极低（GB 级可用数年） |
| **定时唤醒** | 守护进程内建 Cron 调度器 + `BudgetCircuitBreaker` | 同左 | 无人值守可控预算 |

```ini
# /etc/systemd/system/personal-harness.service（精简生产模板）
[Unit]
Description=Personal Cloud Agent Harness Daemon
After=network-online.target

[Service]
Type=simple
User=agent
WorkingDirectory=/srv/personal-harness
Environment=PYTHONUNBUFFERED=1
ExecStart=/srv/personal-harness/.venv/bin/python -m mini_harness.server
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/srv/personal-harness/state /srv/personal-harness/workspaces

[Install]
WantedBy=multi-user.target
```

注意这份 `systemd` 单元自带的两行加固指令：`NoNewPrivileges=true` 与 `ProtectSystem=strict`——即使在应用层沙箱之外，操作系统服务管理器也再套了一层只读系统保护！

---

## 16.7 反模式与排坑清单

1. **把私人云端 Agent 的管理面板直接公网裸奔 + 弱密码**：等于把一台带终端权限的服务器钥匙挂在广场公告栏上。必须坚持“绑定 `127.0.0.1` + 私有隧道接入”。
2. **给夜间 Cron 巡检任务直接开“全自动免审批写生产/推主分支”**：无人值守任务只允许在隔离分支写代码、跑测试、提 Draft PR 或挂起审批单；**任何影响主分支或线上环境的动作必须走 `SuspendedApprovalStore` 远程确认**。
3. **没有配置 `BudgetCircuitBreaker` 就上线定时任务**：一条配错的 Webhook 循环或死循环 Cron 足以在一夜之间刷爆个人信用卡。预算熔断器必须是私人云端上线前的硬前置条件。
4. **把所有个人仓库塞进同一个工作目录和同一份 `memory.json`**：很快就会把公司业务代码规范和个人开源项目习惯搅成一锅粥。坚持按 `project` 维度隔离工作区、策略与项目记忆。

### 本章动手实验：完整重演一次“凌晨 2 点挂起 → 早上 8:30 手机放行”
1. 运行 `PYTHONPATH=code pytest code/tests/test_part5_prod.py -k test_personal_cloud -v`，逐行对照测试验证四道核心机制：
   - 恒定时间 `HMAC-SHA256` Webhook 验签拦截伪造请求；
   - `TriggerDeduplicator` 挡住重复投递的 `gh-42` 事件；
   - `BudgetCircuitBreaker` 在连续花费逼近小时上限时强硬阻断夜间 Cron；
   - `SuspendedApprovalStore` 在进程重启 6 小时后从磁盘重载审批单，手机批准一次即放行，二次重放立刻报 `already resolved`，过期工单立刻报 `expired`！
2. 实战挑战：结合第 15 章的 `HarnessServer` 与本章的 `SuspendedApprovalStore`，在家里常开的电脑或一台 5 美元 VPS 上部署一个只监听 `127.0.0.1` 的私人守护进程，配合 Tailscale 或零公网端口隧道，在手机上给自己的测试仓库远程派发第一个夜间修 Bug 任务！

---

## 全书终章结语：造完“大脑”、“躯干”与“7×24 私人云端分身”之后

走到第 16 章终点，你已经完整穿越了现代 AI 系统工程的两座高峰：

- 在姊妹篇 [《从 0 到 1 构建大语言模型》](https://bigjar.github.io/build-llm-from-scratch/) 里，我们用纯 PyTorch 从零炼出了能预测与推理的**大脑**；
- 在这本《从 0 到 1 构建 Agent Harness》里，我们用零框架纯 Python 从 100 行事件循环起步，一层层亲手造出了 **Prompt Cache 引擎、ACI 工具系统、事务性 `apply-patch`、Shell/PTY 引擎、分层上下文与两级压缩、抗投毒长期记忆、OS 纵深沙箱、MCP/Skills/Hooks 生态、带任务图租约与守望器的多智能体协同、确定性 Record/Replay 调试、Evals/RLVR 数据飞轮、多端 JSON-RPC 服务端，直到最后这台完全归你所有的 7×24 私人云端 Agent**。

模型权重还会不断迭代，但你亲手掌握的这套**确定性边界、前缀缓存经济学、纵深安全隔离、协同原语与数据驱动评测**，将成为未来十年驾驭任意前沿智能体最稳固的工程底座。

继续查阅全书案头速查手册：
- [附录 A：Agent Harness 排坑与反模式手册](../appendix/appendix_a_pitfalls.md)
- [附录 B：主流工业级 Harness 架构对比矩阵](../appendix/appendix_b_architecture_matrix.md)
