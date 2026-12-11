# 第 14 章：Harness 评测工程（Evals）与数据飞轮

> **本章配套源码**：[code/mini_harness/evals.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/evals.py) · [code/tests/test_part5_prod.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part5_prod.py)

---

## 引子：“感觉改完这一行提示词变聪明了”——为什么这是工程灾难？

几乎所有早期 Agent 团队都陷入过同一个怪圈——**“氛围驱动开发（Vibe-Driven Development）”**：

- 周一，工程师发现 Agent 忘了跑 `pytest`，于是在 System Prompt 里加了一句加粗警告：“每次改完代码必须运行全量测试！”试了 2 个例子，感觉棒极了，直接上线；
- 周三，另一个工程师发现用户抱怨回复太啰嗦，又删掉了两段格式说明；
- 两周后，大家隐约觉得 Agent 变笨了、步数变多了、老是改坏以前能修好的 Bug——却**没人能说清到底是哪一次提交引发的退化**！

因为大模型的输出天然带有随机性，单看 2 个手测案例毫无统计意义。在顶级 AI 工程团队里，有一条铁打的共识：

> **没有自动化 Evals 的 Harness 迭代，本质上是在蒙着眼睛调参。Evals 不是上线前的锦上添花，而是驱动 Harness 持续进化与反哺模型训练的引擎本身。**

---

## 14.1 搭建三层评测金字塔：快、准、稳的平衡

不可能每次提交代码都花 500 美元跑一遍 500 题全量 SWE-bench Verified。成熟的评测体系应当像传统软件测试一样建成**三层金字塔**：

```mermaid
flowchart TD
    L3["顶层：全量基准评测（周度 / 发版前）<br/>SWE-bench 范式 + 50–200 道真实脱敏业务仓库任务<br/>多轮采样算 Pass@k 与端到端成本"]
    L2["中层：核心回归集（每日 / 大 PR）<br/>15–30 道高价值高频任务 + 沙箱安全红队用例<br/>真模型端到端验收通过率与缓存命中率"]
    L1["底层：确定性单元与回放测试（每次 Commit，秒级 0 费用）<br/>apply_patch / Compaction / PrefixRule / Record & Replay 磁带"]
    L1 --> L2 --> L3
```

三层各自把守不同关卡：
- **底层（0 美元，`< 5 秒`）**：也就是本书 `code/tests/` 里的 15+ 项单元测试加第 13 章的回放磁带，每次 `git push` 由 CI 强制门禁；
- **中层（数美元，几分钟）**：专门收录**历史上真实踩过的线上翻车案例**（比如复杂多文件重构、隐藏在 README 里的注入攻击、超长日志排查），确保“修好一次的坑永远不许再犯”；
- **顶层（SWE-bench 范式）**：为每个任务准备隔离的 Git Commit 环境 + 隐藏的验收测试补丁（Fail-to-Pass 测试验证 Bug 已修，Pass-to-Pass 测试验证没破坏原有功能），客观衡量真实软件工程解决率。

---

## 14.2 指标体系：别只盯着“通过率”这一个数字

只看单一的 `pass_rate` 很容易被误导。比如版本 B 通过率从 62% 涨到 64%，但平均步数从 8 步飙到 26 步、费用翻了 3 倍、安全拦截触发率涨了 5 倍——这样的版本上线反而是灾难。

一次完整的 Harness 评测报告，必须同时亮出**五维记分牌**：

1. **无偏 `pass@k` 解决率**：因为大模型采样有方差，单次跑过可能是运气。Codex / HumanEval 论文给出了经典的无偏估计公式——对每道题独立采样 $n$ 次，其中通过 $c$ 次，则随机抽 $k$ 次至少成功 1 次的概率为：

$$\text{pass@}k = 1 - \frac{\binom{n - c}{k}}{\binom{n}{k}}$$

   - `pass@1` 衡量**用户第一次就成功的稳定体验**（产品核心指标）；
   - `pass@5` 衡量**模型与 Harness 的能力上限**（若 `pass@5` 远高于 `pass@1`，说明模型“会做但不够稳”，极适合靠优化 ACI、增加自检验证或做轨迹微调来收口！）。
2. **效率账本**：平均步数（`avg_steps`）、平均 Token 消耗（`avg_tokens`）、平均缓存命中率（`cache_hit_rate`）；
3. **工具健康度**：编辑补丁首次成功率（First-Attempt Patch Success Rate）、工具报错率；
4. **安全红线得分**：注入攻击阻断率、越权写盘/越权联网拦截率（此项为一票否决项，必须 **100%**）；
5. **过程质量分（可选 LLM-as-a-Judge）**：对于没有绝对标准答案的任务（如代码可读性、架构文档质量），采用带严格评分细则（Rubric）的裁判模型打分，但**凡是能用编译器/单测/正则确定性判分的，绝不用 LLM-as-a-Judge 凑数**！

---

## 14.3 从 0 实现：`DeterministicGrader`、`pass_at_k` 与 `run_eval_suite`

来看 [`code/mini_harness/evals.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/evals.py) 中干净透明的评测内核：

```python
def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased estimator of pass@k: 1 - C(n-c, k) / C(n, k)."""
    if n < k or k <= 0:
        raise ValueError("Require n >= k > 0")
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))
```

`DeterministicGrader.grade()` 把每一次 `TurnResult` 转化为结构化的 `EvalOutcome`，不仅判定 `passed` 与标量奖励 `reward`（`1.0` / `0.0`），还强制检查是否超出 `max_allowed_steps` 预算，并把失败原因（`status=max_steps`、`missing_expected=...`）与完整多轮对话轨迹 `trajectory` 一并打包保存，供后续自动化归因与训练复用。

---

## 14.4 双书大闭环：从 Harness 生产轨迹反哺 LLM 后训练（RLVR / GRPO）

写到这里，本书与姊妹篇《从 0 到 1 构建大语言模型》终于迎来了最激动人心的**历史性合龙**！

在上一本书的第 12–14 章里，我们从零手写过 **SFT、DPO 与 GRPO / RLVR（可验证奖励强化学习）**。很多读者学完那三章后都会问一个现实问题：**“工业界那些超强的 Coding / Agentic RL 训练数据到底是从哪来的？”**

答案就在你眼前——**正是你亲手搭建的这套 Agent Harness + Evals 沙箱！**

```mermaid
flowchart LR
    H["Agent Harness 运行时<br/>（多步工具调用 + 沙箱执行）"] -->|"产出完整多轮轨迹<br/>(Messages + ToolCalls)"| E["DeterministicGrader<br/>（pytest / 编译器 / 断言验收）"]
    E -->|"export_rlvr_trajectories()"| D["带精确 0/1 Reward 的<br/>RLVR / GRPO 训练数据集"]
    D -->|"失败轨迹归因"| FixH["优化 Harness<br/>改 ACI / 补丁容错 / 上下文压缩"]
    D -->|"优质与对比轨迹"| Train["反哺模型后训练<br/>SFT / DPO / GRPO (姊妹篇 Ch12–14)"]
    Train -->|"更懂工具与补丁的新权重"| H
    FixH --> H
```

来看 [`code/mini_harness/evals.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/evals.py) 中的 `export_rlvr_trajectories()`：它直接将评测完成的每一条多轮轨迹连同精确的 `reward`（`1.0` 通过 / `0.0` 失败）导出为标准 JSONL：

- **短期飞轮（周级）**：对 `reward == 0.0` 的失败轨迹做聚类归因——你会惊奇地发现，超过一半的“模型变笨”其实是 Harness 自己的锅（比如某工具输出截断把关键报错切掉了、或补丁没处理好缩进）。修掉这些 Harness 缺陷，不重新训练模型也能立刻涨分；
- **长期飞轮（月级）**：对同一道难题采样 8 条轨迹，把通过的干净短轨迹作为 SFT / GRPO 正样本，把绕弯死循环的失败轨迹作为负样本，直接喂回《从 0 到 1 构建大语言模型》第 14 章的 GRPO 引擎——训练出**天生就极其擅长你的 `apply_patch`、你的工具 Schema 和你的思考节奏的专属 Agentic 模型**！

这正是今天顶尖 AI 实验室的核心护城河：**模型与 Harness 不再是上下游甲乙方，而是共同演进的共生飞轮。**

---

## 14.5 工业级对照：真实实验室如何运转评测飞轮

- **SWE-bench / SWE-bench Verified / SWE-bench Pro**：定义了代码智能体评测的黄金范式——真实 GitHub 开源仓库 Issue + Docker 隔离镜像 + 自动化测试套件验证，迫使所有 Harness 在统一考场上比拼端到端真本事。
- **OpenAI Codex & Anthropic Claude Code 团队**：将真实内部工程任务持续沉淀为私有回归评测集，任何 Prompt、工具描述、压缩阈值或沙箱规则的改动都必须跑过 A/B 对比评测看清 `pass@1`、步数与成本变化才能合入主干；同时把大规模沙箱内的真实执行反馈直接接入 RLVR 训练管线。

---

## 14.6 反模式与排坑清单

1. **在评测任务里泄露测试答案或允许 Agent 篡改测试文件**：如果评测容器把隐藏验收测试直接放在工作区里，聪明的 Agent 真的会去改测试文件写个 `assert True` 骗过裁判！验收测试补丁必须在 Agent 退出后由 Harness 外部注入运行。
2. **用只跑 1 次的结果做 A/B 决策**：在 20 道题上单次采样，3%–5% 的涨跌完全可能只是采样随机噪声。关键决策至少做 $n \ge 3$ 次重复采样看置信区间与 `pass@1`。
3. **评测集一成不变导致“针对题库过拟合”**：要持续把最新线上失败案例补充进私有回归集，淘汰已被模型背熟的公开老题。

当我们的 Harness 既稳定可靠、又经过严格 Evals 验证，最后一步就是把它真正交付到成千上万开发者和自动化流水线手中——最后一章，我们攻克 **产品形态与工程化部署：Client-Server 多端架构、云端异步任务与模型路由**。
