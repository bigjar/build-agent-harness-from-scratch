"""Chapter 12: Multi-Agent Orchestration — Subagents, Task DAG, Leases, Monitor & Worktrees."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import time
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


@dataclass
class TaskNode:
    """Shared DAG task node with explicit file ownership leases and handoff artifacts."""

    task_id: str
    title: str
    depends_on: tuple[str, ...] = ()
    owned_paths: tuple[str, ...] = ()
    owner: str | None = None
    status: str = "pending"  # "pending" | "in_progress" | "done" | "blocked"
    artifacts: list[str] = field(default_factory=list)
    review_rounds: int = 0
    updated_at: float = field(default_factory=time.time)


class SharedTaskBoard:
    """Coordinates parallel peer agents via dependency DAG + path ownership leases."""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskNode] = {}

    def add_task(self, node: TaskNode) -> None:
        if node.task_id in self._tasks:
            raise ValueError(f"Duplicate task_id: {node.task_id}")
        self._tasks[node.task_id] = node

    def get(self, task_id: str) -> TaskNode:
        return self._tasks[task_id]

    @staticmethod
    def _paths_overlap(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
        for pa in a:
            na = pa.rstrip("/")
            for pb in b:
                nb = pb.rstrip("/")
                if na == nb or na.startswith(nb + "/") or nb.startswith(na + "/"):
                    return True
        return False

    def _active_owned_paths(self, exclude_task_id: str | None = None) -> tuple[str, ...]:
        paths: list[str] = []
        for t in self._tasks.values():
            if t.status == "in_progress" and t.task_id != exclude_task_id:
                paths.extend(t.owned_paths)
        return tuple(paths)

    def ready_tasks(self) -> list[TaskNode]:
        """Return pending tasks whose dependencies are done AND whose path lease is free."""
        active_paths = self._active_owned_paths()
        ready: list[TaskNode] = []
        for t in self._tasks.values():
            if t.status != "pending":
                continue
            deps_done = all(
                dep in self._tasks and self._tasks[dep].status == "done"
                for dep in t.depends_on
            )
            if deps_done and not self._paths_overlap(t.owned_paths, active_paths):
                ready.append(t)
        return ready

    def claim(self, task_id: str, worker: str, *, now: float | None = None) -> TaskNode:
        node = self._tasks[task_id]
        if node.status != "pending":
            raise RuntimeError(f"Task '{task_id}' is not pending (status={node.status}).")
        missing_deps = [d for d in node.depends_on if self._tasks[d].status != "done"]
        if missing_deps:
            raise RuntimeError(f"Task '{task_id}' blocked by unfinished deps: {missing_deps}")
        active_paths = self._active_owned_paths(exclude_task_id=task_id)
        if self._paths_overlap(node.owned_paths, active_paths):
            raise RuntimeError(
                f"Path lease conflict for '{task_id}': {node.owned_paths} overlaps active {active_paths}"
            )
        node.owner = worker
        node.status = "in_progress"
        node.updated_at = now if now is not None else time.time()
        return node

    def complete(
        self,
        task_id: str,
        *,
        artifacts: tuple[str, ...] = (),
        now: float | None = None,
    ) -> TaskNode:
        node = self._tasks[task_id]
        node.status = "done"
        node.artifacts.extend(artifacts)
        node.updated_at = now if now is not None else time.time()
        return node

    def record_review_round(self, task_id: str, *, now: float | None = None) -> int:
        node = self._tasks[task_id]
        node.review_rounds += 1
        node.updated_at = now if now is not None else time.time()
        return node.review_rounds

    def topological_merge_order(self) -> list[str]:
        """Compute deterministic topological order for sequential Worktree integration."""
        visited: set[str] = set()
        visiting: set[str] = set()
        order: list[str] = []

        def dfs(tid: str) -> None:
            if tid in visited:
                return
            if tid in visiting:
                raise ValueError(f"Cycle detected in task board involving '{tid}'.")
            visiting.add(tid)
            for dep in self._tasks[tid].depends_on:
                dfs(dep)
            visiting.remove(tid)
            visited.add(tid)
            order.append(tid)

        for tid in sorted(self._tasks):
            dfs(tid)
        return order


@dataclass(frozen=True)
class StallAlert:
    kind: str  # "worker_stalled" | "review_ping_pong" | "budget_exceeded"
    target: str
    detail: str


class StallMonitor:
    """Deterministic watchdog that detects team deadlocks, review churn, and budget burn."""

    def __init__(
        self,
        *,
        stall_timeout_sec: float = 300.0,
        max_review_rounds: int = 3,
        max_team_tokens: int = 500_000,
    ) -> None:
        self.stall_timeout_sec = stall_timeout_sec
        self.max_review_rounds = max_review_rounds
        self.max_team_tokens = max_team_tokens

    def inspect(
        self,
        board: SharedTaskBoard,
        *,
        total_team_tokens: int = 0,
        now: float | None = None,
    ) -> list[StallAlert]:
        cur = now if now is not None else time.time()
        alerts: list[StallAlert] = []
        if total_team_tokens > self.max_team_tokens:
            alerts.append(
                StallAlert(
                    kind="budget_exceeded",
                    target="team",
                    detail=f"Team tokens {total_team_tokens} exceeded cap {self.max_team_tokens}.",
                )
            )
        for tid in board.topological_merge_order():
            node = board.get(tid)
            if node.status == "in_progress" and (cur - node.updated_at) > self.stall_timeout_sec:
                alerts.append(
                    StallAlert(
                        kind="worker_stalled",
                        target=node.owner or tid,
                        detail=f"Task '{tid}' idle for {int(cur - node.updated_at)}s.",
                    )
                )
            if node.review_rounds >= self.max_review_rounds and node.status != "done":
                alerts.append(
                    StallAlert(
                        kind="review_ping_pong",
                        target=tid,
                        detail=f"Task '{tid}' hit {node.review_rounds} review rounds; escalate to coordinator.",
                    )
                )
        return alerts
