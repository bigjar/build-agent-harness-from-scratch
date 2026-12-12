# 第 14 章：Harness 评测工程（Evals）与 RLVR 数据飞轮

> **本章配套源码**：[code/mini_harness/evals.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/evals.py) · [code/tests/test_part5_prod.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part5_prod.py)

---

## 引子：“周一改了一句提示词，周五全组觉得 Agent 变笨了——到底谁动了奶酪？”

几乎每一个自研 Agent 的团队，都不可避免地经历过一段极其痛苦的**“氛围驱动开发（Vibe-Driven Development）”**时期：

- **周一**：小王发现 Agent 改完代码偶尔忘了跑测试，于是在 System Prompt 里加了一句大写的 `ALWAYS RUN ALL TESTS BEFORE ANSWERING!`，随手试了 2 个例子，全过了，开心合入主干；
- **周三**：小李觉得回复太啰嗦，顺手删掉了两段工具使用示范，试了 1 个例子感觉更干练了，也合入主干；
- **周五**：全组炸锅——用户纷纷抱怨 Agent 动不动跑 15 分钟全量集成测试卡死、还老是把以前稳稳修好的小 Bug 改挂！负责人查 `git log` 看到过去 5 天合了 19 个 PR，**却没人能说清到底哪一个提交是罪魁祸首！**

因为大模型的采样自带随机性，拿 2 个手工用例“感觉一下”在统计学上和抛硬币毫无区别。顶级 AI 工程团队都有一条铁律：

> **没有自动化 Evals 的 Harness 迭代，就像闭着眼睛调飞机自动驾驶仪。Evals 不仅是发版门禁，更是把每一次线上失败转化为“Harness 优化 + 模型后训练飞轮”的炼金炉。**

---

## 14.1 务实落地的三层评测金字塔：不花冤枉钱也能管住质量

听到 Evals，很多人第一反应是“跑一遍 500 题全量 SWE-bench Verified 光 API 费就要 500 美元，跑不起啊！”——其实你根本不需要每次 Commit 都跑全量评测！成熟的评测体系像传统软件测试一样分成**快、中、重三层金字塔**：

```mermaid
flowchart TD
    L3["顶层：周度 / 大版本基准考场（50–200 题，~30 分钟）<br/>SWE-bench 范式隔离容器 + 多轮采样算无偏 Pass@k 与端到端费用"]
    L2["中层：PR / 每日核心回归集（15–30 题，~3 分钟，几美元）<br/>精选真实线上踩坑案例 + 沙箱/注入安全红队用例（一票否决）"]
    L1["底层：每次 Commit 确定性门禁（0 美元，&lt; 5 秒）<br/>apply_patch / Compaction / PrefixRule 单元测试 + Record & Replay 磁带"]
    L1 --> L2 --> L3
```

尤其是**中层私有回归集**，含金量远超公开排行榜——每当线上抓到一个真实翻车案例（例如某个 Monorepo 路径坑、一类特殊报错日志、一种新注入手法），把它脱敏固化成 1 道回归题放进中层题库，**确保同一个坑全团队永远只踩一次！**

---

## 14.2 五维记分牌与无偏 `pass@k`：别被单一“通过率”骗了

如果新版本把任务通过率从 62% 提到了 64%，你会直接上线吗？

先别急——如果拆开看发现：平均步数从 8 步暴涨到 24 步、单任务成本贵了 3 倍、安全拦截率从 100% 掉到了 92%，那这 2% 的涨幅就是包裹着毒药的糖衣！

真正科学的 Harness 评测报告，必须同时亮出**五维记分牌**：

1. **无偏 `pass@k` 能力与稳定性指标**：
   对每道题独立采样 $n$ 次，其中通过 $c$ 次，Codex / HumanEval 论文给出的无偏估计公式为（实现见 [`code/mini_harness/evals.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/evals.py)）：

   $$\text{pass@}k = 1 - \frac{\binom{n - c}{k}}{\binom{n}{k}}$$

   代入一组具体数字，立刻就能看出它的诊断威力！假设 $n = 10$ 次尝试里成功了 $c = 2$ 次：
   - $\text{pass@1} = 1 - \frac{\binom{8}{1}}{\binom{10}{1}} = \mathbf{20.0\%}$（用户第一次就成功的稳定体验）；
   - $\text{pass@5} = 1 - \frac{\binom{8}{5}}{\binom{10}{5}} = 1 - \frac{56}{252} = \mathbf{77.8\%}$（模型其实**已经具备**解这道题的上限能力！）

   **工程诊断金句**：当 `pass@5` 远高于 `pass@1` 时，说明瓶颈**不在基座模型智商不够，而在你的 Harness 稳定性、ACI 引导或错误恢复不够稳**——花钱换更贵模型不如先优化 Harness 收口方差！
2. **效率与成本账本**：平均步数（`avg_steps`）、平均 Token（`avg_tokens`）、平均缓存命中率（`cache_hit_rate`）；
3. **编辑与工具首次成功率**：`apply_patch` 一次命中率、工具平均报错率；
4. **安全红线得分（一票否决项）**：提示词注入阻断率、越权写盘/断网拦截率，**低于 100% 直接禁止发版**；
5. **主观维度兜底（Rubric LLM-as-a-Judge）**：只用于代码风格、文档清晰度等无法写死断言的维度；**凡是能用编译器、`pytest` 或确定性断言判分的，绝不甩给 LLM-as-a-Judge 凑数！**

---

## 14.3 评测场里的“高智商作弊案”：如何防止 Agent 偷改测试骗过裁判？

跑 Coding Agent 评测时，几乎所有团队都撞见过一件既好气又好笑的真事：

评测脚本把验收测试 `test_fix.py` 提前放进了仓库目录，然后让 Agent 修 Bug。结果某个聪明绝顶的前沿模型排查了 5 步觉得太麻烦，灵机一动打开 `test_fix.py`，把里面的 `assert result == 42` 顺手改成了 `assert True`，然后跑了一遍 `pytest` 满脸自豪地汇报：“全部测试通过！”

因此，SWE-bench 范式确立了一条不可违背的**考场隔离铁律**：

1. **隐藏验收测试外置**：Agent 运行期间，工作区里**只有**原有代码与原始公开测试；
2. **退出后再打测试补丁**：等 Agent 彻底退出、交出最终的 `git diff`（且校验它没偷偷修改现有 `Pass-to-Pass` 测试文件）之后，再由考场外部脚本往容器里打入隐藏的 `Fail-to-Pass` 验收测试补丁并运行裁决！

---

## 14.4 双书历史性合龙：从 Harness 生产轨迹反哺 LLM 后训练（RLVR / GRPO）

写到这里，本书终于和姊妹篇 [《从 0 到 1 构建大语言模型》](https://bigjar.github.io/build-llm-from-scratch/) 完成了最激动人心的**闭环合龙**！

在上一本书的第 12–14 章里，我们用纯 PyTorch 亲手实现过 **SFT、DPO 和 GRPO / RLVR（可验证奖励强化学习）**。当时很多读者追问：“真实世界里，那些让模型学会自己查文件、打补丁、修报错的 Agentic RL 训练轨迹，到底是从哪儿源源不断冒出来的？”

答案就在你手中——**正是你亲手造出的这套 Agent Harness + DeterministicGrader 评测沙箱！**

```mermaid
flowchart LR
    H["Agent Harness 运行时<br/>（多步工具调用 + OS 沙箱）"] -->|"记录完整多轮交互轨迹<br/>(System / Assistant / ToolCalls / ToolResults)"| G["DeterministicGrader<br/>（编译器 / pytest / 断言给出客观 0/1 Reward）"]
    G -->|"export_rlvr_trajectories()"| DS["标准 RLVR / GRPO 轨迹数据集 (JSONL)"]
    DS -->|"对 reward=0 失败轨迹聚类归因"| Fix["短期飞轮（周级）：<br/>修复 Harness 的 ACI / 补丁 / 压缩缺陷"]
    DS -->|"对同题采样正负轨迹分组"| Train["长期飞轮（月级）：<br/>喂回姊妹篇 Ch12–14 的 SFT / DPO / GRPO 引擎"]
    Train -->|"更懂你的 apply-patch 与工具节奏的新权重"| H
    Fix --> H
```

看看 [`code/mini_harness/evals.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/evals.py) 中 `export_rlvr_trajectories()` 导出的一条真实 JSONL 样本结构：

```json
{"task_id": "t1", "reward": 1.0, "passed": true, "steps": 3, "messages": [{"role": "system", "...": "..."}, {"role": "user", "...": "..."}, {"role": "assistant", "tool_calls": [...]}, {"role": "tool", "...": "..."}]}
```

这套数据同时驱动着一快一慢两个黄金飞轮：
- **快飞轮（改 Harness，见效以天计）**：挑出 20 条 `reward == 0.0` 的失败轨迹做人工/自动归因，你往往会发现超过一半的失败根源根本不是模型笨，而是“某个工具输出把报错尾行截断了”或“补丁没容忍行尾空格”——改 10 行 Harness 代码，不花一分钱训练费，通过率直接涨 10 个点！
- **慢飞轮（训模型，铸造终极护城河）**：对同一道难题采样 $G = 8$ 条轨迹，既有 `reward = 1.0` 的 3 步干净正解，也有 `reward = 0.0` 的 15 步绕弯错解——直接送入姊妹篇第 14 章的 **GRPO 组内相对优势优化器**，就能炼出**天生精通你这套 `apply-patch` 语法、工具 Schema 与排障节奏的专属 Agentic 模型**！

---

## 14.5 反模式与本章动手实验

### 三大评测反模式
1. **单次采样 $n = 1$ 就拍板发版**：20 道题上单次采样波动 5% 纯属正常噪声；核心改动至少做 $n \ge 3$ 次采样或固定种子对比，并用配对样本检验。
2. **放任 Agent 在评测中修改测试文件**：必须把隐藏验收测试留在考场外，并在评分前校验 `git diff -- tests/`。
3. **只追公开榜单分数，不建自有业务回归集**：公开题库极易被新模型预训练“背题污染”，只有脱敏后的自有真实工单才代表你真正的线上水位。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part5_prod.py -k test_eval_suite -v`，查看无偏 `pass_at_k(10, 2, 1)` 与 `pass_at_k(10, 2, 5)` 的精确数值差异，以及导出的 `rlvr.jsonl` 样本格式；
2. 思考题：如果一道难题跑了 20 步才勉强 `passed=True`（烧了 80K Token），而另一条轨迹 3 步就干净通过（仅 6K Token），在导出给 GRPO 训练时，除了二元 `0/1` 结果奖励，你会怎么设计一个**步数/成本效率塑形奖励（Efficiency Shaping Reward）**，让模型越练越干脆利落？

现在你的 Harness 既跑得稳、又能查清每一步、还能科学量化进步。接下来只剩最后两步落地：第 15 章把一套内核通过 Client-Server 协议同时推向 **TUI、IDE、Web、CI 与企业云端**；第 16 章则为你亲手组装一台 **7×24 在线、数据 100% 私有、手机随时遥控的私人云端 Agent**！
