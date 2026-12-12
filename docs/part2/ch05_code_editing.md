# 第 5 章：代码探索与编辑引擎（Search / Edit / Apply-Patch）

> **本章配套源码**：[code/mini_harness/editing.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/editing.py) · [code/tests/test_part2_tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py)

---

## 引子：为什么“整文件重写”是 Coding Agent 最臭名昭著的灭门惨案制造机？

给大模型加一个“改代码”工具，新手 99% 会写出下面这个函数：

```python
def write_file(path: str, full_content: str) -> str:
    Path(path).write_text(full_content, encoding="utf-8")
    return "OK"
```

用它改 20 行的 `hello.py` 时顺滑无比；可只要放到生产仓库一个 **600 行** 的 `order_service.py` 上，它就会以三种极其惨烈的方式把你逼疯：

1. **懒惰省略（Lazy Elision）**：模型规规矩矩抄到第 210 行，突然灵机一动觉得后面没改，顺手吐出一句：
   ```python
   # ... existing order validation and refund logic unchanged ...
   ```
   你的 `write_file` 忠实执行——**后 390 行核心支付退款代码瞬间人间蒸发**！
2. **天价输出税与龟速体验**：只改 2 行 `if` 条件，却要让模型重新吐出 8,000 Output Tokens。输出 Token 单价往往是输入原价的 **4–5 倍**，且按每秒 80 Token 算，你得干等整整 **100 秒**！
3. **静默幻觉改坏远处代码**：模型在重新背诵 600 行代码时，哪怕第 482 行不小心把 `<=` 默写成了 `<`，也会埋下一个极其隐蔽的逻辑回归 Bug。

**代码编辑引擎的优劣，是 Coding Agent 与普通聊天机器人之间最陡峭的分水岭。** 本章我们从“看得清（探索与乐观锁）”讲到“改得准（三大编辑范式对比与三层模糊 `apply-patch`）”，再直接翻开 `codex-rs/apply-patch/src/seek_sequence.rs` 的真实源码，看看一个曾在线上引发 Panic 的经典边界 Bug 是怎么被永久封印的。

---

## 5.1 动刀之前先“照亮手术台”：行号锚定、乐观锁指纹与高密度检索

外科医生绝不闭着眼睛下刀，Coding Agent 也一样。[`code/mini_harness/editing.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/editing.py) 在读取与搜索层埋了三道精巧的护栏：

### 1. 路径越界死锁（`_resolve_within`）
大模型偶发幻觉或遭遇提示词注入时，会尝试读取 `../../../etc/passwd` 或 `~/.ssh/id_rsa`。千万别只用 `if ".." in path:` 这种脆弱的字符串检查（符号链接轻松绕过）！正确做法是把 `root` 和目标路径都 `.resolve()` 展开真实物理路径后再校验父子包含关系：

```python
def _resolve_within(root: Path, rel_path: str) -> Path:
    root_resolved = root.resolve()
    target = (root_resolved / rel_path).resolve()
    if root_resolved != target and root_resolved not in target.parents:
        raise PermissionError(f"Path '{rel_path}' escapes workspace root '{root_resolved}'.")
    return target
```

### 2. 行号 + SHA-256 乐观锁指纹（`read_file_numbered`）
看 `read_file_numbered` 返回给模型的真实格式：

```text
# app.py (lines 1-2 of 2, digest=a3f90c12d4b8e701)
   1 | def greet(name):
   2 |     return 'hi ' + name
```

- **1-based 行号**让模型后续精准定位和讨论某一行，绝不会数串行；
- **`digest=a3f90c12d4b8e701`** 是借鉴数据库 **乐观并发控制（OCC）** 的神来之笔：假如 Agent 刚读完 `app.py`，你顺手在 IDE 里手改了第 2 行保存了，或者一个并行子任务动了这个文件——随后 Agent 发起 `search_and_replace(..., expected_digest="a3f90c12d4b8e701")` 时，引擎发现磁盘指纹已变，**立刻拒收并要求重读**，彻底杜绝“拿过期记忆覆盖人类新代码”的惨剧！

### 3. 高信噪比 `grep_workspace`
自动跳过 `.git`、`.venv`、`.DS_Store` 等隐藏噪音目录和二进制文件，每条结果压缩成紧凑的一行 `rel_path:line: trimmed_text`，超过 `max_matches` 自动封顶并提示缩小正则——绝不让一次宽泛搜索把 2 万行垃圾灌进上下文。

---

## 5.2 三大局部编辑范式大比拼：为什么大模型极度讨厌“数行号”？

淘汰整文件重写后，主流 Coding Agent 在“局部编辑”上分化出了三条技术路线：

| 编辑范式 | 代表系统 | 为什么强？ | 真实生产中的软肋 |
| :--- | :--- | :--- | :--- |
| **精确 Search-and-Replace** | Claude Code `Edit`、`mini_harness.search_and_replace` | 对模型心智负担最低，单点修改极稳；强制唯一匹配防误改 | 遇到跨 4 个文件重构要连调 4 次；文件里有两段相同 `return 1` 时若上下文不够会歧义报错 |
| **标准 GNU Unified Diff** | `git apply` / `patch` | 历史悠久，人类熟悉 | **对 Transformer 极度反人类！** 只要 `@@ -142,7 +142,9 @@` 里的行号或行数统计差了 **1 行**，`git apply` 直接整包拒收！ |
| **无行号上下文 Unified Patch** | **OpenAI Codex `apply-patch`**、`mini_harness.apply_patch` | **解放模型不用数行号！** 用 `@@ def second():` 语义锚点 + 上下文行定位，单次调用支持跨多文件 **增/删/改/重命名（Move to）** 且全事务原子提交 | 解析器与模糊寻址算法必须精心打磨，不能有越界或误匹配 |

这背后藏着一个极深刻的模型心理学洞察：

> **Transformer 擅长模式匹配与局部代码生成，但天生不擅长“在 500 行文本里精确做加减法数到第 387 行”。** 好的 Harness 绝不强迫模型去干它最不擅长的数数，而是把“计算精确行号”这件 100% 确定性的脏活，收归 Harness 自己来做！

看看这套 Codex 风格补丁语法有多清爽——**一次调用同时完成“按语义锚点精准修改同名片段 + 重命名文件 + 新增文件”**：

```text
*** Begin Patch
*** Update File: dup.py
*** Move to: renamed_dup.py
@@ def second():
-    return 1
+    return 2
*** Add File: helper.py
+def shout(s: str) -> str:
+    return s.upper()
*** End Patch
```

注意 `dup.py` 里 `def first()` 和 `def second()` 下方**都有一模一样的 `return 1`**！有了 `@@ def second():` 语义锚点，引擎会先把前向游标 `cursor` 跳到 `def second():` 所在行，再往下搜索 `return 1`，**精准改掉第二个函数，绝不误伤第一个函数！**

---

## 5.3 从 0 实现：前向游标、三层递进模糊匹配与两阶段事务提交

在 [`code/mini_harness/editing.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/editing.py) 中，我们的 `apply_patch` 实现了三个生产级核心机制：

### 机制 1：前向游标 + 三层递进匹配（`_find_hunk_index`）

大模型吐出的上下文行偶尔会多一个行尾空格，或者缩进偏了 2 格。太严容易无谓失败，太松容易改错地方。最佳实践是从严到宽**三层降级搜索**，并且从前向游标 `start` 往后找（支持同一文件连续多个 hunk 顺序推进）：

1. **Pass 1（精确匹配）**：`file_lines[idx : idx + n] == needle` —— 零容忍，最安全，90% 以上情况在此直接命中；
2. **Pass 2（忽略行尾空白）**：逐行 `.rstrip()` 比对 —— 专治模型漏掉或多了行尾空格/Tab；
3. **Pass 3（忽略首尾空白/缩进轻微漂移）**：逐行 `.strip()` 比对 —— 兜底模型偶发把 4 格缩进打成 2 格的情况。

同时在函数入口做硬性防御：`if n > len(file_lines): raise EditConflictError(...)`——防止补丁比原文件还长时发生切片逻辑漏洞。

### 机制 2：两阶段事务性落盘（All-or-Nothing）

想象一个跨文件重构补丁：第 1 个操作修改 `app.py` 的函数签名，第 2 个操作修改 `helper.py` 里的调用点。如果边解析边写盘，写完 `app.py` 后发现 `helper.py` 的 hunk 找不到了，磁盘就会卡在**“一半新代码、一半旧代码、全项目编译炸裂”**的半死不活状态！

因此 `apply_patch` 严格采用数据库级**两阶段提交**：

```mermaid
flowchart LR
    P["解析 Patch 指令<br/>Add / Delete / Update / Move to"] --> S1["Phase 1: 内存预演<br/>校验路径越界、检查删除冲突<br/>全部结果暂存 staged_writes"]
    S1 -->|"任意 1 个 Hunk 失败"| Rollback["抛出 EditConflictError<br/>磁盘 0 字节被改动！"]
    S1 -->|"全部文件与 Hunk 校验通过"| S2["Phase 2: 统一提交落盘<br/>返回 M / A / D / R 变更汇总"]
```

在 [`code/tests/test_part2_tools.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py) 中，我们专门写了两条刁钻的回归测试：
- **半途失败回滚测试**：构造“第 1 个文件匹配成功、第 2 个文件 hunk 不存在”的补丁，断言抛错后第 1 个文件在磁盘上纹丝不动；
- **锚点消歧 + 重命名测试**：针对包含两个相同 `return 1` 的 `dup.py`，验证 `@@ def second():` + `*** Move to: renamed_dup.py` 精准改对第二个函数并原子重命名！

---

## 5.4 源码级工业解剖：翻开 `codex-rs/apply-patch/src/seek_sequence.rs`

直接看看我们工作区里 OpenAI 生产级 Rust 源码 `codex-rs/apply-patch/src/seek_sequence.rs` 头顶的一段极其诚实的注释——它记录了一次真实发生过的线上 Panic：

```rust
/// Special cases handled defensively:
///  • Empty `pattern` → returns `Some(start)` (no-op match)
///  • `pattern.len() > lines.len()` → returns `None` (cannot match, avoids
///    out-of-bounds panic that occurred pre-2025-04-12)
pub(crate) fn seek_sequence(
    lines: &[String],
    pattern: &[String],
    start: usize,
    eof: bool,
) -> Option<usize>
```

读完这段源码，有三个细节值得所有 Harness 工程师拍案叫绝：

1. **历史血泪注释（`pre-2025-04-12`）**：Rust 的 `usize` 无符号整数做 `lines.len() - pattern.len()` 时，只要模型对着一个 3 行小文件吐出一个 5 行的补丁，就会触发整数下溢 Panic 炸掉整个进程！后来不仅加了早退检查，还全部换成了 `lines.len().saturating_sub(pattern.len())`；
2. **`eof: bool` 末尾优先锚定**：当补丁带有 `*** End of File` 标记时，先从 `lines.len() - pattern.len()` 处尝试匹配文件末尾，避免把本想改在文件底部的 `}` 误匹配到文件开头；
3. **第 4 层 Unicode 标点归一化**：在精确、`trim_end()`、`trim()` 三层之后，`codex-rs` 甚至还写了第 4 层匹配——把模型偶尔手滑吐出来的中文/排版弯引号（`“`、`”`、`—`）归一化成 ASCII 标点（`"`、`-`）再比对一次！

而另一边的 **Claude Code (`Edit`)** 则走了“极简严格路线”：坚持 `old_string -> new_string`，强制要求编辑前必须先 `Read` 该文件，且 `old_string` 必须在全文中唯一命中，靠严格约束倒逼模型给出足够清晰的上下文。两条路线殊途同归——**彻底消灭模糊猜测，把可靠性做到极致。**

---

## 5.5 超大型仓库进阶：当纯文本 `grep` 开始力不从心

当仓库长到 50 万行代码以上，搜一个 `process()` 会吐出 2,000 条命中。此时可以在探索层按需叠加两件利器：
- **Tree-sitter AST 骨架图（Repo Map）**：不读函数体，只抽类与函数签名，用 2,000 Token 帮模型鸟瞰整个项目拓扑；
- **LSP（Language Server Protocol）按需查询**：提供 `go_to_definition`、`find_references`、`get_diagnostics`——尤其在 `apply_patch` 落盘后 50ms 内直接拉取编译器/类型检查报错，比每次跑一遍全量构建快一个数量级！

---

## 5.6 反模式与本章动手实验

### 四大代码编辑反模式
1. **允许 `search_and_replace` 传入空字符串 `old_text=""` 或在多处命中时静默只改第 1 处**：前者会直接把文件改废，后者十有八九改错函数。两者都必须硬拒绝（见 `editing.py`）。
2. **忘记保留文件末尾换行符与 CRLF/LF 风格**：粗暴 `.splitlines()` 再 `"\n".join()` 如果丢失末尾 `\n` 或篡改换行符，会在 PR 里制造几百行假 Diff（`codex-rs` 里甚至专门有 `CODEX_APPLY_PATCH_PRESERVE_LINE_ENDINGS` 开关守护它）。
3. **对同一文件先删后改不校验中间态**：在内存预演阶段必须检测 `staged_writes[target] is None`，不能傻傻地再去读磁盘上还没来得及删掉的旧文件。
4. **允许模型不读文件就凭记忆盲改**：强制“先 Read 拿行号与 digest → 再局部编辑”，编辑成功率能立涨一大截。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part2_tools.py -k test_editing -v`，亲自查看事务回滚、`@@ def second():` 锚点消歧与 `*** Move to:` 重命名的执行过程；
2. 挑战题：参考 `codex-rs` 的第 4 层匹配思路，给 `_find_hunk_index` 加上一层 Unicode 标点归一化（把 `“`/`”` 转 `"`、`’` 转 `'`、`—` 转 `-`），并写一条单测验证它能挽救模型手滑吐出的弯引号补丁。

现在 Agent 已经能像外科医生一样稳、准、狠地读代码、改代码和重命名文件了。但改完代码总得跑一遍测试和编译验证吧？下一章，我们直面 Agent 手里最狂野、也最容易闯祸的武器——**Shell 执行引擎、ANSI 清洗与持久化终端会话**。
