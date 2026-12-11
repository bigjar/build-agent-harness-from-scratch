# 第 4 章：工具设计哲学——ACI 与错误自愈

> **本章配套源码**：[code/mini_harness/tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) · [code/tests/test_part2_tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py)

---

## 引子：为什么给人类设计的 CLI，喂给大模型就是灾难？

你刚刚写好了第 2 章的 `AgentLoop`，兴致勃勃地给它挂上一个普通工具：`run_tests()`。它在测试仓库里跑了一把 `pytest`，结果因为配置错了一个环境变量，50 个测试用例全部失败，终端瞬间刷出 **48,000 字符** 的冗长 Traceback。

你的脚本没做处理，把这 48,000 字符原封不动塞进了消息历史，结果接下来发生了三重灾难：

1. **直接吃掉 14,000 Token 预算**，而且接下来每一轮推理都要反复带着这坨垃圾日志重算或占满缓存；
2. 如果你为了省钱，粗暴地写了 `output[:4000]`（只截头部），模型看到的全部是 pytest 启动横幅和第 1 个无关警告，真正的报错根因在最后 40 行——模型彻底“失明”，开始胡乱猜错；
3. 模型某次把参数名 `file_path` 写成了 `path`，你的工具直接抛出未捕获的 `KeyError('file_path')`，要么把整个 Agent 进程崩掉，要么返回一句冷冰冰的 `"Error"`，模型完全不知道自己错在哪，连续重试 4 次同样的错误参数。

SWE-agent 团队在 2024 年提出了一个至今依然极具启发性的概念——**ACI（Agent-Computer Interface，智能体-计算机接口）**：

> 正如过去四十年我们为人类精心打磨 GUI / HCI（人机交互界面）一样，**大模型不是人类，它没有滚动条、没有眼神扫视能力、也不擅长在几万行噪音里大海捞针**。为 Agent 专门设计的工具契约、输出格式、调度规则与错误反馈，直接决定了它的“智商上限”。

---

## 4.1 ACI 设计的五条黄金法则

在设计 `mini_harness` 的每一个工具时，我们把 ACI 收敛为五条可落地的工程准则：

1. **极简正交的工具集**：不要把 30 个功能重叠的精细小工具一股脑丢给模型（比如同时给 `read_file`、`read_head`、`read_tail`、`read_json`、`read_yaml`）。工具越少且边界越清晰，模型的选择准确率越高，工具 Schema 占用的静态前缀也越小。
2. **自解释、防呆的 Schema 与描述**：工具描述不是给程序员看的 API 注释，而是**直接影响模型行为的微提示词**。明确写清参数格式、默认值、边界限制（例如“路径必须是工作区相对路径”“大文件请配合 `start_line` 和 `end_line` 分页读取”）。
3. **高信噪比输出 + 头尾双保留截断（Head + Tail Truncation）**：永远不要无上限返回工具输出，也永远不要只截头部。编译日志、测试输出和堆栈跟踪最重要的信息几乎总是分布在**最开头（命令与环境配置）**和**最末尾（最终错误与汇总统计）**。
4. **把错误当成“带行动建议的观测”，而不是异常崩溃**：工具报错绝对不能掀翻循环；错误信息必须包含三要素：**错误码（Error Code） + 发生了什么（What） + 下一步怎么修（Hint）**。
5. **显式声明副作用（`read_only` 元数据）**：只有知道哪些工具是纯只读、哪些会产生副作用，Harness 才能在安全的前提下做并发加速与权限分流。

---

## 4.2 头尾双保留截断与结构化错误自愈

来看 [`code/mini_harness/tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) 中 `truncate_aci_output` 的实现：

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

这段 8 行代码藏着两个极具价值的 ACI 细节：

- **45% 头部 + 55% 尾部**：既保留任务开头的上下文，又优先把多一点配额留给末尾的异常栈与汇总结论；
- **显式告知模型“被截断了多少字符 + 怎么看更多”**：模型一旦看到 `[ACI truncated 39200 chars; narrow query or use line ranges]`，不会误以为文件内容就这么短，而是会主动换用更精确的 `grep` 或行号范围重新查询。

再看 `ToolRegistry.execute_one` 如何把三类常见失败转化为模型的“自愈燃料”：

- **调用了不存在的工具（模型幻觉工具名）**：返回 `ERROR [unknown_tool]: Tool 'foo' is not registered. Available tools: edit_file, grep, read_file. Please pick a valid tool.` —— 模型下一轮 99% 会立刻纠正为正确工具名。
- **漏传必填参数**：在真正执行前先做 Schema 必填项校验，返回 `ERROR [invalid_arguments] ... Missing required parameter(s): path.`，绝不把脏参数放进真实业务逻辑。
- **执行期抛异常**：捕获后返回 `ERROR [FileNotFoundError] in 'read_file': ... Hint: inspect inputs or file state before retrying.`，同时在 `ToolResult` 里打标 `ok=False` 与 `error_code`，供第 13 章的 `TraceCollector` 和 `LoopGuard` 统计故障率。

---

## 4.3 读写混合批次的并发调度：只读并行，写入屏障

现代模型经常在单轮回复里一次性吐出多个 `tool_calls`，例如：

```text
[read_file("auth.py"), read_file("user.py"), edit_file("auth.py"), read_file("test_auth.py")]
```

如果全串行执行，3 个只读操作白白浪费 3 倍等待时间；如果全无脑 `asyncio.gather()` 并发执行，`read_file("test_auth.py")` 或多个 `edit_file` 之间就会出现数据竞争，甚至把文件写花！

正确的工程方案是 **连续只读分批并行 + 写入串行屏障（Read-Parallel / Write-Barrier Batch Scheduler）**：

```mermaid
flowchart LR
    C1["Call 1: read_file(auth.py)<br/>read_only=True"]
    C2["Call 2: read_file(user.py)<br/>read_only=True"]
    C3["Call 3: edit_file(auth.py)<br/>read_only=False (写屏障)"]
    C4["Call 4: read_file(test_auth.py)<br/>read_only=True"]

    subgraph B1["Batch 1: asyncio.gather 并行"]
        C1
        C2
    end
    subgraph B2["Batch 2: 串行屏障"]
        C3
    end
    subgraph B3["Batch 3: 写入完成后再读"]
        C4
    end
    B1 --> B2 --> B3
```

在 [`code/mini_harness/tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/tools.py) 中，`execute_batch` 用不到 25 行代码优雅地实现了这一语义，并且**严格保持返回结果与输入 `tool_calls` 的顺序一致**（满足第 2 章的工具配对规范）：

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
            results.append(await self.execute_one(calls[idx]))
            idx += 1
    return results
```

在 [`code/tests/test_part2_tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py) 的 `test_aci_truncation_and_parallel_readonly_vs_serial_write` 中，我们用两个 50ms 的读工具 + 一个写工具 + 一个 50ms 的读工具做实测：总耗时稳定在 ~100ms（而非全串行的 150ms），且写工具严格位于前两个读完成后、第三个读开始前！

---

## 4.4 算清一笔延迟账：并行只读为什么能砍掉一半端到端耗时？

假设一次探索任务需要读 6 个文件 + 跑 2 次远程只读查询，每次 IO 平均 200ms：

- 串行工具调用：仅工具侧就耗时 $8 \times 200\text{ms} = 1.6\text{s}$；更致命的是，如果模型被迫每轮只调 1 个工具，还要多付出 **7 次完整的 LLM 往返 RTT**（每次 1.5–4 秒），白白多等 15–25 秒！
- 在 System Prompt 中鼓励“无依赖的只读查询尽量在同一轮批量发起”，配合 Harness 的并行只读调度器，8 次读取压缩进 **1 轮 LLM 往返 + 200ms 并发 IO**，端到端耗时直接下降 **60%–80%**。

---

## 4.5 工业级对照：一线 Harness 的工具哲学

- **OpenAI Codex (`codex-rs`)**：将工具明确标注并发安全属性（`supports_parallel`），在 `core` 调度器中使用读写锁（`RwLock`）风格机制：并发安全工具共享读锁并行，写文件/修改工作区状态的工具获取独占写锁串行执行。同时为工具输出配置按 Token/字节双重上限的中间省略截断。
- **Claude Code**：内置工具数量极其克制（核心不到 10 个：`Read`、`Edit`、`Write`、`Glob`、`Grep`、`Bash` 等），但每个工具的 ACI 提示极其细致（例如要求“编辑前必须先 Read”、输出带严格行号、限制最大输出行数并建议分页）。
- **SWE-agent**：论文通过消融实验直接证明，仅仅把裸 Linux bash 换成带窗口浏览（100 行翻页）、带语法检查的编辑命令和清晰错误提示的 ACI，就能让同一个模型在 SWE-bench 上的解决率提升超过 **10 个百分点**。

---

## 4.6 反模式与排坑清单

1. **工具名和参数描述前后矛盾**：比如参数叫 `offset`，没说清是 0-based 还是 1-based、单位是字节还是行号。模型每次都会猜，猜错一半。所有索引语义必须在 Schema 描述里写死（如 `1-based inclusive line number`）。
2. **让 `ToolRegistry.schemas()` 随注册顺序变化**：不同启动路径下注册顺序不一致会直接击穿第 3 章讲的 Prompt Cache！永远在 `schemas()` 出口按名称排序。
3. **静默吞掉工具错误或返回空字符串 `""`**：命令执行成功但无输出时（如 `mkdir`、`git add`），应显式返回 `"OK (no output)"` 而不是 `""`，避免模型误以为工具没执行或卡死而重复调用。

有了优雅的工具骨架和 ACI 纪律，下一章我们攻克 Coding Agent 最核心、也最容易翻车的具体工具——**文件搜索与精准代码编辑引擎（`apply-patch`）**。
