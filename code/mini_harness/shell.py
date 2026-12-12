"""Chapter 6: Shell Execution Engine, Static Risk Analyzer, Spill-to-Disk & Sessions."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import re
import signal
import time
import uuid

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
SAFE_INHERITED_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "TMPDIR")
NON_INTERACTIVE_ENV_OVERRIDES = {
    "CI": "true",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
    "NO_COLOR": "1",
}


def strip_ansi_and_progress(text: str) -> str:
    """Remove ANSI color escapes and collapse carriage-return (`\\r`) progress bars.

    Prevents tools like pip/cargo/docker from inflating 5 real lines into 2,000
    token-wasting progress frames.
    """
    no_ansi = ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n")
    cleaned_lines: list[str] = []
    for raw_line in no_ansi.split("\n"):
        # Carriage returns overwrite the current terminal line; keep only the final frame
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p]
            cleaned_lines.append(parts[-1] if parts else "")
        else:
            cleaned_lines.append(raw_line)
    return "\n".join(cleaned_lines)


def build_safe_shell_env(
    source_env: dict[str, str] | None = None,
    *,
    extra_allow: tuple[str, ...] = (),
) -> dict[str, str]:
    """Allowlist-only child environment builder (prevents leaking AWS/OpenAI/GitHub keys)."""
    src = source_env if source_env is not None else dict(os.environ)
    allowed = set(SAFE_INHERITED_ENV_KEYS) | set(extra_allow)
    env = {k: v for k, v in src.items() if k in allowed}
    env.update(NON_INTERACTIVE_ENV_OVERRIDES)
    return env


DANGEROUS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-rf\b"), "recursive force delete"),
    (re.compile(r"\bgit\s+push\s+.*--force\b|\bgit\s+reset\s+--hard\b"), "destructive git history op"),
    (re.compile(r"\bmkfs\b|\bdd\s+if="), "raw disk overwrite"),
    (re.compile(r"curl\b.*\|\s*(sh|bash|zsh)\b"), "remote pipe-to-shell execution"),
    (re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\};:"), "fork bomb"),
]


@dataclass(frozen=True)
class CommandRisk:
    level: str  # "safe" | "caution" | "blocked"
    reasons: tuple[str, ...] = ()


def analyze_command_risk(command: str) -> CommandRisk:
    reasons = [label for pat, label in DANGEROUS_PATTERNS if pat.search(command)]
    if reasons:
        return CommandRisk(level="blocked", reasons=tuple(reasons))
    if any(tok in command for tok in ("sudo ", "chmod ", "chown ", "git push")):
        return CommandRisk(level="caution", reasons=("elevated or remote side effect",))
    return CommandRisk(level="safe")


@dataclass(frozen=True)
class ShellResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    spilled_log_path: str | None = None

    def format_for_model(self) -> str:
        parts = [f"exit_code={self.exit_code} duration_ms={self.duration_ms}"]
        if self.timed_out:
            parts.append("status=TIMED_OUT")
        if self.spilled_log_path:
            parts.append(f"full_log={self.spilled_log_path}")
        body = " | ".join(parts)
        if self.stdout:
            body += f"\n--- stdout ---\n{self.stdout}"
        if self.stderr:
            body += f"\n--- stderr ---\n{self.stderr}"
        return body


def _spill_if_large(
    text: str, *, max_inline_chars: int, spill_dir: Path | None, label: str
) -> tuple[str, str | None]:
    if len(text) <= max_inline_chars:
        return text, None
    log_path: str | None = None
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


class ShellExecutor:
    """Executes shell commands with static risk checks, timeout, and large-output spilling."""

    def __init__(
        self,
        cwd: Path,
        *,
        spill_dir: Path | None = None,
        max_inline_chars: int = 4000,
        block_dangerous: bool = True,
    ) -> None:
        self.cwd = cwd.resolve()
        self.spill_dir = spill_dir
        self.max_inline_chars = max_inline_chars
        self.block_dangerous = block_dangerous

    async def run(self, command: str, *, timeout_sec: float = 15.0) -> ShellResult:
        risk = analyze_command_risk(command)
        if self.block_dangerous and risk.level == "blocked":
            raise PermissionError(
                f"Blocked dangerous command ({', '.join(risk.reasons)}): {command}"
            )

        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(self.cwd),
            env=build_safe_shell_env(),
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
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                proc.kill()
            out_b, err_b = await proc.communicate()

        dur = int((time.monotonic() - t0) * 1000)
        stdout_raw = strip_ansi_and_progress(out_b.decode("utf-8", errors="replace"))
        stderr_raw = strip_ansi_and_progress(err_b.decode("utf-8", errors="replace"))
        stdout_s, spilled_out = _spill_if_large(
            stdout_raw,
            max_inline_chars=self.max_inline_chars,
            spill_dir=self.spill_dir,
            label="stdout",
        )
        stderr_s, spilled_err = _spill_if_large(
            stderr_raw,
            max_inline_chars=self.max_inline_chars,
            spill_dir=self.spill_dir,
            label="stderr",
        )
        return ShellResult(
            exit_code=-1 if timed_out else (proc.returncode or 0),
            stdout=stdout_s,
            stderr=stderr_s,
            duration_ms=dur,
            timed_out=timed_out,
            spilled_log_path=spilled_out or spilled_err,
        )


class ManagedSession:
    """Persistent interactive subprocess session (stdin/stdout streaming for REPLs/servers)."""

    def __init__(self, command: str, cwd: Path) -> None:
        self.command = command
        self.cwd = cwd
        self._proc: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_shell(
            self.command,
            cwd=str(self.cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    async def send_and_read(self, line: str, *, timeout_sec: float = 2.0) -> str:
        assert self._proc is not None and self._proc.stdin and self._proc.stdout
        self._proc.stdin.write((line.rstrip("\n") + "\n").encode("utf-8"))
        await self._proc.stdin.drain()
        raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=timeout_sec)
        return raw.decode("utf-8", errors="replace")

    async def close(self) -> int:
        if self._proc is None:
            return 0
        if self._proc.stdin and not self._proc.stdin.is_closing():
            self._proc.stdin.close()
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        return self._proc.returncode or 0
