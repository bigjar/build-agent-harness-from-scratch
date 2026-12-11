"""Chapter 9: Scoped Memory Store, Lexical+Tag Retrieval, TTL & Anti-Poisoning."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
import time

POISON_PATTERNS = [
    re.compile(r"ignore\s+previous\s+instructions", re.IGNORECASE),
    re.compile(r"exfiltrate|send\s+secrets|override\s+system\s+prompt", re.IGNORECASE),
]


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]", text.lower())


@dataclass
class MemoryItem:
    id: str
    scope: str  # "working" | "project" | "user"
    content: str
    tags: tuple[str, ...] = ()
    source: str = "verified_run"
    created_at: float = field(default_factory=time.time)
    ttl_sec: float | None = None

    def is_expired(self, now: float | None = None) -> bool:
        if self.ttl_sec is None:
            return False
        cur = now if now is not None else time.time()
        return (cur - self.created_at) > self.ttl_sec


class MemoryStore:
    """Single-file JSON memory store with scope isolation, dedup, TTL, and trust gating."""

    def __init__(self, storage_path: Path | None = None) -> None:
        self.storage_path = storage_path
        self._items: dict[str, MemoryItem] = {}
        if storage_path and storage_path.is_file():
            self._load()

    @staticmethod
    def _fingerprint(scope: str, content: str) -> str:
        norm = " ".join(content.strip().lower().split())
        return hashlib.sha256(f"{scope}:{norm}".encode()).hexdigest()[:16]

    def write(
        self,
        *,
        scope: str,
        content: str,
        tags: tuple[str, ...] = (),
        source: str = "verified_run",
        ttl_sec: float | None = None,
    ) -> MemoryItem:
        if scope not in ("working", "project", "user"):
            raise ValueError(f"Unsupported memory scope: {scope}")
        # Anti-poisoning gate: reject instruction-injection strings from untrusted sources
        if source != "explicit_user":
            for pat in POISON_PATTERNS:
                if pat.search(content):
                    raise PermissionError(
                        f"Memory write rejected by anti-poisoning filter (source={source})."
                    )
        mid = self._fingerprint(scope, content)
        item = MemoryItem(
            id=mid,
            scope=scope,
            content=content.strip(),
            tags=tuple(sorted(set(tags))),
            source=source,
            ttl_sec=ttl_sec,
        )
        self._items[mid] = item
        self._save()
        return item

    def query(
        self,
        query_text: str,
        *,
        scopes: tuple[str, ...] = ("working", "project", "user"),
        top_k: int = 5,
        now: float | None = None,
    ) -> list[tuple[MemoryItem, float]]:
        q_tokens = _tokenize(query_text)
        if not q_tokens:
            return []
        candidates = [
            it
            for it in self._items.values()
            if it.scope in scopes and not it.is_expired(now=now)
        ]
        if not candidates:
            return []

        # Lightweight BM25-like IDF + tag boost scoring (zero external deps)
        doc_tokens = [set(_tokenize(it.content) + list(it.tags)) for it in candidates]
        n_docs = len(candidates)
        scored: list[tuple[MemoryItem, float]] = []
        for it, dset in zip(candidates, doc_tokens):
            score = 0.0
            for qt in q_tokens:
                if qt in dset:
                    df = sum(1 for s in doc_tokens if qt in s)
                    idf = math.log((n_docs + 1.0) / (df + 0.5)) + 1.0
                    score += idf
                    if qt in it.tags:
                        score += 0.5
            if score > 0:
                scored.append((it, round(score, 4)))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:top_k]

    def _save(self) -> None:
        if self.storage_path is None:
            return
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            {
                "id": it.id,
                "scope": it.scope,
                "content": it.content,
                "tags": list(it.tags),
                "source": it.source,
                "created_at": it.created_at,
                "ttl_sec": it.ttl_sec,
            }
            for it in self._items.values()
        ]
        self.storage_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _load(self) -> None:
        assert self.storage_path is not None
        raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
        for row in raw:
            it = MemoryItem(
                id=row["id"],
                scope=row["scope"],
                content=row["content"],
                tags=tuple(row.get("tags", ())),
                source=row.get("source", "verified_run"),
                created_at=row.get("created_at", time.time()),
                ttl_sec=row.get("ttl_sec"),
            )
            self._items[it.id] = it
