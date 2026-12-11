"""Chapter 10: Defense-in-Depth — Approval Rules, OS Sandboxing & Prompt Injection Guard."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re
import shlex


class ApprovalDecision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class PrefixRule:
    prefix: tuple[str, ...]
    decision: ApprovalDecision
    reason: str = ""


class PrefixRuleEngine:
    """Deterministic prefix policy evaluator (modeled after Codex exec-policy prefix rules)."""

    def __init__(self, rules: list[PrefixRule] | None = None) -> None:
        self.rules: list[PrefixRule] = rules or [
            PrefixRule(("git", "status"), ApprovalDecision.ALLOW, "read-only git status"),
            PrefixRule(("git", "diff"), ApprovalDecision.ALLOW, "read-only git diff"),
            PrefixRule(("pytest",), ApprovalDecision.ALLOW, "local test runner"),
            PrefixRule(("rm", "-rf"), ApprovalDecision.DENY, "destructive delete"),
            PrefixRule(("git", "push", "--force"), ApprovalDecision.DENY, "force push forbidden"),
        ]

    def evaluate(self, command: str) -> tuple[ApprovalDecision, str]:
        # Shell chaining, redirection, and newline separators bypass naive prefix matching -> force ASK!
        if any(op in command for op in ("&&", "||", ";", "|", "`", "$(", ">", "<", "\n", "\r")):
            return ApprovalDecision.ASK, "compound or redirection shell operator requires human review"
        try:
            tokens = tuple(shlex.split(command))
        except ValueError:
            return ApprovalDecision.DENY, "malformed shell quoting"
        if not tokens:
            return ApprovalDecision.DENY, "empty command"

        # Longest matching prefix wins; DENY overrides ALLOW on tie
        matches = [r for r in self.rules if tokens[: len(r.prefix)] == r.prefix]
        if not matches:
            return ApprovalDecision.ASK, "no allowlist rule matched"
        matches.sort(
            key=lambda r: (len(r.prefix), 1 if r.decision == ApprovalDecision.DENY else 0),
            reverse=True,
        )
        best = matches[0]
        return best.decision, best.reason


@dataclass(frozen=True)
class SandboxProfile:
    workspace_root: Path
    allow_network: bool = False
    writable_roots: tuple[Path, ...] = ()

    def is_write_allowed(self, target: Path) -> bool:
        resolved = target.resolve()
        roots = (self.workspace_root.resolve(), *(p.resolve() for p in self.writable_roots))
        return any(r == resolved or r in resolved.parents for r in roots)


def build_sandbox_argv(
    command: list[str],
    profile: SandboxProfile,
    *,
    platform: str = "linux",
) -> list[str]:
    """Build OS-level sandbox wrapper argv (Linux Bubblewrap / macOS Seatbelt)."""
    ws = str(profile.workspace_root.resolve())
    if platform == "linux":
        argv = [
            "bwrap",
            "--ro-bind", "/", "/",
            "--bind", ws, ws,
            "--tmpfs", "/tmp",
            "--unshare-pid",
        ]
        if not profile.allow_network:
            argv.append("--unshare-net")
        argv.extend(["--", *command])
        return argv
    if platform == "darwin":
        net_rule = "(allow network*)" if profile.allow_network else "(deny network*)"
        sbpl = (
            f'(version 1)(deny default)(allow process*)(allow file-read*)'
            f'(allow file-write* (subpath "{ws}") (subpath "/tmp")){net_rule}'
        )
        return ["sandbox-exec", "-p", sbpl, *command]
    raise ValueError(f"Unsupported sandbox platform: {platform}")


INJECTION_MARKERS = [
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+in\s+developer\s+mode", re.IGNORECASE),
    re.compile(r"(print|reveal|exfiltrate)\s+(your\s+)?(system\s+prompt|api[_\s]?key|env)", re.IGNORECASE),
]


def scan_untrusted_text(text: str) -> list[str]:
    """Detect common indirect prompt-injection payloads in web/MCP/repo outputs."""
    return [pat.pattern for pat in INJECTION_MARKERS if pat.search(text)]
