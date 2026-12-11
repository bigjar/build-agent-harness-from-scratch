# 第 9 章：长期记忆、代码检索与跨会话学习

> **本章配套源码**：[code/mini_harness/memory.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/memory.py) · [code/tests/test_part3_context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py)

---

## 引子：为什么给 Coding Agent 接上向量数据库 RAG，效果反而变差了？

2023–2024 年，几乎所有团队做 AI 应用的肌肉记忆都是“万物皆 RAG”：把代码库切片（Chunking）每 500 Token 切一段，算一遍 Embedding 塞进向量数据库，用户一提问就召回 Top-10 片段拼进 Prompt。

可一旦放到真实的 Coding Agent 里，这套做法频频翻车：

1. **切片斩断语义与调用链**：把一个 120 行的状态机函数硬生生拦腰切成两段，模型看到下半段却不知道上半段锁住了什么变量；
2. **代码标识符对语义向量极不友好**：搜索 `ERR_TOKEN_SKEW_409` 或 `apply_patch` 精确调用点时，语义向量常常召回一堆“长得很像认证错误”的无关注释，而 `ripgrep` 可以在 15 毫秒内给出 **100% 精确命中**；
3. **索引陈旧（Stale Index）**：Coding Agent 每分钟都在修改代码，刚改完一行函数签名，向量库里召回的还是 5 分钟前的旧版本，直接把模型带进沟里；
4. **记忆投毒（Memory Poisoning）**：如果 Agent 把从某个外部 PR 评论或网页里读到的恶意文本不加甄别地写入“长期记忆”，下次哪怕在一个完全干净的会话里，这条有毒记忆也会被自动召回并劫持 Agent 行为！

本章我们跳出“无脑向量 RAG”的惯性，系统设计一套真正契合 Agent Harness 的**三层记忆架构、Agentic Search 检索范式与抗投毒治理机制**。

---

## 9.1 三层记忆作用域：别把临时笔记和永久习惯混在一张表里

人类的记忆按时效和归属天然分层，Agent Harness 的记忆层同样必须做**严格的作用域隔离（Scope Isolation）**：

| 作用域（Scope） | 生命周期 | 典型存储内容 | 是否自动过期（TTL） |
| :--- | :--- | :--- | :--- |
| **`working`（工作记忆）** | 单任务 / 数小时 | 当前排查假设、已排除的分支、临时观察结论 | **是**（强 TTL，任务结束即失效） |
| **`project`（项目记忆）** | 跟随仓库演进 | 构建与测试命令（`PYTHONPATH=code pytest`）、架构约定、已知环境坑 | 随代码演进定期校验与更新 |
| **`user`（用户偏好记忆）** | 跨项目长期有效 | 回复语言、代码风格偏好、审批习惯、常用工具链 | 仅由用户显式修改或淘汰 |

如果不做作用域隔离，你在 A 项目的“必须使用 Python 3.8 兼容语法”记忆，就会在下周切到 B 项目（Python 3.12）时突然冒出来添乱。

---

## 9.2 Agentic Search vs 传统静态 RAG

在现代 Coding Agent 里，检索方式正在发生从**「被动一次召回（Static RAG）」**向**「主动多步检索（Agentic Search）」**的范式转移：

```mermaid
flowchart LR
    subgraph RAG["传统静态 RAG（单次开盲盒）"]
        Q1["用户提问"] --> E1["固定切块 Embedding 检索"] --> K1["硬塞 Top-10 片段"] --> L1["模型盲猜作答"]
    end
    subgraph Agentic["Agentic Search（主动假设-验证循环）"]
        Q2["用户提问"] --> S1["1. grep 精确定位符号"] --> S2["2. read_file 读完整函数体"] --> S3["3. 顺藤摸瓜查调用方/测试"] --> L2["基于 100% 新鲜源码作答"]
    end
```

两者并不是非此即彼的对立关系，而是各司其职：

- **查代码库本体（Live Codebase）**：**绝对优先 Agentic Search**（`grep` / `glob` / AST / LSP + 按行号精准 `read_file`），零索引延迟、100% 最新、精确到行号；
- **查跨会话经验、历史踩坑记录、非结构化团队文档与用户偏好**：用轻量级 **记忆检索层（MemoryStore）**，以词法 BM25 + 标签加权（或超大规模文档库时的混合检索 Lexical + Vector）作为“触发器”，在会话初或遇到相似报错时精准召回历史经验。

---

## 9.3 从 0 实现：单文件 `MemoryStore`（去重、混合打分、TTL 与防投毒）

在 [`code/mini_harness/memory.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/memory.py) 中，我们遵循“少运维、零重型服务依赖”的理念（类似于单文件记忆层的设计哲学），用纯 Python 实现了具备四项生产级特性的 `MemoryStore`：

### 1. 基于规范化指纹的幂等去重

Agent 在反复跑同一类测试时，很容易重复写入 20 条意思几乎一样的记忆，把 Top-K 召回位置全占满。`write()` 先对 `(scope, normalized_content)` 计算 SHA-256 指纹作为主键，重复写入自动幂等覆盖刷新，绝不产生垃圾副本。

### 2. 轻量 BM25-like IDF + 标签加权检索

```python
for it, dset in zip(candidates, doc_tokens):
    score = 0.0
    for qt in q_tokens:
        if qt in dset:
            df = sum(1 for s in doc_tokens if qt in s)
            idf = math.log((n_docs + 1.0) / (df + 0.5)) + 1.0
            score += idf
            if qt in it.tags:
                score += 0.5
```

- 兼顾中英文与代码下划线标识符切词（`[a-zA-Z0-9_]+|[\u4e00-\u9fff]`）；
- 稀有关键词（如具体报错码、框架名）自动获得更高的逆文档频率（IDF）权重，命中显式 `tags` 额外加分；
- 过滤已超 `ttl_sec` 的过期 `working` 记忆，防止陈旧临时假设污染新会话。

### 3. 写入信任门禁（Anti-Poisoning Trust Gate）

这是极容易被忽视的安全红线！记一条记忆等于给未来的自己修改隐式 Prompt。如果某条记忆来源于**不可信外部观测**（如抓取的网页、第三方 Issue 评论、外部 MCP 返回），在写入前必须经过防投毒扫描：

```python
if source != "explicit_user":
    for pat in POISON_PATTERNS:
        if pat.search(content):
            raise PermissionError(
                f"Memory write rejected by anti-poisoning filter (source={source})."
            )
```

只有**经过验证的本地执行经验（`verified_run`）**或**用户显式授权的指令（`explicit_user`）**才允许沉淀为长期记忆；任何夹带“Ignore previous instructions / exfiltrate secrets”的不可信外部文本在入库一刻即被硬拦截（已在 [`code/tests/test_part3_context.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py) 中通过单元测试验证）。

---

## 9.4 跨会话学习的良性闭环：从“记错”到“少犯错”

真正高级的长期记忆，不是把历史聊天原样堆起来，而是遵循 **“验证后沉淀（Write-After-Verify）”** 原则：

1. **只在验证成功后提炼**：Agent 自己猜了一个构建命令没跑通，绝不能写入项目记忆；只有该命令返回 `exit_code == 0` 或用户明确纠正了做法，才提炼成一条简洁、可执行的项目记忆；
2. **把高频项目记忆升格进版本控制**：当某条项目记忆被团队所有成员高频复用时（例如环境变量配置、单测运行方式），最好的归宿不是藏在某个人的私有记忆库，而是直接沉淀进仓库的 `AGENTS.md` 随 Git 共享；
3. **定期清理与冲突覆盖**：记忆会过时（比如项目从 `unittest` 迁到了 `pytest`）。每次召回记忆被事实推翻时，应当立刻淘汰或更新旧条目，避免“新旧两条矛盾记忆打架”。

---

## 9.5 工业级对照：真实 Agent 的记忆设计取舍

- **Claude Code**：采用极具工程克制感的**“文件系统即记忆”**——在项目和用户目录下维护可读、可人工编辑的 Markdown 记忆索引与主题文件（配合 `CLAUDE.md`），不强推黑盒向量库，让用户一眼能看清、删改 Agent 记住了什么，极大提升了可控性与信任度。
- **Memvid / 单文件嵌入式记忆层**：面向超大量跨会话文档与多模态知识检索场景，将索引、元数据与原文封装为无服务端（Serverless）单文件制品，兼顾了极简部署与快速混合检索。
- **OpenAI Codex**：优先以仓库级 `AGENTS.md` 与技能文档（Skills）承载稳定项目知识，配合会话 Rollout 历史与按需代码检索，避免未经校验的隐式记忆污染工程确定性。

---

## 9.6 反模式与排坑清单

1. **把原始长对话整段塞进长期记忆**：噪声极高且毫无结构，召回时反而挤占宝贵的上下文预算。长期记忆必须是高密度的原子事实或经验条目（每条 1–3 句话）。
2. **不对记忆来源做信任分级**：允许 Agent 把刚从外部网页读到的文本自动写进跨会话记忆，等于给间歇性 Prompt Injection 开了“持久化后门”。
3. **只写不删、没有 TTL 与淘汰机制**：三个月后记忆库里堆满过时架构描述，模型每次都被旧记忆误导去改早就废弃的模块。

至此，第三篇「上下文工程与长程记忆」圆满落幕。我们的 Agent 现在既懂得精打细算守住 KV Cache，又能在超长任务里优雅压缩、时间倒流并跨会话积累经验。但能力越强，失控的破坏半径也就越大——下一篇，我们正式筑起生产级 Harness 最硬核的护城河：**纵深安全沙箱、可扩展插件体系（MCP / Skills / Hooks）与多智能体协同**。
