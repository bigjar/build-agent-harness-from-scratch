"""Chapter 5: Line-numbered File Reading, Code Search, Search-Replace & Fuzzy apply_patch."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re


class EditConflictError(RuntimeError):
    """Raised when a file changed on disk since the agent last read it, or hunk cannot match."""


def _resolve_within(root: Path, rel_path: str) -> Path:
    root_resolved = root.resolve()
    target = (root_resolved / rel_path).resolve()
    if root_resolved != target and root_resolved not in target.parents:
        raise PermissionError(f"Path '{rel_path}' escapes workspace root '{root_resolved}'.")
    return target


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def read_file_numbered(
    root: Path,
    rel_path: str,
    *,
    start_line: int = 1,
    end_line: int | None = None,
) -> tuple[str, str]:
    """Read a file with 1-based line numbers and return (formatted_text, sha256_digest)."""
    target = _resolve_within(root, rel_path)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {rel_path}")
    raw_text = target.read_text(encoding="utf-8")
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]
    lines = raw_text.splitlines()
    start = max(1, start_line)
    end = min(len(lines), end_line) if end_line is not None else len(lines)
    numbered = [f"{i:4d} | {lines[i - 1]}" for i in range(start, end + 1)]
    header = f"# {rel_path} (lines {start}-{end} of {len(lines)}, digest={digest})"
    return header + "\n" + "\n".join(numbered), digest


def grep_workspace(
    root: Path,
    pattern: str,
    *,
    glob: str = "**/*",
    max_matches: int = 50,
) -> str:
    """Pure-Python regex search returning compact file:line:text hits."""
    regex = re.compile(pattern)
    root_resolved = root.resolve()
    hits: list[str] = []
    for path in sorted(root_resolved.glob(glob)):
        if not path.is_file() or any(p.startswith(".") for p in path.relative_to(root_resolved).parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        rel = path.relative_to(root_resolved)
        for lineno, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                hits.append(f"{rel}:{lineno}: {line.strip()[:160]}")
                if len(hits) >= max_matches:
                    hits.append(f"... [reached max_matches={max_matches}; refine pattern]")
                    return "\n".join(hits)
    return "\n".join(hits) if hits else f"No matches for pattern: {pattern}"


def search_and_replace(
    root: Path,
    rel_path: str,
    old_text: str,
    new_text: str,
    *,
    expected_digest: str | None = None,
    allow_multiple: bool = False,
) -> str:
    """Safe exact search-and-replace with optimistic concurrency digest check."""
    if not old_text:
        raise EditConflictError("old_text must be non-empty.")
    target = _resolve_within(root, rel_path)
    content = target.read_text(encoding="utf-8")
    current_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    if expected_digest is not None and current_digest != expected_digest:
        raise EditConflictError(
            f"Stale digest for {rel_path}: expected {expected_digest}, got {current_digest}. Re-read first."
        )
    count = content.count(old_text)
    if count == 0:
        raise EditConflictError(
            f"Target snippet not found in {rel_path}. Re-read surrounding lines and retry."
        )
    if count > 1 and not allow_multiple:
        raise EditConflictError(
            f"Target snippet matched {count} locations in {rel_path}; include more context lines to disambiguate."
        )
    updated = content.replace(old_text, new_text) if allow_multiple else content.replace(old_text, new_text, 1)
    target.write_text(updated, encoding="utf-8")
    new_digest = hashlib.sha256(updated.encode("utf-8")).hexdigest()[:16]
    return f"Updated {rel_path} ({count} replacement(s), new digest={new_digest})."


@dataclass
class PatchHunk:
    old_lines: list[str]
    new_lines: list[str]
    anchor: str = ""  # Optional @@ header hint (e.g. 'def greet(name):')


def _parse_mini_patch(patch_text: str) -> list[tuple[str, str, list[PatchHunk], str | None]]:
    """Parse Codex-style *** Begin Patch / Update / Add / Delete / Move to blocks."""
    lines = patch_text.splitlines()
    ops: list[tuple[str, str, list[PatchHunk], str | None]] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line in ("*** Begin Patch", "*** End Patch", ""):
            i += 1
            continue
        if line.startswith("*** Add File: "):
            path = line.removeprefix("*** Add File: ").strip()
            i += 1
            added: list[str] = []
            while i < len(lines) and not lines[i].startswith("*** "):
                added.append(lines[i][1:] if lines[i].startswith("+") else lines[i])
                i += 1
            ops.append(("add", path, [PatchHunk(old_lines=[], new_lines=added)], None))
        elif line.startswith("*** Delete File: "):
            path = line.removeprefix("*** Delete File: ").strip()
            ops.append(("delete", path, [], None))
            i += 1
        elif line.startswith("*** Update File: "):
            path = line.removeprefix("*** Update File: ").strip()
            i += 1
            move_to: str | None = None
            if i < len(lines) and lines[i].startswith("*** Move to: "):
                move_to = lines[i].removeprefix("*** Move to: ").strip()
                i += 1
            hunks: list[PatchHunk] = []
            cur_old: list[str] = []
            cur_new: list[str] = []
            cur_anchor = ""
            in_hunk = False
            while i < len(lines) and not lines[i].startswith("*** "):
                raw = lines[i]
                if raw.startswith("@@"):
                    if in_hunk:
                        hunks.append(PatchHunk(cur_old, cur_new, cur_anchor))
                        cur_old, cur_new = [], []
                    cur_anchor = raw[2:].strip()
                    in_hunk = True
                elif raw.startswith(" "):
                    in_hunk = True
                    cur_old.append(raw[1:])
                    cur_new.append(raw[1:])
                elif raw.startswith("-"):
                    in_hunk = True
                    cur_old.append(raw[1:])
                elif raw.startswith("+"):
                    in_hunk = True
                    cur_new.append(raw[1:])
                i += 1
            if in_hunk:
                hunks.append(PatchHunk(cur_old, cur_new, cur_anchor))
            ops.append(("update", path, hunks, move_to))
        else:
            raise EditConflictError(f"Unrecognized patch directive: {lines[i]}")
    return ops


def _find_hunk_index(file_lines: list[str], needle: list[str], *, start: int = 0) -> int:
    """Three-tier matcher starting from forward cursor `start`: exact -> rstrip -> strip."""
    n = len(needle)
    if n == 0:
        return start
    if n > len(file_lines):
        raise EditConflictError(f"Patch hunk ({n} lines) is longer than target file ({len(file_lines)} lines).")
    begin = min(start, max(0, len(file_lines) - n))
    # Pass 1: exact match
    for idx in range(begin, len(file_lines) - n + 1):
        if file_lines[idx : idx + n] == needle:
            return idx
    # Pass 2: trailing whitespace tolerant
    needle_r = [s.rstrip() for s in needle]
    for idx in range(begin, len(file_lines) - n + 1):
        if [s.rstrip() for s in file_lines[idx : idx + n]] == needle_r:
            return idx
    # Pass 3: surrounding whitespace tolerant
    needle_s = [s.strip() for s in needle]
    for idx in range(begin, len(file_lines) - n + 1):
        if [s.strip() for s in file_lines[idx : idx + n]] == needle_s:
            return idx
    raise EditConflictError(f"Could not locate patch hunk starting with: {needle[0]!r}")


def apply_patch(root: Path, patch_text: str) -> str:
    """Atomically validate and apply a multi-file Codex-style unified patch."""
    ops = _parse_mini_patch(patch_text)
    if not ops:
        raise EditConflictError("Empty patch: no file operations found.")

    # Phase 1: compute all resulting file states in memory (transactional rollback on error)
    staged_writes: dict[Path, str | None] = {}
    summary: list[str] = []

    for kind, rel_path, hunks, move_to in ops:
        target = _resolve_within(root, rel_path)
        if kind == "add":
            staged_writes[target] = "\n".join(hunks[0].new_lines) + "\n"
            summary.append(f"A {rel_path}")
        elif kind == "delete":
            if not target.exists():
                raise EditConflictError(f"Cannot delete missing file: {rel_path}")
            staged_writes[target] = None
            summary.append(f"D {rel_path}")
        elif kind == "update":
            if target in staged_writes:
                if staged_writes[target] is None:
                    raise EditConflictError(f"Cannot update file deleted earlier in patch: {rel_path}")
                cur_text = staged_writes[target]
            else:
                if not target.is_file():
                    raise EditConflictError(f"Cannot update missing file: {rel_path}")
                cur_text = target.read_text(encoding="utf-8")
            trailing_nl = cur_text.endswith("\n")
            file_lines = cur_text.splitlines()
            cursor = 0
            for hunk in hunks:
                # If @@ anchor header is given (e.g. '@@ def foo():'), jump cursor past it first
                if hunk.anchor:
                    for a_idx in range(cursor, len(file_lines)):
                        if hunk.anchor in file_lines[a_idx]:
                            cursor = a_idx
                            break
                pos = _find_hunk_index(file_lines, hunk.old_lines, start=cursor)
                file_lines = (
                    file_lines[:pos] + hunk.new_lines + file_lines[pos + len(hunk.old_lines) :]
                )
                cursor = pos + len(hunk.new_lines)
            new_content = "\n".join(file_lines) + ("\n" if trailing_nl else "")
            if move_to:
                dest = _resolve_within(root, move_to)
                staged_writes[target] = None
                staged_writes[dest] = new_content
                summary.append(f"R {rel_path} -> {move_to}")
            else:
                staged_writes[target] = new_content
                summary.append(f"M {rel_path}")

    # Phase 2: commit atomically after every hunk validated
    for path, content in staged_writes.items():
        if content is None:
            if path.exists():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    return "Applied patch:\n" + "\n".join(summary)
