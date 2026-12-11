# 第 11 章：可扩展体系——MCP、Skills、Hooks 与插件化

> **本章配套源码**：[code/mini_harness/extensions.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/extensions.py) · [code/tests/test_part4_safety.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part4_safety.py)

---

## 引子：接入 5 个 MCP Server 后，为什么 Agent 还没干活就先烧掉了 35,000 Token？

某研发团队搭好了自己的 Coding Harness，大家兴奋地一口气接上了 5 个公司内部 MCP Server：GitHub（28 个工具）、Jira（22 个工具）、PostgreSQL（15 个工具）、Kubernetes 观测（18 个工具）、Slack（12 个工具）——总计 **95 个工具**。

把这 95 个工具的 JSON Schema 全量塞进 `tools` 参数发给模型后，三个灾难立刻同时爆发：

1. **冷启动上下文爆炸**：每个工具 Schema 平均占 350 Token，95 个工具还没等用户打出一个字，就已经吃掉了 **33,250 Token**；
2. **工具选择准确率暴跌**：工具列表里同时出现 `github_search_issues`、`jira_search_issues`、`search_code`、`search_logs`……模型在海量相似描述里反复选错工具；
3. **把该写死的安全和格式逻辑也塞进了 Prompt**：团队为了防止 Agent 读 `.env` 密钥、为了要求每次改完代码自动跑 `ruff format`，在 System Prompt 里写了 400 行规矩，结果模型跑到第 15 步照样忘得一干二净。

这个真实踩坑揭示了现代 Agent 扩展架构里最核心的设计清醒：**不是什么东西都该做成 Tool/MCP，也不是什么规范都该塞进 System Prompt。** 一个成熟的 Harness 扩展体系，必须由三个正交原语各司其职——**MCP（能力连接）、Skills（流程知识）与 Hooks（确定性拦截）**。

---

## 11.1 三大扩展原语的正交分工

```mermaid
flowchart LR
    subgraph MCP["🔌 MCP（Model Context Protocol）"]
        M1["解决：连接外部世界的能力与数据<br/>GitHub / DB / K8s / Figma"]
        M2["执行方：外部进程/服务（Tool Call）"]
    end
    subgraph Skills["📘 Skills（渐进式流程知识）"]
        S1["解决：特定场景怎么做才专业<br/>发版核对 / 数据库迁移 / 性能排障"]
        S2["执行方：按需注入 LLM 上下文（SKILL.md）"]
    end
    subgraph Hooks["🛡️ Hooks（确定性生命周期拦截）"]
        H1["解决：绝对不能违背的硬约束<br/>禁读 .env / 输出脱敏 / 改后自动 Lint"]
        H2["执行方：Harness 确定性代码（100% 触发）"]
    end
```

用一张决策表彻底厘清“遇到一个新需求，到底该做成哪一种？”：

| 你想扩展什么？ | 应该用哪一种？ | 为什么？ |
| :--- | :--- | :--- |
| 让 Agent 能查公司 VictoriaLogs、建 Jira 单、操作浏览器 | **MCP** | 需要跨进程/跨语言接入外部 API 与鉴权，用标准协议解耦 |
| 教 Agent 按团队规范做发版检查、写数据库 Migration、排查 LCP 性能 | **Skill** | 本质是领域 SOP 与操作经验，只需在相关任务出现时按需加载说明书，不该常驻占用 Token |
| 禁止读取 `.env`、自动给工具输出里的密钥打码、每次编辑后强制跑格式化 | **Hook** | **确定性不变量绝不能交给模型概率碰运气！** 必须由 Harness 在工具调用前后 100% 强制执行 |

---

## 11.2 治理工具爆炸：`InMemoryMCPServer` + `LazyToolIndex`

如果确实需要挂接 50+ 个外部 MCP 工具，怎么既能随时用到、又不把 30,000 Token 塞进首轮前缀？

答案是把第 7 章的**渐进式披露**思想贯彻到工具层——**延迟加载工具索引（Lazy Tool Loading）**！

在 [`code/mini_harness/extensions.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/extensions.py) 中，我们实现了两步走架构：

1. **命名空间隔离**：连接多个 MCP Server 时，自动将工具重命名为 `mcp__<server>__<tool>`（例如 `mcp__github__list_issues`），彻底杜绝不同服务器同名工具冲突；
2. **搜索后按需激活（`LazyToolIndex`）**：启动时，所有外部 MCP 工具**不直接注册进发给模型的活跃 `ToolRegistry`**，而是先登记在 `LazyToolIndex` 中；主循环只暴露一个极小的元工具 `search_tools(keyword)`。当模型真的需要查 GitHub Issue 时，搜一下 `"issues"`，仅把命中的 1–2 个工具 Schema 激活进 `ToolRegistry`！

```python
hits = lazy.search("issues")          # -> ["mcp__github__list_issues"]
lazy.activate(hits, registry)         # 按需激活，首轮上下文节省 95%+ 工具 Schema Token！
```

!!! tip "对 KV Cache 的细节保护：固定元调用器模式"
    如果你非常在意激活动态工具导致前缀变化，生产级 Harness 还有一种更巧妙的做法——**“固定元调用器模式（Fixed Meta-Invoker）”**：活跃工具列表里永远只放 `search_mcp_tools` 和 `call_mcp_tool(server, tool_name, arguments)` 两个不变的静态工具，完整 Schema 通过 `read_file` 或 `search_mcp_tools` 作为普通工具返回放进对话尾部！这样**前缀工具列表从头到尾 1 字节都不变，KV Cache 命中率 100% 零损耗**。

---

## 11.3 渐进式知识包：`SkillRegistry`

Skill 的精髓在于**极轻的常驻索引 + 极厚的按需正文**：

- **常驻索引（`catalog_prompt()`）**：每个 Skill 在静态前缀里只占一行、约 20 Token（`- release-check: Verify changelog and version tags before tagging a release.`）；即使装了 30 个 Skill，总开销也不过 600 Token；
- **按需正文（`load(name)`）**：只有当用户任务确实触发了该场景，Agent 才调用 `load_skill("release-check")` 把完整的排查步骤、脚本命令、注意事项和反例清单拉进当前上下文。

这样一来，你可以放心地为团队沉淀几十份极其详尽的 SOP（甚至上千行），而不会对日常简单问答造成丝毫干扰或 Token 浪费。

---

## 11.4 确定性生命周期拦截器：`HookManager`

再来看 [`code/mini_harness/extensions.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/extensions.py) 中最具工程威力的组件——`HookManager`，它在每次工具执行的入口和出口各架起一道确定性关卡：

- **`PreToolHook(call) -> HookDecision`**：在工具真正执行前拦截，可以：
  - **直接阻断（`allow=False`）**：例如任何试图读取 `.env`、`id_rsa` 或改写生产配置文件的调用，不等模型“自觉”，100% 拦截并返回明确原因；
  - **透明改写参数（`modified_args`）**：例如自动给测试命令补齐 `--maxfail=3` 或强制追加工作区路径前缀。
- **`PostToolHook(call, result) -> ToolResult`**：在工具执行完、结果喂回模型前拦截，可以：
  - **强制密钥脱敏（Redaction）**：正则扫出 `SECRET_TOKEN` / `sk-...` / `ghp_...` 替换为 `[REDACTED]`，防止敏感凭证进入 LLM 上下文和云端日志；
  - **自动后置校验**：例如检测到 `apply_patch` 修改了 `.py` 文件后，自动附带一行 `ruff check` 诊断结果直接拼在 `ToolResult` 末尾，让模型省掉一整轮显式检查！

在 [`code/tests/test_part4_safety.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part4_safety.py) 的 `test_skills_hooks_mcp_and_lazy_tool_loading` 中，我们一次性验证了 Skill 按需加载、Pre-Hook 拦截 `.env`、Post-Hook 脱敏 `SECRET_TOKEN` 以及 MCP 工具懒加载激活的完整闭环。

---

## 11.5 插件化打包与配置分层

当你的 Harness 团队开始把 MCP Server + Skills + Hooks + Rules 打包成可复用的业务能力包（Plugin，例如一套“前端性能调优插件”同时包含 Chrome DevTools MCP + LCP 诊断 Skill + 禁访生产域名的 Hook）时，配置加载必须遵循清晰、可预测的优先级金字塔（从低到高覆盖）：

1. **内置默认配置（Built-in Defaults）**
2. **用户全局配置（`~/.mini-harness/config.toml`）**
3. **项目工作区配置（`<repo>/.mini-harness/config.toml`）**
4. **单次运行 CLI 参数 / 环境变量（最高优先级）**

同时务必遵守**安全覆盖红线**：项目仓库自带的不可信配置（如刚克隆的第三方开源项目里的 `.mini-harness/`），绝不能在未经用户信任确认前自动注册任意可执行 Hook 或提权放行规则！

---

## 11.6 工业级对照：主流 Harness 的扩展哲学

- **OpenAI Codex (`codex-rs/codex-mcp` & `config`)**：深度支持 STDIO / HTTP MCP Server 挂载、TOML 分层配置（带 JSON Schema 校验）与 `AGENTS.md` / Skills 渐进式加载，强调按目录作用域精准生效。
- **Claude Code / Antigravity Plugin System**：将 **MCP（外部工具）+ Skills（按需知识）+ Hooks（Pre/Post 拦截）+ Subagent 模板** 打包为统一的 Plugin 单元，支持懒加载 MCP Schema（通过固定 `call_mcp_tool` 保持静态前缀缓存稳定），做到“装几十个插件也不拖慢主循环”。

---

## 11.7 反模式与排坑清单

1. **把应该写成 Pre/Post Hook 的安全规则写进 System Prompt**：比如写“请不要读取 `.env` 文件，也不要在输出里打印密码”。任何涉及合规与密钥的红线，必须用 Hook 确定性兜底。
2. **把一份 3,000 字的发布 SOP 直接贴进仓库根 `AGENTS.md`**：每次改一行注释都要跟着烧 3,000 字无关文档。把高频全局规则留在 `AGENTS.md`（控制在 100 行内），把低频专项流程拆成独立 Skill 按需加载。
3. **允许未知来源 MCP 返回未经截断的巨型 JSON**：外部 MCP 是上下文爆炸的重灾区，所有 MCP 工具返回同样必须经过第 4 章的 ACI 截断与第 10 章的注入扫描。

现在，单个 Agent 已经拥有了强大的核心循环、精准工具、上下文压缩、OS 沙箱与无限扩展能力。但当任务变成“同时调研 4 个微服务仓库并重构跨模块接口”时，单个上下文窗口终究会成为瓶颈——下一章，我们进入 **多智能体编排：Subagent、Worktree 隔离与协同边界**。
