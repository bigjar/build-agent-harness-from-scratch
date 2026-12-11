"""Chapter 14: Harness Evals, Pass@k Metrics & RLVR/GRPO Trajectory Flywheel."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from typing import Any

from .protocol import TurnResult


@dataclass(frozen=True)
class EvalTask:
    task_id: str
    prompt: str
    expected_substrings: tuple[str, ...] = ()
    max_allowed_steps: int = 12


@dataclass(frozen=True)
class EvalOutcome:
    task_id: str
    passed: bool
    reward: float
    steps: int
    total_tokens: int
    cache_hit_rate: float
    failure_reason: str = ""
    trajectory: list[dict[str, Any]] = field(default_factory=list)


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased estimator of pass@k from Codex/HumanEval paper: 1 - C(n-c, k) / C(n, k)."""
    if n < k or k <= 0:
        raise ValueError("Require n >= k > 0")
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))


class DeterministicGrader:
    """Verifiable reward grader: checks concrete assertions & step budgets."""

    def grade(self, task: EvalTask, result: TurnResult) -> EvalOutcome:
        missing = [s for s in task.expected_substrings if s not in result.final_text]
        within_budget = result.steps <= task.max_allowed_steps
        passed = result.status == "completed" and not missing and within_budget
        reason = ""
        if result.status != "completed":
            reason = f"status={result.status}"
        elif missing:
            reason = f"missing_expected={missing}"
        elif not within_budget:
            reason = f"steps={result.steps} > {task.max_allowed_steps}"

        return EvalOutcome(
            task_id=task.task_id,
            passed=passed,
            reward=1.0 if passed else 0.0,
            steps=result.steps,
            total_tokens=result.usage.total_tokens,
            cache_hit_rate=round(result.usage.cache_hit_rate, 4),
            failure_reason=reason,
            trajectory=[m.to_dict() for m in result.messages],
        )


AgentRunnerFn = Callable[[EvalTask], Awaitable[TurnResult]]


async def run_eval_suite(
    tasks: list[EvalTask],
    runner: AgentRunnerFn,
    grader: DeterministicGrader | None = None,
) -> dict[str, Any]:
    g = grader or DeterministicGrader()
    outcomes: list[EvalOutcome] = []
    for task in tasks:
        res = await runner(task)
        outcomes.append(g.grade(task, res))
    total = len(outcomes)
    passed = sum(1 for o in outcomes if o.passed)
    avg_steps = round(sum(o.steps for o in outcomes) / total, 2) if total else 0.0
    avg_tokens = round(sum(o.total_tokens for o in outcomes) / total, 1) if total else 0.0
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "avg_steps": avg_steps,
        "avg_tokens": avg_tokens,
        "outcomes": outcomes,
    }


def export_rlvr_trajectories(outcomes: list[EvalOutcome], out_path: Path) -> int:
    """Export graded agent trajectories into JSONL ready for SFT/DPO/GRPO post-training."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with out_path.open("w", encoding="utf-8") as fh:
        for o in outcomes:
            record = {
                "task_id": o.task_id,
                "reward": o.reward,
                "passed": o.passed,
                "steps": o.steps,
                "messages": o.trajectory,
            }
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            count += 1
    return count
