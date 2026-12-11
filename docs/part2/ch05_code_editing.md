# 第 5 章：代码探索与编辑引擎（Search / Edit / Apply-Patch）

> **本章配套源码**：[code/mini_harness/editing.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/editing.py) · [code/tests/test_part2_tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py)

---

## 引子：为什么“整文件重写”是 Coding Agent 的头号杀手？

给初学者写 Coding Agent 时，最直觉的“改代码”工具就是 `write_file(path, full_content)`——让模型把修改后的整个文件从头到尾输出一遍覆盖原文件。

只要放到 400 行以上的真实业务文件上，这套方案立刻会以三种惨烈方式崩盘：

1. **懒惰截断（Lazy Elision）**：模型写到第 180 行时突然写一句 `# ... rest of file unchanged ...`，你的 `write_file` 忠实地把后 250 行生产代码删得干干净净；
2. **输出成本与延迟灾难**：只改 2 行代码却要重新吐出 6,000 Output Tokens（输出 Token 价格通常是输入的 4–5 倍，且每秒仅吐 60–120 Token，一次小改动白等 1 分钟）；
3. **静默误改**：重新抄写 400 行代码时，模型偶尔手滑把另一处不相干的变量名或缩进改歪了，引入极难排查的回归 Bug。

因此，**代码编辑工具的设计质量，是 Coding Agent Harness 与普通聊天机器人之间最陡峭的分水岭**。本章我们系统剖析从“探索定位”到“精准原子修改”的完整工程链条。

---

## 5.1 高效探索代码库：行号锚定 + 内容指纹 + 紧凑检索

在动刀改代码之前，Agent 首先要“看得清”。[`code/mini_harness/editing.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/editing.py) 的读取与搜索工具设计了三个核心护栏：

1. **工作区边界锁定（`_resolve_within`）**：先把 `root` 和目标路径都 `.resolve()` 展开符号链接，再校验 `target` 是否严格位于 `root` 之下，一行代码堵死 `../../etc/passwd` 路径穿越漏洞。
2. **行号 + 乐观锁指纹（`read_file_numbered`）**：输出格式为：
   ```text
   # app.py (lines 1-2 of 2, digest=a3f90c12d4b8e701)
      1 | def greet(name):
      2 |     return 'hi ' + name
   ```
   行号让模型后续定位和讨论精确到行；`digest`（SHA-256 前 16 位）则作为**乐观并发控制（Optimistic Concurrency Control）令牌**——如果用户在 Agent 思考期间手动改了文件，或者并行子任务改了同一个文件，后续编辑校验 `expected_digest` 不一致时会立即拒绝覆盖并提示重读！
3. **高密度 `grep_workspace`**：自动跳过 `.git`、`.venv` 等隐藏目录和二进制文件，每条命中严格压成 `rel_path:line: trimmed_text`，并在达到 `max_matches` 时显式提示模型收敛正则，杜绝一次性把几万行搜进上下文。

---

## 5.2 三大代码编辑范式横向对比

放弃整文件重写后，工业界主流的局部编辑方案主要有三种，各有适用边界：

| 编辑范式 | 代表实现 | 优点 | 典型翻车点 |
| :--- | :--- | :--- | :--- |
| **精确 Search-and-Replace** | Claude Code `Edit`、`mini_harness.search_and_replace` | 对模型极其友好，几乎零格式错误；天然支持单点替换 | 文件里有多处重复片段时容易歧义；多文件原子修改需多次调用 |
| **标准 GNU Unified Diff** | `git apply` / `patch` | 开源生态标准 | **模型极不擅长数精确行号**（`@@ -42,7 +42,9 @@` 经常算错 1 行导致整个补丁直接拒收） |
| **无行号上下文 Unified Patch** | **OpenAI Codex `apply-patch`**、`mini_harness.apply_patch` | **无需模型计算行号**；单次调用支持跨多文件增/删/改，且具备事务级原子性 | 解析器与模糊匹配算法需要 Harness 精心实现 |

注意表中最关键的洞察：**让大模型输出 `@@ -142,8 +142,10 @@` 里的精确行号和行数统计，是对 Transformer 注意力机制的酷刑**。Codex 专门发明了一套极其优雅的“无行号上下文补丁格式”：

```text
*** Begin Patch
*** Update File: app.py
@@
 def greet(name):
-    return 'hello ' + name
+    return f'hello {name}!'
*** Add File: helper.py
+def shout(s: str) -> str:
+    return s.upper()
*** End Patch
```

只需要用 `@@` 分隔修改块，用前导空格、`-`、`+` 给出上下 2–3 行锚点代码，把**“定位这个块到底在第几行”**这件确定性计算交给 Harness 去做！

---

## 5.3 从 0 实现：三层模糊匹配 + 两阶段事务性 `apply_patch`

在 [`code/mini_harness/editing.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/editing.py) 中，我们完整实现了这套 Codex 风格补丁引擎，核心亮点有两个：

### 亮点 1：三层递进定位器（`_find_hunk_index`）

模型吐出的上下文行偶尔会多一个行尾空格，或少两格缩进。如果只做严格等值比较，补丁会白白失败；如果放太宽又怕改错位置。最佳实践是**分层降级匹配**：

```python
def _find_hunk_index(file_lines: list[str], needle: list[str]) -> int:
    n = len(needle)
    # Pass 1: 逐字符严格匹配（最安全，优先命中）
    for idx in range(len(file_lines) - n + 1):
        if file_lines[idx : idx + n] == needle:
            return idx
    # Pass 2: 容忍行尾空白差异（rstrip）
    needle_r = [s.rstrip() for s in needle]
    for idx in range(len(file_lines) - n + 1):
        if [s.rstrip() for s in file_lines[idx : idx + n]] == needle_r:
            return idx
    # Pass 3: 容忍前后空白/缩进轻微漂移（strip）
    needle_s = [s.strip() for s in needle]
    for idx in range(len(file_lines) - n + 1):
        if [s.strip() for s in file_lines[idx : idx + n]] == needle_s:
            return idx
    raise EditConflictError(f"Could not locate patch hunk starting with: {needle[0]!r}")
```

### 亮点 2：两阶段事务提交（All-or-Nothing Atomicity）

设想模型发来一个同时修改 `app.py`（改函数签名）和 `helper.py`（改调用点）的补丁。如果边解析边写盘，写完 `app.py` 后发现 `helper.py` 的 hunk 匹配失败，仓库就会陷入“改了一半、编译不过”的脏状态！

因此 `apply_patch` 采用数据库经典的**两阶段执行模型**：

```mermaid
flowchart LR
    P["解析 Patch 指令<br/>Update / Add / Delete"] --> S1["Phase 1: 内存预演<br/>校验所有路径与 Hunk 匹配<br/>结果暂存 staged_writes"]
    S1 -->|"任一 Hunk 失败"| Rollback["抛出 EditConflictError<br/>磁盘 0 字节被改动！"]
    S1 -->|"全部校验通过"| S2["Phase 2: 统一落盘提交<br/>返回 M/A/D 变更清单"]
```

在 [`code/tests/test_part2_tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py) 的 `test_editing_search_replace_and_transactional_apply_patch` 中，我们专门构造了一个“第 1 个文件匹配成功、第 2 个文件 hunk 不存在”的恶意测试补丁，验证 `EditConflictError` 抛出后，第 1 个文件在磁盘上纹丝不动。

---

## 5.4 更进一步：AST 与 LSP 在代码探索中的价值

当仓库规模突破 50 万行代码时，纯文本 `grep` 会遇到同名符号泛滥（比如搜索 `handle` 返回 2,000 条匹配）。进阶 Harness 通常会在搜索层按需叠加两类结构化能力：

- **Tree-sitter / AST 骨架提取（Repo Map）**：不读实现细节，只抽取各文件的类名、函数签名和导出接口，用极少 Token 给模型一张“高层代码地图”（Aider 的 Repo Map 是这一思路的经典代表）；
- **LSP（Language Server Protocol）按需查询**：提供 `go_to_definition`、`find_references`、`get_diagnostics` 三个高频查询，尤其是编辑完后立刻拉取编译器/类型检查诊断信息，比每次都全量跑构建脚本快一个数量级。

---

## 5.5 工业级对照：Codex 与 Claude Code 的编辑引擎取舍

- **OpenAI Codex (`codex-rs/apply-patch`)**：把 `apply-patch` 做成独立 Rust crate，支持 `Add File`、`Delete File`、`Update File`、`Move to`（重命名），并在后训练阶段专门针对这套补丁格式对模型做了 SFT/RL 对齐——**Harness 与模型协同演进**，从而实现了极高的单次多文件编辑成功率。
- **Claude Code (`Edit` / `MultiEdit`)**：主推基于精确上下文串的 `old_string -> new_string` 替换，强约束“`old_string` 在文件中必须唯一，否则拒绝修改并要求提供更多上下文”，并强制“未先 `Read` 的文件不允许直接 `Edit`”，用规则消除了绝大多数幻觉编辑。

---

## 5.6 反模式与排坑清单

1. **允许 `search_and_replace` 在命中多处时默认静默只改第 1 处**：这几乎一定会改错函数！除非调用方显式传 `allow_multiple=True`，否则匹配数 `> 1` 时必须报错并要求模型补充上下文行。
2. **忘记保留文件末尾换行符和原编码/换行风格（LF vs CRLF）**：粗暴 `.splitlines()` 再 `"\n".join()` 如果丢失末尾 `\n`，会在 `git diff` 里制造大量无意义噪音；Windows 仓库里混用 CRLF/LF 甚至会导致整个文件被标红。
3. **只校验字符串前缀而不做 `Path.resolve()` 防穿越**：像 `workspace/../secret.txt` 这种相对路径，如果不经 `resolve()` 校验父目录包含关系，会轻易逃逸出工作区根目录。

现在 Agent 已经能稳、准、狠地读代码和改代码了。但写完代码怎么验证它跑得通？下一章，我们打造 Agent 的另一只强力手臂——**Shell 执行引擎与持久化终端会话**。
