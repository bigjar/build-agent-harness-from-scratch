# 第 4 章：工具设计哲学——ACI（Agent-Computer Interface）与错误自愈

> **本章配套源码**：[code/mini_harness/tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) · [code/tests/test_part2_tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py)

---

## 引子：把给人类用的命令行直接扔给大模型，会发生什么惨剧？

刚写完第一篇的你意气风发，给 `AgentLoop` 挂上了一个最“省事”的工具：直接透传终端输出。于是 Agent 在你的仓库里跑了一次 `pytest`——恰好本地缺了一个测试环境变量，50 个测试用例全部挂红，终端瞬间吐出 **48,000 字符** 的华丽报错。

接下来 30 秒，三个让人哭笑不得的事故接连上演：

1. **事故一（上下文大洪水）**：你不加截断，48,000 字符（约 14,000 Token）一头扎进对话历史；接下来每走一步，模型都要背着这坨 14,000 Token 的巨石前行，不仅账单暴涨，注意力还被彻底淹没；
2. **事故二（一刀切盲人摸象）**：你赶紧补了一行 `output = output[:4000]`（只留开头 4,000 字符）。结果开头全是 pytest 启动横幅、插件列表和第 1 个无关的 deprecation 警告，真正致命的 `KeyError: 'REDIS_URL'` 藏在第 47,200 字符处——**模型彻底“瞎了”，只能对着横幅胡乱猜 Bug！**
3. **事故三（冷漠的 `"Error"` 逼疯模型）**：模型手滑把参数名 `file_path` 拼成了 `path`，你的工具直接回了一句冷冰冰的 `"Error: KeyError('file_path')"`，或者干脆没捕获异常直接把 Agent 进程掀翻。模型不知道合法参数叫什么、也不知道还能用哪些工具，原地撞墙 4 次直到耗尽预算！

2024 年，普林斯顿 SWE-agent 团队做了一项震撼整个行业的消融实验：**大模型一个参数都没改，仅仅是把裸露的 Linux Shell 换成了一套专门为大模型量身定做的工具界面，SWE-bench 解决率就原地暴涨超过 10 个百分点！**

他们给这门新学科起了一个极其精准的名字——**ACI（Agent-Computer Interface，智能体-计算机接口）**：

> 过去四十年，软件行业倾尽心血打磨 **HCI（人机交互界面）**，因为人类有眼睛扫视、有鼠标滚动条、能一眼过滤花花绿绿的噪音；但**大模型没有滚动条，它的“眼睛”是一条昂贵的线性 Token 序列**。把给人看的 CLI 原封不动塞给模型，就像把一本没有目录、字号 2pt 的 800 页电话簿甩给一个戴着望远镜的人，还催他 5 秒钟找到指定号码！

---

## 4.1 优秀 ACI 的五条铁律：把“猜谜游戏”变成“防呆流水线”

在 [`code/mini_harness/tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) 的设计中，我们把 ACI 提炼为五条可以直接照抄落地的工程铁律：

### 铁律 1：工具集宁缺毋滥，保持高度正交
新手最爱干的事，是把公司里 30 个细碎函数全注册成工具：`read_file`、`read_head`、`read_tail`、`read_json`、`read_yaml`、`count_lines`……
- 坏处一：每个工具 Schema 占 200–400 Token，30 个工具还没干活就先烧 10,000 Token；
- 坏处二：工具功能高度重叠时，模型在决策点上反复纠结，工具选择准确率肉眼可见地下滑。

**一流 Harness 的标配核心工具往往只有 4–8 个**（`read_file`、`grep`、`apply_patch` / `edit_file`、`run_shell`），每个工具边界清晰如手术刀，靠参数（如 `start_line` / `end_line`）覆盖变体，而不是靠爆炸式增加工具数量。

### 铁律 2：Schema 描述就是“微提示词”，必须消除一切索引歧义
千万别把工具描述写成敷衍的 `"Read a file"`！以下三类歧义是模型出错的重灾区：
- **行号基准**：到底从 `0` 开始还是从 `1` 开始？`end_line` 是闭区间还是开区间？必须明写 `1-based inclusive`；
- **路径基准**：要相对路径还是绝对路径？是否允许越出工作区？
- **大输出指引**：直接告诉模型“超过 200 行的文件请配合 `start_line` 和 `end_line` 分段读取，先用 `grep` 定位再读”。

### 铁律 3：绝不返回裸空字符串 `""`
执行一条 `mkdir -p src/api` 或 `git add .` 成功时，Shell 的 stdout 往往是空的 `""`。如果你把 `""` 原样塞回 `Role.TOOL` 消息，模型常常会疑惑“刚才那个工具到底执行成功了没有？是不是卡住了？”，于是顺手再调一次！**成功但无输出时，必须显式返回结构化确认（如 `exit_code=0 | OK (no output)`）。**

### 铁律 4：头尾双保留截断（Head + Tail Truncation），并告诉模型“缺了多少、怎么补看”
为什么 `text[:4000]` 是头号坑？因为几乎所有工程输出（编译日志、pytest 报告、Python/Rust 异常栈）都是**“两头重、中间水”**：
- **开头（前 45%）**：记录了执行的命令、环境配置、最先触发的根因错误；
- **中间**：往往是几十个级联失败的重复堆栈或依赖下载刷屏；
- **末尾（后 55%）**：记录了最终的异常类型、失败用例汇总统计（`3 failed, 47 passed`）与精确报错行号！

来看 [`code/mini_harness/tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) 中 `truncate_aci_output` 的 8 行精妙实现：

```python
def truncate_aci_output(text: str, *, max_chars: int = 8000) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    head_len = int(max_chars * 0.45)
    tail_len = max_chars - head_len
    omitted = len(text) - head_len - tail_len
    marker = f"\n\n... [ACI truncated {omitted} chars; narrow query or use line ranges] ...\n\n"
    return text[:head_len] + marker + text[-tail_len:], True
```

中间那句标记不是随便写的装饰——它在做一件至关重要的 **元认知提示**：
1. 明确告诉模型**“这里省掉了 39,200 字符，你看到的不是全文”**（防止模型误判文件只有这么短）；
2. 直接给出下一步行动建议（**“缩小查询范围或按行号读取”**），模型立刻知道该怎么拿回细节！

### 铁律 5：把每一次错误，都打磨成“带导航坐标的自愈燃料”
在普通软件里，参数错了抛异常天经地义；但在 Agent Harness 里，**工具失败不是事故终点，而是模型纠错循环的正常输入**！

对比两种报错给模型的不同效果：

| 场景 | 糟糕报错（导致模型原地打转） | 优秀 ACI 结构化报错（模型下一秒立刻自愈） |
| :--- | :--- | :--- |
| 模型幻觉了一个工具名 `open_file` | `KeyError: 'open_file'` | `ERROR [unknown_tool]: Tool 'open_file' is not registered. Available tools: apply_patch, grep, read_file, run_shell. Please pick a valid tool.` |
| 漏传必填参数 `path` | `TypeError: missing 1 positional arg` | `ERROR [invalid_arguments] for 'read_file': Missing required parameter(s): path. Check the tool schema and retry.` |
| 读了不存在的路径 | `FileNotFoundError` | `ERROR [FileNotFoundError] in 'read_file': File not found: src/auth.py\nHint: inspect inputs or use grep/list before retrying.` |

在 [`code/mini_harness/tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) 中，`ToolRegistry.execute_one()` 把上述三类错误全部收敛为统一的 `ToolResult(ok=False, error_code=...)`——**既保护主循环永不崩溃、永不破坏第 2 章的 `tool_call_id` 配对不变量，又给模型递上了精确的纠错路标，同时还把结构化 `error_code` 喂给第 13 章的 `TraceCollector` 与 `LoopGuard`！**

---

## 4.2 读写混合批次调度：只读并行飙车，写入串行设障

现代前沿模型非常聪明：当你让它分析一个跨模块 Bug 时，它常常在**同一轮回复**里一次性发出 4 个工具调用：

```text
[
  Call 1: read_file("auth.py")      # read_only = True
  Call 2: read_file("session.py")   # read_only = True
  Call 3: apply_patch("auth.py")    # read_only = False  <-- 写入副作用！
  Call 4: read_file("auth.py")      # read_only = True   <-- 必须看到 Call 3 改完后的新内容！
]
```

这里暗藏一个极其经典的并发陷阱：
- **策略 A（全串行 `for call in calls: await execute_one(call)`）**：安全，但白白浪费时间。如果模型一次并发查 6 个微服务接口或读 6 个大目录，总耗时是 6 倍；
- **策略 B（全无脑 `asyncio.gather(*calls)`）**：危险到爆炸！Call 4（读取改完后的 `auth.py`）会和 Call 3（正在写入 `auth.py`）竞态撞车，如果同时有两个 `apply_patch` 甚至会把磁盘文件写花！

正确的工业级解法叫 **「连续只读分批并行 + 写入串行屏障（Read-Parallel / Write-Barrier Batch Scheduler）」**：

```mermaid
flowchart LR
    subgraph B1["Batch 1: asyncio.gather 并发起飞"]
        C1["Call 1: read_file(auth.py)<br/>50ms"]
        C2["Call 2: read_file(session.py)<br/>50ms"]
    end
    subgraph B2["Batch 2: 写屏障（独占串行）"]
        C3["Call 3: apply_patch(auth.py)<br/>落盘提交"]
    end
    subgraph B3["Batch 3: 写入完成后再并发读"]
        C4["Call 4: read_file(auth.py)<br/>读到最新修改 ✅"]
    end
    B1 -->|"总计 50ms"| B2 --> B3
```

来看 [`code/mini_harness/tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) 中不到 25 行却极其凌厉的 `execute_batch()`：

```python
async def execute_batch(
    self, calls: Sequence[ToolCall], *, parallel_readonly: bool = True
) -> list[ToolResult]:
    results: list[ToolResult] = []
    idx = 0
    while idx < len(calls):
        spec = self._tools.get(calls[idx].name)
        if spec is not None and spec.read_only:
            batch: list[ToolCall] = []
            while idx < len(calls):
                s = self._tools.get(calls[idx].name)
                if s is not None and s.read_only:
                    batch.append(calls[idx])
                    idx += 1
                else:
                    break
            batch_res = await asyncio.gather(*(self.execute_one(c) for c in batch))
            results.extend(batch_res)
        else:
            # 任何有副作用的工具或未知工具都作为严格串行屏障执行
            results.append(await self.execute_one(calls[idx]))
            idx += 1
    return results
```

注意三个精妙细节：
1. **严格保序**：`asyncio.gather` 返回结果的顺序与输入 `batch` 一一对应，所以最终 `results` 永远与 `calls` 顺序完全一致；
2. **未知工具保守降级（Fail-Safe）**：`spec is None` 时不走并行分支，直接走串行分支快速返回 `unknown_tool` 错误；
3. **配合 `schemas()` 字典序固定**：`ToolRegistry.schemas()` 永远按 `sorted(self._tools)` 输出，顺手守护了第 3 章的 KV Prompt Cache！

### 算一笔惊人的延迟账：为什么并行只读能把体感速度翻倍？

假设一次探索任务需要读 5 个文件 + 跑 3 次 `grep`（每次耗时 150ms），且单次 LLM 往返 RTT 为 2.5 秒：

- **逼着模型每轮只调 1 个工具**：8 轮 LLM 往返 + 8 次串行 IO = $8 \times 2.5\text{s} + 1.2\text{s} = \mathbf{21.2\text{ 秒}}$，还把前文历史多重复发送了 7 遍！
- **鼓励批量只读 + Harness 并行调度**：1 轮 LLM 往返 + 1 次并行 IO = $2.5\text{s} + 0.15\text{s} = \mathbf{2.65\text{ 秒}}$！**体感快了整整 8 倍！**

---

## 4.3 工业级对照：Codex、Claude Code 与 SWE-agent 的工具调度

- **OpenAI Codex (`codex-rs/core`)**：在工具路由层为每个工具声明并发安全属性，并使用异步 `RwLock`（读写锁）模型：并发安全的只读工具共享读锁并行起飞，修改工作区状态或执行危险命令的工具必须先抢占独占写锁，天然实现“读读并发、读写互斥、写写串行”。同时在 `core` 中对工具输出按字节与估算 Token 双重上限执行中间省略截断。
- **Claude Code**：极致奉行“极简高密度 ACI”——内置工具屈指可数，但每个工具的参数契约都经过千锤百炼（例如 `Read` 强制带行号与默认 2,000 行分页、`Grep` 支持仅返回文件名列表 `files_with_matches` 以省掉 90% 上下文、`Edit` 强制先读后改且要求唯一匹配）。
- **SWE-agent**：在研究界首次系统化证明了 ACI 的决定性价值——给模型增加“100 行文件视窗 + 上下翻页 + 编辑后自动运行 linter 语法检查”之后，同一个基座模型解决真实 GitHub Issue 的能力大幅跃升。

---

## 4.4 反模式与本章动手实验

### 四大工具层反模式
1. **只截头部不留尾部（`output[:4000]`）**：等于把所有 traceback 最关键的最后 30 行亲手剪掉，让模型盲人摸象。
2. **工具返回直接透传原始巨大 JSON / HTML**：一个未裁剪的 REST API 响应动辄 50KB，直接摧毁整轮会话的注意力预算。务必在工具层提取核心字段或套用 `truncate_aci_output`。
3. **无脑 `asyncio.gather()` 并发所有工具调用**：一旦模型在同一轮里连续发出两个修改同一个文件的 `edit_file`，数据竞争会静默丢失其中一个改动。
4. **把工具 `read_only` 标记成默认值 `True` 却忘了给写工具改成 `False`**：生产代码里更保守的做法甚至是把默认值设为 `read_only=False`（Fail-Closed），只有明确核验纯只读的工具才显式开启 `read_only=True`！

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part2_tools.py -k test_aci -v`，查看 `test_aci_truncation_and_parallel_readonly_vs_serial_write` 是如何用实测耗时（`< 145ms` vs 串行 `150ms`）与执行顺序断言双重验证写屏障的；
2. 尝试给 `ToolRegistry` 增加一条更贴心的参数校验：当模型传入了 Schema 中未声明的多余拼写错误字段（例如把 `path` 写成了 `file_path`）时，在报错里直接提示 `"Unexpected argument 'file_path'; did you mean 'path'?"`（提示：用标准库 `difflib.get_close_matches` 仅需 3 行代码！）。

有了统一的工具调度骨架与 ACI 纪律，接下来我们拆解 Coding Agent 最核心、也最容易翻车的具体工具——第 5 章：**代码探索与事务性编辑引擎（`apply-patch`）**。
