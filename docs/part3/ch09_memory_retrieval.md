# 第 9 章：长期记忆、Agentic Search 与跨会话学习

> **本章配套源码**：[code/mini_harness/memory.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/memory.py) · [code/tests/test_part3_context.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part3_context.py)

---

## 引子：给 Coding Agent 接上昂贵的向量数据库 RAG，为什么效果反而暴跌了？

2023–2024 年，做 AI 应用有一句几乎没人敢质疑的政治正确：**“万物皆可向量 RAG！”** 于是某团队花了一个月给自己的 Coding Agent 搭了全套向量检索流水线：把整个代码库每 500 Token 切一块、调 Embedding 接口向量化、塞进分布式向量库，每次用户提问先召回 Top-10 片段拼进 Prompt。

结果上线一对比，接了向量 RAG 的版本居然**打不过只挂着 `ripgrep` + `read_file` 的素颜版本**！扒开失败案例，四大硬伤触目惊心：

1. **拦腰斩断上下文**：一个 140 行的分布式锁状态机被硬切成 3 块，向量库只召回了中间第 2 块，模型看到了解锁却没看到加锁条件，直接改出了死锁；
2. **代码标识符让语义向量彻底抓瞎**：你想查报错码 `ERR_JWT_CLOCK_SKEW_409` 或函数 `seek_sequence` 的全部调用点，语义向量热情地给你召回了一堆“看起来像时间同步讨论”的注释文档，而 `ripgrep` 用 **12 毫秒** 就给出了 100% 精确的 4 个调用行号；
3. **索引陈旧导致“刻舟求剑”**：Coding Agent 每两分钟就在改代码，刚把函数签名改完，向量库里还没来得及增量重算，下一轮召回的还是 5 分钟前的旧代码，直接把模型自己绕晕；
4. **最致命的暗箭——记忆投毒（Memory Poisoning）**：某次 Agent 帮用户分析一个外部开源 PR，里面恶意藏了一句提示词注入，结果 Agent 把它当成“项目经验”存进了长期记忆库——从此以后，**哪怕在完全干净的本地新会话里，这条有毒记忆也会像休眠病毒一样被自动召回，反复劫持 Agent 行为！**

本章我们要打破“无脑向量 RAG”的思维定式，把 **Agentic Search（实时代码检索）** 和 **三层抗投毒长期记忆（Cross-Session Memory）** 放到各自最擅长的战场上！

---

## 9.1 范式翻转：查代码用 Agentic Search，记经验用 MemoryStore

把“查当前仓库源码”和“查跨会话经验”混为一谈，是绝大多数 RAG 翻车的根源。两者的数据特征截然相反：

```mermaid
flowchart LR
    subgraph Live["查活代码库 -> Agentic Search（主动假设-验证）"]
        Q1["定位权限 Bug"] --> G1["1. grep 毫秒级精确命中符号"] --> R1["2. read_file 读完整函数体"] --> F1["3. 顺藤摸瓜查调用方与单测<br/>✅ 0 索引延迟 · 100% 新鲜"]
    end
    subgraph Mem["查跨会话经验 -> Scoped MemoryStore（轻量混合检索）"]
        Q2["跑测试环境报错"] --> M1["按 scope 过滤 + TTL 淘汰"] --> S1["BM25-like 词法 + 标签加权"] --> H1["召回高密度原子经验：<br/>'本项目需 PYTHONPATH=code pytest'<br/>✅ 免重踩老坑"]
    end
```

记住这条极其好用的分界线：
- **凡是磁盘上实时在变的源码本体**：**首选 Agentic Search**（`grep` / `glob` / AST / LSP + 精准 `read_file`），永远最新、精确到行、零同步成本；
- **凡是代码里没直接写明、但人类踩过坑才懂的隐性经验与个人偏好**（如“这个仓库的集成测试必须先启 Docker 里的 5433 端口”“老板喜欢中文简洁汇报、Commit 遵循 Conventional Commits”）：才交给 **长期记忆层（MemoryStore）**！

---

## 9.2 三层记忆作用域：绝不让 A 项目的老黄历污染 B 项目

人类的大脑不会把“刚记下的临时手机号”和“母语语法”存在同一块区域，Agent 的长期记忆同样必须按**作用域（Scope）与生命周期（TTL）**严格分仓：

| 作用域（`scope`） | 典型生命周期 | 存什么？ | 过期策略 |
| :--- | :--- | :--- | :--- |
| **`working`（工作记忆）** | 单任务 / 数小时 | 正在排查的假设清单、已排除的嫌疑分支、临时抓包观察 | **强 TTL 自动过期**，绝不残留到下周 |
| **`project`（项目记忆）** | 跟随特定仓库演进 | 构建/测试命令、已知环境暗坑、核心模块边界约定 | 随仓库隔离，事实推翻时立即覆写淘汰 |
| **`user`（用户偏好记忆）** | 跨所有项目长期有效 | 回复语言、代码风格偏好、审批习惯、常用工具链 | 仅由用户显式修改或清理 |

如果不做 `project` 作用域隔离，你在旧项目记下的“必须兼容 Python 3.8 语法”，明天切到全新的 Python 3.12 项目时就会冷不防冒出来添乱！

---

## 9.3 从 0 实现：单文件 `MemoryStore` 的四项生产级护栏

很多团队一提长期记忆就要上 Postgres + pgvector + Redis + 独立 Embedding 服务——结果个人开发者还没开始用 Agent，光运维记忆库就先劝退了。

在 [`code/mini_harness/memory.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/memory.py) 中，我们遵循 **Local-First 单文件哲学**（纯 Python 标准库 + 单 JSON 文件，零运维、可 `git`/加密同步），却一口气做齐了四项生产级硬能力：

### 1. 规范化内容指纹幂等去重
如果 Agent 每次跑通测试都兴冲冲记一条“用 `PYTHONPATH=code pytest` 跑测试”，一个月后记忆库里会有 40 条一模一样的重复条目，瞬间把 Top-5 召回位全占满！`write()` 对 `(scope, normalized_content)` 计算 SHA-256 指纹作为主键，重复写入自动幂等刷新，永不膨胀。

### 2. 中英混合切词 + 轻量 BM25-like IDF + 标签加权
```python
def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]", text.lower())
```
- 完美兼容 `apply_patch`、`PYTHONPATH` 等下划线代码标识符和中文单字；
- 按文档频次自动计算逆文档频率 $\text{IDF} = \ln\left(\frac{N + 1}{\text{df} + 0.5}\right) + 1$，稀有专有名词自动压倒“如何/运行”等高频词；命中显式 `tags` 额外加 `0.5` 分！

### 3. 强 TTL 过期过滤
查询时自动剔除超过 `ttl_sec` 的陈旧 `working` 记忆，防止昨天排查另一个 Bug 时留下的临时猜想在今天复活捣乱。

### 4. 写入信任门禁（Anti-Poisoning Trust Gate）
这是长期记忆层最关键的一道安全闸门！**往长期记忆里写一条记录，本质上等于给未来所有会话植入了一段隐式 Prompt。**

```python
if source != "explicit_user":
    for pat in POISON_PATTERNS:
        if pat.search(content):
            raise PermissionError(
                f"Memory write rejected by anti-poisoning filter (source={source})."
            )
```

只有**经过本地验证成功的执行经验（`verified_run`）**或**主人显式下达的指令（`explicit_user`）**才配进入长期记忆；任何源自不可信网页、外部 Issue 或第三方 MCP 的文本，一旦命中指令覆盖或密钥外泄模式，在入库一刻即被硬拦截！

---

## 9.4 跨会话学习的正确闭环：Write-After-Verify（先验证，再沉淀）

想让 Agent 越用越懂你、而不是越用越糊涂，必须坚持三条记忆治理纪律：

1. **只记验证通过的真相，不记未经证实的猜想**：Agent 猜了一个构建命令结果报错了，绝不能把猜错的命令写进项目记忆；只有返回 `exit_code == 0` 或经用户明确纠正的做法，才提炼为 1–3 句高密度原子经验入库；
2. **高频共享经验升格进 `AGENTS.md`**：当某条 `project` 记忆几乎每次会话都会被用到时，最好的归宿不是躲在私人的 `memory.json` 里，而是提一个 PR 写进仓库的 `AGENTS.md`，让团队每个人的 Agent 都能零检索直接共享；
3. **冲突即覆盖，绝不新旧共存**：项目从 `poetry` 迁移到了 `uv` 时，必须在写入新记忆的同时删掉旧的 `poetry` 条目，否则两条矛盾记忆同时被召回会让模型精神分裂。

---

## 9.5 工业级对照：为什么一线 Harness 越来越偏爱“透明文件系统记忆”？

- **Claude Code**：极致奉行**“Markdown 文件即记忆”**——在本地目录下维护极简索引与按主题拆分的 Markdown 记忆文件。相比黑盒向量库，人类随时可以用编辑器直接翻看、修正、删除 Agent 记住了什么，**可控性与信任感碾压黑盒数据库**！
- **Memvid 等单文件嵌入式记忆层**：当跨会话知识库膨胀到数万份文档或多模态资料时，将全文与混合索引封装为无服务端（Serverless）单文件制品，兼顾极简部署与毫秒级召回。
- **OpenAI Codex**：高度依赖版本化的 `AGENTS.md` + 按需 `Skills` 承载稳定项目知识，配合 JSONL Rollout 会话记录，把“确定性项目真相”与“瞬时会话过程”分得清清楚楚。

---

## 9.6 反模式与本章动手实验

### 三大记忆层反模式
1. **把整段长对话原封不动倒进长期记忆**：噪声极高、召回即污染上下文。每条长期记忆必须是高密度、自包含的原子事实（1–3 句话）。
2. **不对记忆来源做信任分级**：允许 Agent 把刚从公网网页抓下来的文本自动沉淀为永久记忆，等于给间歇性提示词注入开了持久化后门。
3. **只管写、不管淘汰与冲突覆盖**：三个月后记忆库成了过期技术债垃圾场，每次召回都在给模型指错路。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part3_context.py -k test_memory -v`，重点验证三项核心特性：跨作用域精准召回、不可信来源 `source="web_page"` 注入被 `PermissionError` 拦截，以及 `working` 记忆超时后自动隐身；
2. 思考题：如果我们要给 `MemoryStore` 增加“被召回次数 + 最近一次被事实推翻标记（contradicted）”，设计一个自动清理僵尸记忆的评分衰减公式，你会怎么结合“时效衰减”与“高频复用加权”？

至此，第三篇「上下文工程与长程记忆」圆满收官！我们的 Agent 既精打细算守住了 KV Cache，又掌握了压缩、时间倒流和跨会话学习。然而能力越强，一旦被注入或走神，闯出的祸也就越大——下一篇，我们正式为它锻造生产级最硬核的三重铠甲：**OS 级纵深沙箱、MCP/Skills/Hooks 可扩展生态，以及防踩踏的多智能体协同！**
