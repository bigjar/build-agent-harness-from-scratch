# 第 6 章：Shell 执行引擎与持久化终端会话

> **本章配套源码**：[code/mini_harness/shell.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) · [code/tests/test_part2_tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py)

---

## 引子：一条 `npm run dev`，如何把整个 Agent 永远卡死？

有了读写代码工具之后，你给 Agent 加上最经典的万能工具 `run_shell(cmd)`，让它帮忙修一个 Web 服务 Bug 并验证接口是否正常。

Agent 非常聪明，先改好了代码，然后决定把服务启起来测一下，于是调用了：

```bash
run_shell("npm run dev")
```

接下来你盯着屏幕等了 5 分钟，什么都没发生——你的 Harness 用 `subprocess.run(cmd, capture_output=True)` 同步等待子进程退出，而 `npm run dev` 是一个**永远不会自己退出的前台守护进程**！

紧接着第二周，它又连着闯了三次祸：

1. 执行 `python3 train.py` 打印了 30 万行进度条 `\r[=====>] 12%`，把上下文窗口瞬间撑爆；
2. 执行 `git commit` 忘记加 `-m`，弹出了交互式 `vim` 等待用户输入，直接挂死直到超时；
3. 清理构建缓存时随手拼出一条 `rm -rf /tmp/build *`（多敲了一个空格！），把整个工作目录删了个底朝天。

Shell 是 Agent 手里**威力最大、也最难驯服的工具**。本章我们拆解生产级 Shell 执行引擎必须具备的四大组件：**静态风险分析、超时与进程组清理、大输出落盘摘要（Spill-to-Disk），以及短命令与持久化交互会话分离**。

---

## 6.1 短命令 vs 持久交互会话：两种截然不同的生命周期

在 Harness 设计里，必须清晰区分两类 Shell 负载，绝不能混为一谈：

```mermaid
flowchart TD
    Cmd["模型发起命令请求"] --> Kind{"命令生命周期类型?"}
    Kind -->|"一次性短命令<br/>pytest / git diff / cargo check"| OneShot["ShellExecutor.run()<br/>带超时 + 捕获 stdout/stderr<br/>大输出自动落盘摘要"]
    Kind -->|"长驻/交互式进程<br/>dev server / REPL / debugger"| Session["ManagedSession (PTY/Pipe)<br/>后台启动 -> 返回 session_id<br/>按需 send_input / poll_logs / close"]
```

| 场景 | 典型命令 | 正确执行机制 | 常见翻车原因 |
| :--- | :--- | :--- | :--- |
| **一次性命令** | `pytest`, `git status`, `rg` | `ShellExecutor.run(timeout)`，结束后回收退出码 | 未设超时、未屏蔽交互式提示（如 `GIT_PAGER=cat`、`CI=true`） |
| **交互式会话 / REPL** | `python3 -i`, `psql`, `gdb` | 持久化 `ManagedSession`（生产环境用伪终端 PTY），支持分步写入 stdin 并流式读取 stdout | 用一次性执行去跑 REPL，直接 EOF 退出或卡死 |
| **后台守护服务** | `uvicorn`, `vite dev`, `docker compose up` | 异步后台任务（`IsDaemon=True`），等待就绪日志后立刻把控制权还给 Agent 继续发请求测试，结束时清理进程树 | 前台阻塞等待退出，触发超时被误杀 |

---

## 6.2 第一道门禁：命令静态风险分析（Static Risk Analyzer）

在把任何字符串交给操作系统的 `/bin/sh` 之前，Harness 应当先跑一遍零成本的**确定性静态风险分析**（第 10 章还会在此之上叠加更严格的 Prefix 规则引擎和 OS 级沙箱）。

在 [`code/mini_harness/shell.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) 中，`analyze_command_risk` 将命令划为三级：

- **`blocked`（硬拦截）**：`rm -rf`、`git push --force`、`git reset --hard`、`mkfs`、`dd if=`、`curl ... | sh/bash`、Fork 炸弹等高危不可逆模式，直接拒绝执行并抛出 `PermissionError`；
- **`caution`（提级审批）**：涉及 `sudo`、`chmod`、`chown`、`git push` 等提权或外部副作用命令，转交人工确认（HITL）；
- **`safe`（常规命令）**：普通测试、构建、只读检查命令，进入受控执行流程。

!!! warning "静态正则只是第一道防线，绝不能替代 OS 级沙箱"
    Shell 语法极其灵活（变量展开、base64 解码执行、Python 一行脚本删文件都可以绕过纯正则）。真正的安全底线必须由第 10 章的 **OS 沙箱（Seatbelt / Bubblewrap）+ 审批策略** 共同构筑纵深防御。

---

## 6.3 超时清理与大输出落盘摘要（Spill-to-Disk）

来看 [`code/mini_harness/shell.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) 中 `ShellExecutor.run` 如何优雅处理“超时”与“海量日志”两大顽疾：

### 1. 强超时保护与状态标注

```python
proc = await asyncio.create_subprocess_shell(
    command,
    cwd=str(self.cwd),
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
    start_new_session=(os.name == "posix"),
)
timed_out = False
try:
    out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
except asyncio.TimeoutError:
    timed_out = True
    if os.name == "posix" and proc.pid:
        os.killpg(proc.pid, signal.SIGKILL)
    else:
        proc.kill()
    out_b, err_b = await proc.communicate()
```

注意两个关键工程细节：第一，创建子进程时开启独立进程组（`start_new_session=True`），超时时用 `os.killpg(proc.pid, signal.SIGKILL)` 一次性清理整棵子进程树，防止 `sh -c "python3 worker.py"` 只杀掉父壳 `sh` 而留下孤儿子进程继续占端口；第二，杀进程后**重新 `await proc.communicate()` 收尸并捞出超时前已经打印的部分日志**——很多时候命令卡死的原因就写在最后两行 stdout 里（比如 `Waiting for database on port 5432...`），喂回模型就能一眼看清根因。

### 2. 大输出落盘摘要（Spill-to-Disk）

当 `stdout` 或 `stderr` 超过 `max_inline_chars`（例如 4,000 字符）时，直接丢弃会让模型丢失排查细节，直接塞进上下文又会烧毁 Token 预算。最好的折中是 **Spill-to-Disk**：

```python
def _spill_if_large(
    text: str, *, max_inline_chars: int, spill_dir: Path | None, label: str
) -> tuple[str, str | None]:
    if len(text) <= max_inline_chars:
        return text, None
    log_path = None
    if spill_dir is not None:
        spill_dir.mkdir(parents=True, exist_ok=True)
        fp = spill_dir / f"{label}_{uuid.uuid4().hex[:8]}.log"
        fp.write_text(text, encoding="utf-8")
        log_path = str(fp)
    head = text[: max_inline_chars // 2]
    tail = text[-(max_inline_chars // 2) :]
    summary = (
        f"{head}\n... [spilled {len(text) - max_inline_chars} chars"
        + (f" to {log_path}" if log_path else "")
        + f"] ...\n{tail}"
    )
    return summary, log_path
```

模型在上下文里只收到**精炼的头尾摘要 + 完整日志文件路径**；如果摘要里已经够定位问题，就零浪费直接往下走；如果真的需要深挖中间第 3,000 行报错，模型可以自己调用 `grep` 或 `read_file_numbered` 精准翻看这份落盘日志！

---

## 6.4 持久化终端会话：`ManagedSession` 与 PTY

对于需要多轮交互的程序（数据库终端、交互式调试器、持久化 Shell 状态如激活虚拟环境并连续执行命令），[`code/mini_harness/shell.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) 提供了 `ManagedSession` 的最小异步模型：

- `start()`：拉起常驻子进程，保持 `stdin` / `stdout` 管道打开；
- `send_and_read(line, timeout_sec)`：写入一行指令并按超时读取响应，避免无响应时无限阻塞；
- `close()`：先关闭 `stdin` 再发 `SIGTERM`，等待宽限期后如仍未退出则 `SIGKILL` 兜底，确保绝不泄漏僵尸进程。

在真实生产环境（macOS / Linux）中，还会把标准 Pipe 升级为 **伪终端 PTY（`pty.openpty()` / Rust `portable-pty`）**，原因有三：
1. 许多 CLI 工具检测到 `isatty() == False` 时会启用全缓冲（Full Buffering），导致实时日志卡在缓冲区里半天不吐；
2. 交互式终端应用（如 `ssh`、密码提示、部分测试框架）强制要求控制终端；
3. 需要同步剥离 ANSI 颜色转义序列（如 `\x1b[31m`），否则这些不可见控制字符会白白浪费 15%–30% 的 Token 并干扰模型阅读（Codex 里专门有一个 `ansi-escape` crate 做这件事）。

---

## 6.5 工业级对照：Codex 与 Claude Code 的终端工程细节

- **OpenAI Codex (`codex-rs`)**：内置统一的 `unified_exec` 与 PTY 会话池，支持命令执行超时后自动转入后台并返回进程句柄（供模型继续 `write_stdin` 或等待），同时默认注入非交互环境变量（如 `GIT_TERMINAL_PROMPT=0`、`PAGER=cat`、`NO_COLOR=1`），从根源消灭分页器和彩色控制符干扰。
- **Claude Code**：支持前台短命令 + 后台异步任务双模式，配合实时输出流控和超长输出落盘引用；当命令被沙箱拦截或超时时，会向模型返回清晰的结构化元信息而非裸堆栈。

---

## 6.6 反模式与排坑清单

1. **忘记注入非交互环境变量**：不设 `PAGER=cat`、`GIT_PAGER=cat`、`DEBIAN_FRONTEND=noninteractive`、`CI=true`，模型跑一条 `git log` 或 `apt-get install` 就会立刻卡在 `less` 分页或 `[Y/n]` 确认上。
2. **只杀父进程不杀进程组**：`subprocess` 启动 `sh -c "..."` 后直接 `proc.kill()` 常常留下一堆孤儿 Node/Python 服务占着 `localhost:3000`，导致下一轮测试全部报 `Address already in use`。
3. **把原始 `\r` 进度条和 ANSI 颜色码直接喂给模型**：`pip install`、`docker build`、`cargo build` 的动态进度条如果不做清洗和折叠，能把 10 行有效信息膨胀成 2,000 行垃圾文本。

至此，第二篇「工具系统与代码操控引擎」全部完成——我们的 Harness 已经能安全、高效、低噪地探索、修改并运行真实代码库。然而，随着任务拉长到 30 轮、50 轮甚至跨天协作，新的瓶颈立刻浮现：**上下文窗口越来越臃肿，模型开始忘记最初的目标、反复踩同一个坑**。下一篇，我们正式攻克 Agent Harness 最精妙的核心战场——**上下文工程、压缩回溯与长期记忆**。
