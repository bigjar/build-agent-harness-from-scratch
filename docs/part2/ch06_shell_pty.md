# 第 6 章：Shell 执行引擎、输出清洗与持久化终端会话

> **本章配套源码**：[code/mini_harness/shell.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) · [code/tests/test_part2_tools.py](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/tests/test_part2_tools.py)

---

## 引子：一条 `npm run dev` + 一条 `git log` + 一条 `env`，如何把你的 Agent 玩坏三次？

给 Agent 加上 `run_shell(cmd)` 的那一刻，你觉得它终于无所不能了——可以装依赖、跑单测、查 Git、起服务。结果不到三天，这个最强大的工具连续送了你四份“惊喜”：

1. **【卡死 #1】它想验证接口通不通，顺手跑了一句 `npm run dev`**：你的 Harness 用同步 `subprocess.run(capture_output=True)` 死等子进程退出——而 `npm run dev` 是一个**永远不会自己退出的前台服务器**！等了 15 秒触发超时杀掉父壳 `sh`，结果孤儿子进程 `node` 依然霸占着 `localhost:3000`，后续测试全报 `Address already in use`；
2. **【卡死 #2】它想看最近提交，敲了一句 `git log`**：本地 Git 默认拉起了交互式分页器 `less` 等待人类按 `q` 退出——大模型不会按 `q`，进程当场石化；
3. **【Token 爆破】它跑了一遍 `pip install` / `cargo build`**：终端里动态刷新的进度条和 ANSI 彩色码（`\x1b[32m[==>   ] 12%\r[====> ] 45%\r...`）被原封不动塞进历史，**5 行有效日志膨胀成 2,000 行垃圾文本，直接烧掉 12,000 Token！**
4. **【惊天泄密】它为了排查环境变量跑了一句 `env`**：你宿主机里全套 `AWS_SECRET_ACCESS_KEY`、`OPENAI_API_KEY`、`GITHUB_TOKEN` 排着队明文流进了模型上下文和远程 API 厂商的日志服务器！

Shell 是 Agent 手里威力最大、脾气也最暴躁的猛兽。本章我们一步步给它套上五道紧箍咒：**白名单环境变量与非交互覆写、ANSI 与进度条清洗、静态高危风控、进程组超时清场与大日志落盘，以及短命令与持久化会话分离。**

---

## 6.1 第一道紧箍咒：环境变量“净室”与非交互护甲

为什么 `subprocess` 默认直接继承宿主机全量 `os.environ` 是生产级大忌？因为开发者的终端里塞满了各种云密钥、数据库密码和个人 Token。

看看我们工作区里 `codex-rs/core/src/exec_env.rs` 的真实设计哲学——作者在函数注释里写得掷地有声：

```rust
/// Construct an environment map based on the rules in the specified policy.
/// The resulting map can be passed directly to `Command::envs()` after calling
/// `env_clear()` to ensure no unintended variables are leaked to the spawned process.
```

先 **`env_clear()` 彻底清空**，再按**显式白名单**放行极少数安全变量（`PATH`、`HOME`、`USER`、`LANG`、`TERM`、`TMPDIR`），最后强行注入五件“非交互护甲”环境变量！

在 [`code/mini_harness/shell.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) 中，我们的 `build_safe_shell_env()` 仅用 10 行代码就落成了这套净室标准：

```python
SAFE_INHERITED_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "TMPDIR")
NON_INTERACTIVE_ENV_OVERRIDES = {
    "CI": "true",                  # 告诉 Jest/Vitest/npm 不要进入 watch 交互模式
    "PAGER": "cat",                # 消灭 less / more 分页器卡死
    "GIT_PAGER": "cat",            # 消灭 git log / git diff 分页器卡死
    "GIT_TERMINAL_PROMPT": "0",    # 缺凭据时立刻报错，绝不弹密码输入框死等
    "NO_COLOR": "1",               # 从源头请求 CLI 关闭彩色 ANSI 转义码
}
```

仅仅这 5 个非交互覆盖变量，就能直接消灭生产中 **70% 以上的 Shell 莫名超时卡死**！而白名单过滤确保哪怕模型跑了 `env`，`AWS_SECRET_ACCESS_KEY` 和 `OPENAI_API_KEY` 也踪影全无。

---

## 6.2 第二道紧箍咒：ANSI 颜色码与 `\r` 进度条清洗器

就算设置了 `NO_COLOR=1`，依然有很多老牌工具（比如某些 Docker 构建器、测试框架、进度条库）固执地输出 ANSI 控制序列和回车覆写进度条：

```text
原始字节流：
\x1b[32mDownloading\x1b[0m\n[=>  ] 10%\r[===>] 50%\r[====] 100% Done!
```

人类在终端里看着很炫酷，是因为终端模拟器实时吃掉了 `\x1b[32m` 并用 `\r` 把光标拉回行首覆盖旧进度；但模型看到的是一坨乱码和几十个重复的进度帧！

[`code/mini_harness/shell.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) 中的 `strip_ansi_and_progress()` 用极简逻辑模拟了终端模拟器的行覆写行为：

```python
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

def strip_ansi_and_progress(text: str) -> str:
    # 注意不能用 str.splitlines()！Python 的 splitlines() 会把孤立 \r 也当成换行切开！
    no_ansi = ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n")
    cleaned_lines: list[str] = []
    for raw_line in no_ansi.split("\n"):
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p]
            cleaned_lines.append(parts[-1] if parts else "")
        else:
            cleaned_lines.append(raw_line)
    return "\n".join(cleaned_lines)
```

清洗完的结果瞬间清爽如水：

```text
Downloading
[====] 100% Done!
```

在 `codex-rs` 里，甚至专门拆出了一个独立 crate `ansi-escape` 来做这件事——**每一条被剥掉的无用控制符，都是在给模型腾出更清醒的注意力预算。**

---

## 6.3 第三道紧箍咒：进程组超时清场与大日志落盘（Spill-to-Disk）

再解决“杀不死的孤儿子进程”和“撑爆窗口的编译长日志”两大顽疾：

### 1. 独立进程组（`start_new_session=True`）+ 整树清场（`os.killpg`）

当你执行 `asyncio.create_subprocess_shell("python3 worker.py")` 时，系统实际拉起的是两层进程：`sh (PID=100)` → `python3 (PID=101)`。如果超时后你只调 `proc.kill()`，杀死的只是外层壳 `sh (100)`，里面的 `python3 (101)` 会立刻变成孤儿进程继续霸占端口和 CPU！

正确的 POSIX 做法（见 [`code/mini_harness/shell.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py)）：

```python
proc = await asyncio.create_subprocess_shell(
    command,
    cwd=str(self.cwd),
    env=build_safe_shell_env(),
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
    start_new_session=(os.name == "posix"),  # 让子进程成为独立进程组组长 (PGID == proc.pid)
)
try:
    out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
except asyncio.TimeoutError:
    timed_out = True
    if os.name == "posix" and proc.pid:
        os.killpg(proc.pid, signal.SIGKILL)  # 一锅端清理整棵子进程树！
    else:
        proc.kill()
    out_b, err_b = await proc.communicate()  # 务必收尸并捞出超时前打印的最后几行线索！
```

特别注意最后那句 `await proc.communicate()`：**超时杀掉进程后，一定要把管道里已经吐出来的残余输出捞回来！** 很多时候命令为什么卡死就明明白白写在最后一行（比如 `Waiting for Postgres at localhost:5432...`），喂回模型它一秒就能破案！

### 2. 大日志落盘摘要（Spill-to-Disk）

当一次全量编译或集成测试输出超过 `max_inline_chars`（如 4,000 字符）时，直接全塞进上下文会爆窗，直接扔掉又丢线索。`_spill_if_large()` 给出了最优雅的折中：
- 把完整原始日志写入 `.mini_harness_logs/stdout_<id>.log`；
- 返回给模型的消息里只放**头尾各半的精炼摘要 + 落盘文件绝对路径**；
- 90% 的时候看末尾摘要就能定位报错；剩下 10% 需要深挖中间日志时，模型自己调 `grep` 或 `read_file` 去翻这份落盘文件，按需索取，一字节都不浪费！

---

## 6.4 第四道紧箍咒：静态风险拦截与“短命令 vs 持久化会话”分流

在拉起子进程前，`analyze_command_risk()` 先做毫秒级静态扫描，把 `rm -rf`、`git push --force`、`git reset --hard`、`mkfs`、`dd if=`、`curl ... | bash`、Fork 炸弹直接标为 `blocked` 拦截。

!!! warning "静态正则只是第一道快检，绝不能替代 OS 级沙箱"
    Shell 语法极其灵活（变量拼接 `r""m -rf`、base64 解码执行、Python 一行脚本删文件都能绕过纯正则）。真正的安全底线必须由第 10 章的 **Prefix 规则引擎 + OS 沙箱（Seatbelt / Bubblewrap）+ 默认断网** 共同构筑纵深防御。

同时，在架构层面必须把两类生命周期完全不同的命令分流：

```mermaid
flowchart TD
    Cmd["模型发起命令请求"] --> Kind{"命令会自己退出吗？"}
    Kind -->|"一次性短命令<br/>pytest / git diff / cargo check"| OneShot["ShellExecutor.run()<br/>净室环境 + 独立进程组 + 超时清场<br/>ANSI 清洗 + 大日志落盘"]
    Kind -->|"常驻服务 / 交互式 REPL<br/>dev server / python -i / psql / gdb"| Session["ManagedSession (Pipe / PTY)<br/>后台常驻 -> 返回 session_id<br/>按需 send_and_read() / close()"]
```

[`code/mini_harness/shell.py`](https://github.com/bigjar/build-agent-harness-from-scratch/blob/main/code/mini_harness/shell.py) 中的 `ManagedSession` 演示了持久化交互会话的最小异步骨架（`start()` → `send_and_read(line, timeout)` → 优雅 `SIGTERM` + 兜底 `SIGKILL` 的 `close()`）。在更复杂的真实终端交互中（如需要行缓冲立即刷新、密码提示或控制终端的 `ssh`/调试器），把底层标准 Pipe 替换为伪终端 **PTY（Python `pty.openpty()` / Rust `portable-pty`）** 即可无缝升级。

---

## 6.5 工业级对照：`codex-rs` 终端层里那些“只有踩过坑才会写”的细节

翻看工作区里的 `codex-rs/core/src/exec_env.rs` 与 `exec.rs`，还有两个极有意思的生产细节：
1. **注入链路追踪 ID**：在清理完宿主机敏感环境变量后，主动向子进程注入 `CODEX_SESSION_ID`、`CODEX_THREAD_ID`、`CODEX_TOOL_CALL_ID`——这样哪怕 Shell 里启动的测试脚本又去调用了内部微服务，分布式日志里也能顺着 ID 一眼串回是哪次 Agent 工具调用触发的！
2. **绝不信任子进程里的信息性环境变量**：`exec_env.rs` 专门注释提醒——`CODEX_PERMISSION_PROFILE` 仅供子进程读取展示，“子进程随时可以自己改写环境变量，绝不能拿它当作安全执行凭证！”真正裁决权限的永远是父进程与操作系统内核。

---

## 6.6 反模式与本章动手实验

### 四大 Shell 执行反模式
1. **直接透传宿主机 `os.environ`**：等于把你电脑上全部云密钥、数据库密码和 GitHub Token 暴露在 `env` 命令面前。
2. **用一次性超时命令去跑 `npm run dev` 或 `uvicorn`**：必卡死、必超时、还经常留下占端口的僵尸子进程。必须显式提供后台任务/持久化会话能力。
3. **不洗 ANSI 颜色码与 `\r` 进度条**：白白烧掉 20%–50% 的工具输出 Token，还把模型眼睛晃花。
4. **超时后直接 `return "Timed out"` 而不捞取残余日志**：把最关键的“卡在哪一步”线索丢进了黑洞。

### 本章动手实验
1. 运行 `PYTHONPATH=code pytest code/tests/test_part2_tools.py -k test_shell -v`，观察 ANSI 清洗、敏感环境变量剥离、大日志落盘与 `ManagedSession` 交互通信的完整验证；
2. 思考题：如果在 `ShellExecutor.run()` 中某个命令疯狂打印死循环 `while true; do echo A; done`，在到达 15 秒超时之前，`proc.communicate()` 可能会把几百 MB 全部读进 Python 内存引发 OOM！你会怎么用异步分块读取（`stdout.read(4096)` + 内存字节上限）把这个问题彻底堵死？

至此，第二篇「工具系统与代码操控引擎」全面完工！我们的 Agent 已经能看、能搜、能事务性改代码、还能在净室环境里稳健跑命令。可一旦任务从 3 步拉长到 35 步，新的大敌悄然降临：**上下文窗口越来越臃肿、费用越滚越贵、模型跑到第 25 步开始“老年痴呆”**。下一篇，我们正式杀入 Agent Harness 最精妙的核心战场——**上下文工程、两级压缩回溯与抗投毒长期记忆**！
