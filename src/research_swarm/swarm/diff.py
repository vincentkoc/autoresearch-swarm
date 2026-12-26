"""Shared safe-path and unified-diff helpers for operators, backends, and CLI."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_METADATA_PREFIXES = ("diff --git ", "index ", "old mode ", "new mode ")


class DiffError(ValueError):
    """A unified diff is malformed or cannot be applied to the target files."""


def validate_relative_path(path: str) -> str:
    """Validate and normalize a safe POSIX relative source path."""
    target = PurePosixPath(path)
    if (
        not path
        or not target.parts
        or target.is_absolute()
        or ".." in target.parts
        or "\\" in path
        or any(c.isspace() or ord(c) < 32 for c in path)
    ):
        raise ValueError(f"expected a safe relative source path, got {path!r}")
    return target.as_posix()


def load_repo_file(repo_dir: Path, rel_path: str) -> str:
    """Read one relative file strictly contained inside repo_dir."""
    root = repo_dir.resolve()
    resolved = (root / PurePosixPath(rel_path)).resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError(f"source path {rel_path!r} does not exist inside repo_dir")
    return resolved.read_text(encoding="utf-8")


def resolve_revision(base_files: Mapping[str, str], repo_dir: Path | None) -> str:
    """Resolve a git HEAD revision when available, falling back to a content SHA-256."""
    if repo_dir is not None:
        resolved_dir = repo_dir.resolve()
        git_env = {
            **os.environ,
            "GIT_CEILING_DIRECTORIES": str(resolved_dir.parent),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=resolved_dir,
                env=git_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    digest = hashlib.sha256()
    for rel in sorted(base_files):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(base_files[rel].encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def parse_diff_header_path(line: str, prefix: str, strip_prefix: str) -> str:
    """Extract a path from a unified diff --- or +++ header line."""
    if not line.startswith(prefix):
        raise DiffError("malformed unified diff header")
    raw = line[len(prefix) :].rstrip("\r\n").split("\t", 1)[0]
    if raw.startswith(strip_prefix):
        raw = raw[len(strip_prefix) :]
    return raw


def _consume_hunk(lines: Sequence[str], idx: int) -> tuple[int, int, int, list[tuple[str, str]]]:
    """Parse one unified diff hunk starting at lines[idx]."""
    match = HUNK_HEADER.match(lines[idx])
    if match is None:
        raise DiffError("malformed unified diff hunk header")
    old_start = int(match.group(1))
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    idx += 1

    entries: list[tuple[str, str]] = []
    seen_old = 0
    seen_new = 0
    while seen_old < old_count or seen_new < new_count:
        if idx >= len(lines):
            raise DiffError("truncated unified diff hunk")
        raw_line = lines[idx]
        idx += 1
        if raw_line.startswith("\\ No newline at end of file"):
            if not entries:
                raise DiffError("unexpected no-newline marker in diff")
            prev_tag, prev_content = entries[-1]
            if prev_content.endswith("\n"):
                entries[-1] = (prev_tag, prev_content[:-1])
            continue
        if not raw_line or raw_line[0] not in (" ", "-", "+"):
            raise DiffError("invalid line prefix in unified diff hunk")
        tag = raw_line[0]
        content = raw_line[1:]
        entries.append((tag, content))
        if tag in (" ", "-"):
            seen_old += 1
        if tag in (" ", "+"):
            seen_new += 1
    if idx < len(lines) and lines[idx].startswith("\\ No newline at end of file"):
        if not entries:
            raise DiffError("unexpected no-newline marker in diff")
        prev_tag, prev_content = entries[-1]
        if prev_content.endswith("\n"):
            entries[-1] = (prev_tag, prev_content[:-1])
        idx += 1
    return idx, old_start, old_count, entries


def extract_diff_paths(diff_text: str, *, strict: bool = False) -> list[str]:
    """Collect relative file paths referenced by unified diff headers outside hunks."""
    lines = diff_text.splitlines(keepends=True)
    idx = 0
    paths: list[str] = []
    seen: set[str] = set()
    while idx < len(lines):
        if lines[idx].startswith(_METADATA_PREFIXES):
            idx += 1
            continue
        if not strict and (
            not lines[idx].startswith("--- ")
            or idx + 1 >= len(lines)
            or not lines[idx + 1].startswith("+++ ")
        ):
            break
        from_path = parse_diff_header_path(lines[idx], "--- ", "a/")
        idx += 1
        if idx >= len(lines):
            raise DiffError("truncated unified diff header")
        to_path = parse_diff_header_path(lines[idx], "+++ ", "b/")
        idx += 1
        if from_path != to_path:
            if strict:
                raise DiffError("unified diff file rename is not supported")
        else:
            if strict:
                normalized = validate_relative_path(from_path)
                if normalized != from_path:
                    raise ValueError(
                        f"expected a canonical relative source path, got {from_path!r}"
                    )
            if from_path not in seen:
                seen.add(from_path)
                paths.append(from_path)
        saw_hunk = False
        while idx < len(lines) and lines[idx].startswith("@@ "):
            try:
                idx, _, _, _ = _consume_hunk(lines, idx)
            except DiffError:
                if strict:
                    raise
                return paths
            saw_hunk = True
        if strict and not saw_hunk:
            raise DiffError("unified diff file section contained no hunks")
    if strict and not paths:
        raise DiffError("unified diff contained no file patches")
    return paths


def apply_unified_diff(base_files: Mapping[str, str], diff_text: str) -> dict[str, str]:
    """Apply a single- or multi-file unified diff onto base_files in pure Python."""
    current = dict(base_files)
    if not diff_text:
        return current
    lines = diff_text.splitlines(keepends=True)
    idx = 0
    saw_file = False
    while idx < len(lines):
        if lines[idx].startswith(_METADATA_PREFIXES):
            idx += 1
            continue
        from_path = parse_diff_header_path(lines[idx], "--- ", "a/")
        idx += 1
        if idx >= len(lines):
            raise DiffError("truncated unified diff header")
        to_path = parse_diff_header_path(lines[idx], "+++ ", "b/")
        idx += 1
        if from_path != to_path:
            raise DiffError("parent diff file rename is not supported")
        if from_path not in current:
            raise DiffError(f"parent diff references undeclared path {from_path!r}")
        saw_file = True

        base_lines = current[from_path].splitlines(keepends=True)
        out: list[str] = []
        cursor = 0
        saw_hunk = False
        while idx < len(lines) and lines[idx].startswith("@@ "):
            idx, old_start, old_count, entries = _consume_hunk(lines, idx)
            saw_hunk = True
            target_idx = old_start if old_count == 0 else old_start - 1
            if target_idx < cursor or target_idx > len(base_lines):
                raise DiffError("unified diff hunk offset out of range")
            out.extend(base_lines[cursor:target_idx])
            cursor = target_idx
            for tag, content in entries:
                if tag == " ":
                    if cursor >= len(base_lines) or base_lines[cursor] != content:
                        raise DiffError("unified diff context does not match base file")
                    out.append(content)
                    cursor += 1
                elif tag == "-":
                    if cursor >= len(base_lines) or base_lines[cursor] != content:
                        raise DiffError("unified diff removal does not match base file")
                    cursor += 1
                else:
                    out.append(content)
        if not saw_hunk:
            raise DiffError("unified diff file section contained no hunks")
        out.extend(base_lines[cursor:])
        current[from_path] = "".join(out)
    if not saw_file:
        raise DiffError("parent diff contained no file patches")
    return current


def build_unified_diff(path: str, before: str, after: str) -> str:
    """Build a unified diff string for one relative path, preserving no-newline markers."""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
    )
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines
    )
