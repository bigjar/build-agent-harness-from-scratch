# 第 11 章：可扩展体系——MCP 真实协议、Skills、Hooks 与插件化

> **本章配套源码**：[code/mini_harness/extensions.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/extensions.py) · [code/tests/test_part4_safety.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part4_safety.py)

---

## 引子：一口气接上 5 个 MCP Server 后，为什么 Agent 还没张嘴就先烧了 35,000 Token？

某团队搭好了自己的 Coding Harness，觉得大功告成，于是兴冲冲地给它一口气挂上了公司里 5 个现成的 MCP Server：
- GitHub MCP（28 个工具）
- Jira MCP（22 个工具）
- PostgreSQL MCP（15 个工具）
- Kubernetes 日志 MCP（18 个工具）
- Slack MCP（12 个工具）

加起来整整 **95 个工具**。上线第一天，三个惨剧手拉手找上门来：

1. **冷启动天价“入场费”**：每个工具的 JSON Schema 平均 350 Token，95 个工具还没等用户敲下“你好”，就已经先吃掉了 **33,250 Token** 的静态窗口；
2. **工具选择患上“脸盲症”**：列表里同时躺着 `github_search_issues`、`jira_search_issues`、`search_code`、`search_logs`、`slack_search_messages`……模型在海量近义词里反复抓错工具，准确率断崖下跌；
3. **把本该写死的安全红线写进了提示词**：团队既想让 Agent 查线上日志，又怕它读 `.env` 密钥或把明文 Token 打出来，于是在 System Prompt 里写了 400 行“严禁读取 `.env`、输出前请自行打码”——结果第 14 步模型一兴奋，顺手把 `.env` 里的数据库密码原样贴了出来！

这次惨痛踩坑，揭开了现代 Agent 扩展体系最底层的架构真相：

> **不是所有能力都该塞进 MCP 工具，不是所有 SOP 都该常驻 System Prompt，更不是所有安全与格式约束都该交给大模型靠运气遵守！**

一个成熟的 Harness 扩展体系，必须由**三个完全正交的原语**各司其职——**MCP（连接外部世界）+ Skills（按需加载专业 SOP）+ Hooks（100% 确定性拦截器）**。

---

## 11.1 三大扩展原语的正交分工：别再拿锤子拧螺丝

```mermaid
flowchart LR
    subgraph MCP["🔌 MCP (Model Context Protocol)"]
        M1["职责：连接外部系统与数据<br/>GitHub / Jira / DB / Chrome / K8s"]
        M2["形态：JSON-RPC 2.0 跨进程协议<br/>(STDIO / Streamable HTTP)"]
    end
    subgraph Skills["📘 Skills (渐进式知识包)"]
        S1["职责：教模型在特定场景怎么干得像专家<br/>发版检查 / 性能诊断 / 数据库迁移"]
        S2["形态：轻量索引常驻 + SKILL.md 按需加载"]
    end
    subgraph Hooks["🛡️ Hooks (确定性生命周期拦截)"]
        H1["职责：绝不能违背的硬不变量<br/>禁读 .env / 密钥脱敏 / 改后自动 Lint"]
        H2["形态：Pre/Post 确定性代码，100% 强制执行"]
    end
```

遇到任何新需求，直接查下面这张“3 秒选型表”：

| 你想扩展的需求 | 选哪一个？ | 决定性理由 |
| :--- | :--- | :--- |
| 查公司监控日志、操作浏览器 DOM、建 Jira 单 | **MCP** | 需要跨语言、跨进程对接外部 API、鉴权与有状态资源 |
| 教 Agent 怎么按团队标准写 Migration、怎么排查网页 LCP 慢 | **Skill** | 本质是领域流程知识，只在触发相关场景时加载正文，平时只占 20 Token 索引 |
| 禁止读 `.env`、把输出里的 `sk-...` 自动打码、改完 `.py` 强制跑 `ruff` | **Hook** | **确定性硬约束绝不交给模型碰运气！** 必须由 Harness 引擎代码 100% 强制拦截 |

---

## 11.2 撕开 MCP 的真实线缆：JSON-RPC 2.0 握手与工具调用全流程

很多人只听过“MCP 是 AI 界的 USB-C 接口”，却没见过线缆里真实飞过的字节。其实 MCP 的核心极其朴素——就是基于 **STDIO（标准输入/输出行分隔 JSON）** 或 **Streamable HTTP** 的标准 **JSON-RPC 2.0** 三步握手！

看看 [`code/mini_harness/extensions.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/extensions.py) 中 `InMemoryMCPServer.handle_jsonrpc_line()` 真实处理的完整三幕剧报文：

```json
// 第 1 幕：能力协商（initialize）
--> {"jsonrpc":"2.0","id":1,"method":"initialize"}
<-- {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","serverInfo":{"name":"github","version":"0.1.0"},"capabilities":{"tools":{}}}}

// 第 2 幕：动态发现工具清单（tools/list）
--> {"jsonrpc":"2.0","id":2,"method":"tools/list"}
<-- {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"list_issues","description":"List open GitHub issues","inputSchema":{"type":"object","properties":{"repo":{"type":"string"}}}}]}}

// 第 3 幕：执行具体调用（tools/call）
--> {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"list_issues","arguments":{"repo":"demo"}}}
<-- {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"issues for demo"}],"isError":false}}
```

把客户端和外部 MCP Server 用这套标准 JSON-RPC 线缆一接，不管后端服务是用 Go、Rust、Node.js 还是 Python 写的，Harness 都用完全同一套桥接器即插即用！

---

## 11.3 驯服 95 个 MCP 工具的秘诀：`LazyToolIndex` 与固定元调用器

接上 5 个 MCP Server 拿到 95 个工具后，怎么避免引子里“还没干活先烧 33,250 Token”的惨剧？

[`code/mini_harness/extensions.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/extensions.py) 给出了两步走方案：

1. **命名空间隔离**：所有外部 MCP 工具自动冠名 `mcp__<server>__<tool>`（如 `mcp__github__list_issues`），防止不同 Server 都叫 `search` 时撞车；
2. **延迟索引与按需激活（`LazyToolIndex`）**：启动时这 95 个工具**全部沉睡在 `LazyToolIndex` 里**，发给模型的活跃工具表里只多出一个轻量元工具 `search_tools(keyword)`。等用户真的问“查一下 GitHub 上未关闭的 Issue”，模型调用 `search_tools("issues")` 命中 `mcp__github__list_issues`，再只把这 **1 个** 工具激活进 `ToolRegistry`！**首轮工具 Schema 开销直降 95%+！**

!!! tip "进阶绝招：固定元调用器模式（100% 零损耗保护 KV Cache）"
    如果你像第 3 章那样对 Prompt Cache 命中率有极致洁癖，连“中途往 `tools` 数组里动态激活 1 个新工具导致前缀变动”都不想忍受——生产级 Harness 还有终极一招：**固定元调用器（Fixed Meta-Invoker）**！
    活跃工具数组从头到尾永远锁死两个不变的静态元工具：`search_mcp_tools(query)` 和 `call_mcp_tool(server, tool_name, arguments)`；外部工具的详细 Schema 作为普通 `ToolResult` 文本在需要时注入对话尾部！这样**前缀工具数组从第 1 步到第 50 步 1 个字节都不会变，KV Cache 100% 满血命中！**

---

## 11.4 渐进式专家说明书：`SkillRegistry`

Skill 把第 7 章的渐进式披露发挥到了极致：
- **常驻目录（`catalog_prompt()`）**：装了 25 个专项 Skill，静态前缀里也只占 25 行简短清单（每条 ~20 Token，合计仅 500 Token）：
  ```text
  Available skills (call load_skill(name) only when relevant):
  - db-migration: Zero-downtime PostgreSQL schema migration checklist.
  - release-check: Verify changelog and version tags before tagging a release.
  ```
- **按需展开（`load("release-check")`）**：只有当用户说“帮我准备今天发版”，模型才把 1,500 字的完整发版核对清单、回滚脚本与雷区警告加载进当前上下文——**平时隐身零负担，用时秒变资深专家！**

---

## 11.5 确定性铁闸：`HookManager`（Pre-Tool 与 Post-Tool 拦截）

最后请出最能让安全与质量负责人安心睡觉的组件——[`code/mini_harness/extensions.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/extensions.py) 中的 `HookManager`：

- **`PreToolHook(call) -> HookDecision`（入口铁闸）**：
  - **硬阻断**：只要 `call.arguments.get("path") == ".env"`，无论模型怎么花言巧语，100% 返回 `allow=False, reason="blocked .env access"`；
  - **透明改写参数**：例如拦截所有 `pytest` 调用自动注入 `--maxfail=3 -q`，防止跑挂 500 个用例浪费时间。
- **`PostToolHook(call, result) -> ToolResult`（出口清洗与自动联检）**：
  - **强制密钥脱敏**：正则扫出 `SECRET_TOKEN`、`sk-...`、`ghp_...`、`AKIA...` 一律替换为 `[REDACTED]`，把敏感凭据死死挡在 LLM 上下文和云端日志门外；
  - **零轮次自动 Lint 反馈**：检测到 `apply_patch` 修改了 `.py` 或 `.ts` 文件后，Post-Hook 在 50ms 内顺手跑一遍 `ruff check` / `tsc --noEmit`，把诊断结果直接附在 `apply_patch` 的返回文本末尾——**模型省掉一整轮“再调一次 shell 查语法”的 LLM 往返！**

---

## 11.6 插件化打包与配置分层信任红线

当团队想把一套领域能力（例如“前端性能排障包” = Chrome DevTools MCP + LCP 诊断 Skill + 禁访生产域名的 Hook）一键分发给全员时，就形成了 **Plugin（插件包）**。配置合并严格遵循由低到高的覆盖金字塔：

```text
内置默认值 < 用户全局 (~/.mini-harness/config.toml) < 仓库级 (.mini-harness/config.toml) < CLI 临时参数
```

但这里有一条绝对不能妥协的**安全信任红线**：当你刚 `git clone` 了一个陌生的第三方开源仓库时，它自带的 `.mini-harness/` 配置文件属于**不可信输入**——在主人显式点击信任该工作区之前，Harness **绝不能自动加载仓库自带的任意可执行 Hook 或 MCP Server 命令**，否则 `git clone` 后打开 Agent 就会变成远程代码执行漏洞（RCE）！

---

## 11.7 反模式与本章动手实验

### 三大扩展层反模式
1. **把应该写成 Pre/Post Hook 的红线规则写进 System Prompt**：任何“绝不能泄露/绝不能读取/必须格式化”的确定性需求，写进 Prompt 只有 95% 遵守率，写成 Hook 是 100%。
2. **让 80 个外部 MCP 工具在冷启动时全量注入 `tools` 数组**：既烧光首轮预算，又严重拉低模型的工具选择精度。
3. **对外部 MCP 工具的返回值不做第 4 章截断和第 10 章注入扫描**：很多线上上下文雪崩和间接提示词注入，恰恰是从第三方 MCP Server 的巨型返回体钻进来的！

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part4_safety.py -k test_skills -v`，逐行查看 MCP JSON-RPC 2.0 三步握手（`initialize` → `tools/list` → `tools/call`）、`LazyToolIndex` 按需激活、`PreToolHook` 拦 `.env` 和 `PostToolHook` 自动脱敏 `[REDACTED]` 的完整跑通；
2. 动手改造：给 `HookManager` 写一个真实的 `PostToolHook`——只要检测到 `apply_patch` 修改了 `.py` 文件，就用 Python 标准库 `compile(source, path, "exec")` 做一次毫秒级语法检查，如果改出了 `SyntaxError`，立刻把报错行号附加到 `ToolResult.output` 里喂回模型！

单兵作战能力已经武装到牙齿。可当需求膨胀到“同时重构 API Schema、后端服务、前端客户端并交叉审查”时，单个上下文窗口与单线程执行终究会碰到瓶颈——下一章，我们进入 **第 12 章：多智能体协同**！
