"""Chapter 12: Multi-Agent Orchestration — Subagents, Worktree Plans & Fan-Out."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import uuid

from .loop import AgentLoop, LoopConfig
from .protocol import TurnResult, Usage
from .provider import ModelProvider
from .tools import ToolRegistry


@dataclass(frozen=True)
class SubagentSpec:
    role: str
    system_prompt: str
    allowed_tools: tuple[str, ...]
    max_steps: int = 8


@dataclass(frozen=True)
class SubagentReport:
    subagent_id: str
    role: str
    status: str
    summary: str
    steps: int
    usage: Usage


class AgentMailbox:
    """Typed in-memory message bus between parent coordinator and subagents."""

    def __init__(self) -> None:
        self._boxes: dict[str, list[dict[str, str]]] = {}

    def send(self, sender: str, recipient: str, body: str) -> None:
        self._boxes.setdefault(recipient, []).append({"from": sender, "body": body})

    def receive(self, recipient: str) -> list[dict[str, str]]:
        return self._boxes.pop(recipient, [])


class SubagentOrchestrator:
    """Runs isolated subagents with scoped tools and fresh context windows.

    Core benefit: subagent exploration noise (reading 20 files) stays inside the
    subagent's disposable context; only a crisp final summary returns to parent.
    """

    def __init__(
        self,
        provider_factory: Callable[[], ModelProvider],
        parent_registry: ToolRegistry,
        mailbox: AgentMailbox | None = None,
    ) -> None:
        self.provider_factory = provider_factory
        self.parent_registry = parent_registry
        self.mailbox = mailbox or AgentMailbox()

    def _scoped_registry(self, allowed: tuple[str, ...]) -> ToolRegistry:
        reg = ToolRegistry()
        for name in allowed:
            spec = self.parent_registry.get(name)
            if spec is not None:
                reg.register(spec)
        return reg

    async def run_subagent(self, spec: SubagentSpec, task: str) -> SubagentReport:
        sid = f"{spec.role.lower().replace(' ', '-')}-{uuid.uuid4().hex[:6]}"
        loop = AgentLoop(
            provider=self.provider_factory(),
            registry=self._scoped_registry(spec.allowed_tools),
            config=LoopConfig(max_steps=spec.max_steps, system_prompt=spec.system_prompt),
        )
        res: TurnResult = await loop.run_turn(task)
        self.mailbox.send(sender=sid, recipient="coordinator", body=res.final_text)
        return SubagentReport(
            subagent_id=sid,
            role=spec.role,
            status=res.status,
            summary=res.final_text,
            steps=res.steps,
            usage=res.usage,
        )

    async def fan_out(
        self, jobs: list[tuple[SubagentSpec, str]], *, max_concurrency: int = 4
    ) -> list[SubagentReport]:
        sem = asyncio.Semaphore(max_concurrency)

        async def _run_one(spec: SubagentSpec, task: str) -> SubagentReport:
            async with sem:
                return await self.run_subagent(spec, task)

        return list(await asyncio.gather(*(_run_one(s, t) for s, t in jobs)))


@dataclass(frozen=True)
class WorktreePlan:
    worker_name: str
    branch_name: str
    worktree_path: Path
    create_cmd: tuple[str, ...]
    cleanup_cmd: tuple[str, ...]


def plan_git_worktree(repo_root: Path, worker_name: str, base_ref: str = "HEAD") -> WorktreePlan:
    """Generate deterministic git worktree isolation commands for parallel code-editing workers."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in worker_name)
    branch = f"agent/{safe}"
    wt_path = repo_root.resolve().parent / f"{repo_root.name}-wt-{safe}"
    return WorktreePlan(
        worker_name=worker_name,
        branch_name=branch,
        worktree_path=wt_path,
        create_cmd=("git", "worktree", "add", "-b", branch, str(wt_path), base_ref),
        cleanup_cmd=("git", "worktree", "remove", "--force", str(wt_path)),
    )
