"""Chapter 16: Personal Cloud Agent — Triggers, Async Suspend/Resume HITL & Budget Breaker."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
from pathlib import Path
import time
import uuid


@dataclass(frozen=True)
class TriggerEvent:
    """Unified wakeup envelope from IM/Web, GitHub/Ops Webhooks, or Cron schedules."""

    source: str  # "im" | "webhook" | "cron"
    project: str
    prompt: str
    idempotency_key: str
    sender: str = "owner"
    requested_command: str | None = None
    timestamp: float = field(default_factory=time.time)


def verify_webhook_signature(secret: str, raw_body: bytes, signature_header: str) -> bool:
    """Constant-time HMAC-SHA256 verification (compatible with GitHub X-Hub-Signature-256)."""
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


class TriggerDeduplicator:
    """Prevents retried webhooks or flaky mobile clients from launching duplicate agent runs."""

    def __init__(self, *, max_keys: int = 1000) -> None:
        self.max_keys = max_keys
        self._seen: dict[str, float] = {}

    def accept(self, key: str, *, now: float | None = None) -> bool:
        if key in self._seen:
            return False
        cur = now if now is not None else time.time()
        self._seen[key] = cur
        if len(self._seen) > self.max_keys:
            oldest = min(self._seen, key=self._seen.get)  # type: ignore[arg-type]
            self._seen.pop(oldest, None)
        return True


class BudgetCircuitBreaker:
    """Hard USD spending guard so a 3 AM cron doom-loop can never drain a personal card."""

    def __init__(
        self,
        *,
        hourly_limit_usd: float = 2.0,
        daily_limit_usd: float = 10.0,
        max_cron_runs_per_day: int = 24,
    ) -> None:
        self.hourly_limit_usd = hourly_limit_usd
        self.daily_limit_usd = daily_limit_usd
        self.max_cron_runs_per_day = max_cron_runs_per_day
        self._spend_log: list[tuple[float, float]] = []  # (ts, usd)
        self._cron_runs: list[float] = []

    def _window_sum(self, window_sec: float, now: float) -> float:
        cutoff = now - window_sec
        return sum(cost for ts, cost in self._spend_log if ts >= cutoff)

    def check_allowed(self, *, source: str, estimated_usd: float = 0.0, now: float | None = None) -> tuple[bool, str]:
        cur = now if now is not None else time.time()
        hour_spent = self._window_sum(3600.0, cur)
        day_spent = self._window_sum(86400.0, cur)
        if hour_spent + estimated_usd > self.hourly_limit_usd:
            return False, f"hourly budget exceeded (${hour_spent:.2f}/${self.hourly_limit_usd:.2f})"
        if day_spent + estimated_usd > self.daily_limit_usd:
            return False, f"daily budget exceeded (${day_spent:.2f}/${self.daily_limit_usd:.2f})"
        if source == "cron":
            recent_cron = [ts for ts in self._cron_runs if ts >= cur - 86400.0]
            if len(recent_cron) >= self.max_cron_runs_per_day:
                return False, f"daily cron run cap reached ({self.max_cron_runs_per_day})"
        return True, "ok"

    def record(self, *, source: str, cost_usd: float, now: float | None = None) -> None:
        cur = now if now is not None else time.time()
        self._spend_log.append((cur, cost_usd))
        if source == "cron":
            self._cron_runs.append(cur)


@dataclass
class AsyncApprovalTicket:
    """Persisted checkpoint for cross-hour Suspend -> Mobile Approve -> Resume workflows."""

    ticket_id: str
    session_id: str
    project: str
    rollout_path: str
    pending_command: str
    reason: str
    status: str = "pending"  # "pending" | "approved" | "rejected" | "expired"
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 12 * 3600)
    resolved_by: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "ticket_id": self.ticket_id,
            "session_id": self.session_id,
            "project": self.project,
            "rollout_path": self.rollout_path,
            "pending_command": self.pending_command,
            "reason": self.reason,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "resolved_by": self.resolved_by,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "AsyncApprovalTicket":
        return cls(
            ticket_id=str(data["ticket_id"]),
            session_id=str(data["session_id"]),
            project=str(data["project"]),
            rollout_path=str(data["rollout_path"]),
            pending_command=str(data["pending_command"]),
            reason=str(data["reason"]),
            status=str(data.get("status", "pending")),
            created_at=float(data.get("created_at", 0.0)),  # type: ignore[arg-type]
            expires_at=float(data.get("expires_at", 0.0)),  # type: ignore[arg-type]
            resolved_by=str(data["resolved_by"]) if data.get("resolved_by") else None,
        )


class SuspendedApprovalStore:
    """Disk-backed store allowing a 2 AM agent to suspend, exit RAM, and resume at 9 AM."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._tickets: dict[str, AsyncApprovalTicket] = {}
        if self.path.is_file():
            self._load()

    def suspend(
        self,
        *,
        session_id: str,
        project: str,
        rollout_path: Path,
        pending_command: str,
        reason: str,
        ttl_sec: float = 12 * 3600,
        now: float | None = None,
    ) -> AsyncApprovalTicket:
        cur = now if now is not None else time.time()
        ticket = AsyncApprovalTicket(
            ticket_id=f"apr_{uuid.uuid4().hex[:10]}",
            session_id=session_id,
            project=project,
            rollout_path=str(rollout_path),
            pending_command=pending_command,
            reason=reason,
            created_at=cur,
            expires_at=cur + ttl_sec,
        )
        self._tickets[ticket.ticket_id] = ticket
        self._save()
        return ticket

    def resolve(
        self,
        ticket_id: str,
        *,
        approved: bool,
        approver: str = "owner",
        now: float | None = None,
    ) -> AsyncApprovalTicket:
        if ticket_id not in self._tickets:
            raise KeyError(f"Unknown approval ticket: {ticket_id}")
        cur = now if now is not None else time.time()
        ticket = self._tickets[ticket_id]
        if ticket.status != "pending":
            raise RuntimeError(f"Ticket '{ticket_id}' already resolved (status={ticket.status}).")
        if cur > ticket.expires_at:
            ticket.status = "expired"
            self._save()
            raise TimeoutError(f"Ticket '{ticket_id}' expired before approval.")
        ticket.status = "approved" if approved else "rejected"
        ticket.resolved_by = approver
        self._save()
        return ticket

    def get(self, ticket_id: str) -> AsyncApprovalTicket:
        return self._tickets[ticket_id]

    def _save(self) -> None:
        payload = [t.to_dict() for t in self._tickets.values()]
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def _load(self) -> None:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        for row in raw:
            t = AsyncApprovalTicket.from_dict(row)
            self._tickets[t.ticket_id] = t
