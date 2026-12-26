"""Bounded model proposals for text and single- or multi-file source edits."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import math
import os
import re
import subprocess
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from dataclasses import asdict, replace
from pathlib import Path, PurePosixPath
from socket import gaierror
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.operators.params import child
from research_swarm.swarm.operators.providers import (
    Anthropic as Anthropic,
)
from research_swarm.swarm.operators.providers import (
    Generate as Generate,
)
from research_swarm.swarm.operators.providers import (
    Ollama as Ollama,
)
from research_swarm.swarm.operators.providers import (
    OpenAICompatible as OpenAICompatible,
)
from research_swarm.swarm.operators.providers import (
    ProviderError as ProviderError,
)
from research_swarm.swarm.operators.providers import (
    ProviderName as ProviderName,
)
from research_swarm.swarm.operators.providers import (
    SubprocessAgent as SubprocessAgent,
)
from research_swarm.swarm.operators.providers import (
    build_provider as build_provider,
)

__all__ = [
    "Anthropic",
    "ArtifactEdit",
    "CodeDiff",
    "FailureDiagnosis",
    "FileEdit",
    "Generate",
    "MultiFileEdit",
    "Ollama",
    "OpenAICompatible",
    "ProviderError",
    "ProviderName",
    "SourceEdit",
    "SubprocessAgent",
    "TextRewrite",
    "build_provider",
]

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class ArtifactEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    content: str = Field(min_length=1, max_length=65536)
    rationale: str = Field(min_length=1, max_length=1024)


class SourceEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    before: str = Field(min_length=1, max_length=65536)
    after: str = Field(max_length=65536)
    rationale: str = Field(min_length=1, max_length=1024)


class FileEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=1024)
    before: str = Field(min_length=1, max_length=65536)
    after: str = Field(max_length=65536)


class MultiFileEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    edits: list[FileEdit] = Field(min_length=1, max_length=32)
    rationale: str = Field(min_length=1, max_length=1024)


class FailureDiagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cause: Literal["workload", "environment", "unknown"]
    reason: str = Field(min_length=1, max_length=1024)


class _RejectedEdit(ValueError):
    """The model's edit cannot be applied to the pinned source."""


def _validate_relative_path(path: str) -> str:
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


def _load_repo_file(repo_dir: Path, rel_path: str) -> str:
    root = repo_dir.resolve()
    resolved = (root / PurePosixPath(rel_path)).resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError(f"source path {rel_path!r} does not exist inside repo_dir")
    return resolved.read_text(encoding="utf-8")


def _resolve_revision(base_files: Mapping[str, str], repo_dir: Path | None) -> str:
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


def _parse_diff_header_path(line: str, prefix: str, strip_prefix: str) -> str:
    if not line.startswith(prefix):
        raise _RejectedEdit("malformed unified diff header")
    raw = line[len(prefix) :].rstrip("\r\n").split("\t", 1)[0]
    if raw.startswith(strip_prefix):
        raw = raw[len(strip_prefix) :]
    return raw


def _apply_unified_diff(base_files: Mapping[str, str], diff_text: str) -> dict[str, str]:
    """Apply a single- or multi-file unified diff onto base_files in pure Python."""
    current = dict(base_files)
    if not diff_text:
        return current
    lines = diff_text.splitlines(keepends=True)
    idx = 0
    saw_file = False
    while idx < len(lines):
        if lines[idx].startswith(("diff --git ", "index ", "old mode ", "new mode ")):
            idx += 1
            continue
        from_path = _parse_diff_header_path(lines[idx], "--- ", "a/")
        idx += 1
        if idx >= len(lines):
            raise _RejectedEdit("truncated unified diff header")
        to_path = _parse_diff_header_path(lines[idx], "+++ ", "b/")
        idx += 1
        if from_path != to_path:
            raise _RejectedEdit("parent diff file rename is not supported")
        if from_path not in current:
            raise _RejectedEdit(f"parent diff references undeclared path {from_path!r}")
        saw_file = True

        base_lines = current[from_path].splitlines(keepends=True)
        out: list[str] = []
        cursor = 0
        saw_hunk = False
        while idx < len(lines) and lines[idx].startswith("@@ "):
            match = _HUNK_HEADER.match(lines[idx])
            if match is None:
                raise _RejectedEdit("malformed unified diff hunk header")
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            idx += 1
            saw_hunk = True

            entries: list[tuple[str, str]] = []
            seen_old = 0
            seen_new = 0
            while seen_old < old_count or seen_new < new_count:
                if idx >= len(lines):
                    raise _RejectedEdit("truncated unified diff hunk")
                raw_line = lines[idx]
                idx += 1
                if raw_line.startswith("\\ No newline at end of file"):
                    if not entries:
                        raise _RejectedEdit("unexpected no-newline marker in diff")
                    prev_tag, prev_content = entries[-1]
                    if prev_content.endswith("\n"):
                        entries[-1] = (prev_tag, prev_content[:-1])
                    continue
                if not raw_line or raw_line[0] not in (" ", "-", "+"):
                    raise _RejectedEdit("invalid line prefix in unified diff hunk")
                tag = raw_line[0]
                content = raw_line[1:]
                entries.append((tag, content))
                if tag in (" ", "-"):
                    seen_old += 1
                if tag in (" ", "+"):
                    seen_new += 1
            if idx < len(lines) and lines[idx].startswith("\\ No newline at end of file"):
                if not entries:
                    raise _RejectedEdit("unexpected no-newline marker in diff")
                prev_tag, prev_content = entries[-1]
                if prev_content.endswith("\n"):
                    entries[-1] = (prev_tag, prev_content[:-1])
                idx += 1

            target_idx = old_start if old_count == 0 else old_start - 1
            if target_idx < cursor or target_idx > len(base_lines):
                raise _RejectedEdit("unified diff hunk offset out of range")
            out.extend(base_lines[cursor:target_idx])
            cursor = target_idx
            for tag, content in entries:
                if tag == " ":
                    if cursor >= len(base_lines) or base_lines[cursor] != content:
                        raise _RejectedEdit("unified diff context does not match base file")
                    out.append(content)
                    cursor += 1
                elif tag == "-":
                    if cursor >= len(base_lines) or base_lines[cursor] != content:
                        raise _RejectedEdit("unified diff removal does not match base file")
                    cursor += 1
                else:
                    out.append(content)

        if not saw_hunk:
            raise _RejectedEdit("unified diff file section contained no hunks")
        out.extend(base_lines[cursor:])
        current[from_path] = "".join(out)

    if not saw_file:
        raise _RejectedEdit("parent diff contained no file patches")
    return current


class TextRewrite:
    name = "llm-text-rewrite"
    schema = ArtifactEdit.model_json_schema()
    instruction = "Put the complete rewritten text in content and a brief explanation in rationale."

    def __init__(self, generate: Generate, objective: str, *, concurrency: int = 4) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be positive")
        self.generate = generate
        self.objective = objective
        self.concurrency = concurrency
        self._slots = threading.BoundedSemaphore(concurrency)
        self._sequence = 0
        self._recent: dict[str, deque[dict[str, Any]]] = {}
        self._diagnoses: dict[str, deque[tuple[str, dict[str, str]]]] = {}
        self.errors = 0
        self.timeouts = 0

    def tell(self, result: Result) -> None:
        trial = result.attempt.trial
        recent = self._recent.setdefault(trial.campaign_id, deque(maxlen=8))
        recent.append(
            {
                "candidate": trial.candidate.candidate_id,
                "params": trial.candidate.params,
                "parents": trial.candidate.parents,
                "operator": trial.candidate.operator,
                "metrics": result.metrics,
                "cost": result.cost,
                "status": result.status,
                "error": result.error,
            }
        )

    def _source(self, parent: Candidate) -> dict[str, Any]:
        return {"original_text": parent.text}

    def _edit(self, parent: Candidate, raw: str) -> Candidate | None:
        content = ArtifactEdit.model_validate_json(raw).content
        if content == parent.text:
            return None
        return child(parent, self.name, text=content, diff=None)

    async def _one(
        self, spec: CampaignSpec, parent: Candidate, sequence: int, failure: Result | None
    ) -> Candidate | None:
        # Worker results can include held-out measurements alongside the search metric.
        recent = []
        for row in tuple(self._recent.get(spec.campaign_id, ())):
            metrics = row["metrics"]
            search_metrics = {spec.metric: metrics[spec.metric]} if spec.metric in metrics else {}
            recent.append({**row, "metrics": search_metrics})
        context: dict[str, Any] = {
            "objective": self.objective,
            "metric": spec.metric,
            "direction": spec.direction,
            "operator": self.name,
            "recipe": asdict(parent),
            "source": self._source(parent),
            "recent_results": recent,
            "instruction": self.instruction,
        }
        diagnoses = tuple(self._diagnoses.get(spec.campaign_id, ()))
        if diagnoses:
            context["recent_diagnoses"] = [record for _, record in diagnoses]
        if failure is not None:
            context["failure"] = {
                "attempt_number": failure.attempt.number,
                "error": failure.error,
                "output_tail": [entry[-1024:] for entry in failure.logs[-2:]],
                "seed": failure.attempt.trial.seed,
                "fidelity": failure.attempt.trial.fidelity,
            }
            diagnostic_prompt = {
                "instruction": (
                    "Classify the observed failure and explain the evidence. A defect in the "
                    "candidate source, artifact or parameters is workload. An unavailable "
                    "worker or runtime is environment. Use unknown if the evidence is inconclusive."
                ),
                "recipe": context["recipe"],
                "source": context["source"],
                "failure": context["failure"],
            }
            attempt_id = failure.attempt.attempt_id
            record = next((note for key, note in reversed(diagnoses) if key == attempt_id), None)
            if record is None:
                diagnosis = FailureDiagnosis.model_validate_json(
                    await self.generate(
                        json.dumps(diagnostic_prompt),
                        FailureDiagnosis.model_json_schema(),
                        spec.seed + sequence,
                    )
                )
                record = {
                    "candidate": parent.candidate_id,
                    "cause": diagnosis.cause,
                    "reason": diagnosis.reason,
                }
                history = self._diagnoses.setdefault(spec.campaign_id, deque(maxlen=8))
                history.append((attempt_id, record))
            context["diagnosis"] = record
            if record["cause"] != "workload":
                return None
        raw = await self.generate(json.dumps(context), self.schema, spec.seed + sequence)
        return self._edit(parent, raw)

    def _start(
        self,
        spec: CampaignSpec,
        parent: Candidate,
        sequence: int,
        timeout: float,
        failure: Result | None,
    ) -> asyncio.Future[Candidate | None]:
        result: Future[Candidate | None] = Future()
        result.set_running_or_notify_cancel()

        async def request() -> Candidate | None:
            async with asyncio.timeout(timeout):
                return await self._one(spec, parent, sequence, failure)

        def run() -> None:
            try:
                try:
                    candidate = asyncio.run(request())
                finally:
                    # A caller observing completion can immediately start another provider.
                    self._slots.release()
            except (Exception, asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
                # The caller owns cancellation and receives it through the wrapped future.
                result.set_exception(exc)
            except BaseException as exc:
                result.set_exception(exc)
                raise
            else:
                result.set_result(candidate)

        # A provider may block inside its async API or suppress cancellation.
        # Its thread holds a slot until it exits and cannot delay CLI shutdown.
        try:
            threading.Thread(target=run, name=self.name, daemon=True).start()
        except RuntimeError:
            self._slots.release()
            raise
        wrapped = asyncio.wrap_future(result)
        wrapped.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        return wrapped

    async def propose(
        self,
        spec: CampaignSpec,
        parents: Sequence[Candidate],
        k: int,
        *,
        failure: Result | None = None,
    ) -> list[Candidate]:
        if failure is not None:
            clock = asyncio.get_running_loop()
            end = clock.time() + spec.proposal_timeout_seconds
            repairs = await self.diagnose(spec, failure, k)
            remaining = end - clock.time()
            if repairs or not parents or remaining <= 0:
                return repairs
            # Abstaining from a diagnosis leaves ordinary recipe exploration available.
            spec = replace(spec, proposal_timeout_seconds=remaining)
        return await self._batch(spec, parents, k, None)

    async def diagnose(self, spec: CampaignSpec, failure: Result, k: int) -> list[Candidate]:
        attempt = failure.attempt
        if (
            attempt.trial.campaign_id != spec.campaign_id
            or failure.status != "failed"
            or attempt.number < spec.max_attempts
        ):
            return []
        return await self._batch(spec, [attempt.trial.candidate], k, failure)

    async def _batch(
        self, spec: CampaignSpec, parents: Sequence[Candidate], k: int, failure: Result | None
    ) -> list[Candidate]:
        timeout = spec.proposal_timeout_seconds
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("proposal timeout must be finite and positive")
        if k <= 0 or not parents:
            return []
        end = asyncio.get_running_loop().time() + timeout
        # Reserve this batch before starting providers. Otherwise a fast
        # sibling can free its slot while the same batch is still being built.
        reserved = 0
        for _ in range(min(k, self.concurrency)):
            if not self._slots.acquire(blocking=False):
                break
            reserved += 1
        jobs = []
        unstarted = reserved
        try:
            for i in range(reserved):
                unstarted -= 1  # _start owns this slot, including thread-start failure
                self._sequence += 1
                jobs.append(
                    self._start(spec, parents[i % len(parents)], self._sequence, timeout, failure)
                )
        finally:
            for _ in range(unstarted):
                self._slots.release()
        if not jobs:
            return []
        done, pending = await asyncio.wait(
            jobs, timeout=max(0, end - asyncio.get_running_loop().time())
        )
        self.timeouts += len(pending)
        batch = []
        for job in jobs:
            if job not in done:
                continue
            error = job.exception()
            if isinstance(error, (TimeoutError, httpx.TimeoutException)):
                self.timeouts += 1
            elif isinstance(
                error,
                (
                    httpx.HTTPError,
                    ConnectionError,
                    gaierror,
                    ValidationError,
                    _RejectedEdit,
                    ProviderError,
                ),
            ):
                self.errors += 1
            elif error is not None:
                raise error
            elif (candidate := job.result()) is not None:
                batch.append(candidate)
        return batch


class CodeDiff(TextRewrite):
    name = "llm-code-diff"
    schema = SourceEdit.model_json_schema()
    instruction = (
        "Copy one exact, unique substring of current_file into before. "
        "Put its replacement in after, preserving indentation. "
        "The substitution is applied on top of current_file."
    )

    def __init__(
        self,
        generate: Generate,
        objective: str,
        *,
        path: str | None = None,
        source: str | None = None,
        revision: str | None = None,
        repo_dir: Path | None = None,
        paths: Sequence[str] | None = None,
        concurrency: int = 4,
    ) -> None:
        super().__init__(generate, objective, concurrency=concurrency)
        if path is not None and paths is not None:
            raise ValueError("specify either path or paths, not both")
        if path is None and paths is None:
            raise ValueError("expected a relative source path or paths")

        resolved_paths: list[str]
        if paths is not None:
            if not paths:
                raise ValueError("paths must be non-empty")
            resolved_paths = [_validate_relative_path(item) for item in paths]
            if len(set(resolved_paths)) != len(resolved_paths):
                raise ValueError("paths must not contain duplicates")
            if source is not None and len(resolved_paths) > 1:
                raise ValueError("inline source cannot be combined with multiple paths")
        else:
            assert path is not None
            resolved_paths = [_validate_relative_path(path)]

        base_files: dict[str, str] = {}
        if source is not None:
            base_files[resolved_paths[0]] = source
        else:
            if repo_dir is None:
                raise ValueError("expected inline source or repo_dir")
            for rel_path in resolved_paths:
                base_files[rel_path] = _load_repo_file(repo_dir, rel_path)

        if revision is not None and not revision:
            raise ValueError("expected a non-empty base revision")
        resolved_revision = (
            revision if revision is not None else _resolve_revision(base_files, repo_dir)
        )

        self.paths: tuple[str, ...] = tuple(resolved_paths)
        self.base_files: dict[str, str] = base_files
        self.repo_dir = repo_dir
        self.path = self.paths[0]
        self.source = self.base_files[self.path]
        self.revision = resolved_revision
        self._multi_file = len(self.paths) > 1
        if self._multi_file:
            self.schema = MultiFileEdit.model_json_schema()
            self.instruction = (
                "Return one or more edits in edits, each naming an allowed path from paths, "
                "one exact, unique substring of current_files[path] in before, and its "
                "replacement preserving indentation in after, plus a brief rationale. "
                "Edits are applied cumulatively on top of current_files."
            )

    def _current_files(self, parent: Candidate) -> dict[str, str]:
        if parent.source_revision not in (None, self.revision):
            raise _RejectedEdit("code parent belongs to another base revision")
        if parent.diff:
            return _apply_unified_diff(self.base_files, parent.diff)
        return dict(self.base_files)

    def _source(self, parent: Candidate) -> dict[str, Any]:
        current = self._current_files(parent)
        if self._multi_file:
            return {
                "paths": list(self.paths),
                "base_revision": self.revision,
                "current_files": current,
                "previous_diff": parent.diff,
            }
        return {
            "path": self.path,
            "base_revision": self.revision,
            "current_file": current[self.path],
            "previous_diff": parent.diff,
        }

    def _edit(self, parent: Candidate, raw: str) -> Candidate | None:
        current = self._current_files(parent)
        edits: list[tuple[str, str, str]]
        if self._multi_file:
            parsed = MultiFileEdit.model_validate_json(raw)
            edits = [(item.path, item.before, item.after) for item in parsed.edits]
        else:
            single = SourceEdit.model_validate_json(raw)
            edits = [(self.path, single.before, single.after)]

        updated = dict(current)
        for target_path, before, after in edits:
            if target_path not in updated:
                raise _RejectedEdit(f"edit path {target_path!r} is not in allowed paths")
            if updated[target_path].count(before) != 1:
                raise _RejectedEdit(
                    "source edit must match exactly one location in the current file"
                )
            updated[target_path] = updated[target_path].replace(before, after, 1)

        for target_path in self.paths:
            if target_path.endswith(".py") and updated[target_path] != current[target_path]:
                try:
                    compile(updated[target_path], target_path, "exec", dont_inherit=True)
                except SyntaxError as exc:
                    raise _RejectedEdit("source edit must produce valid Python") from exc

        chunks: list[str] = []
        for target_path in self.paths:
            base_text = self.base_files[target_path]
            new_text = updated[target_path]
            if new_text == base_text:
                continue
            lines = difflib.unified_diff(
                base_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{target_path}",
                tofile=f"b/{target_path}",
            )
            chunks.append(
                "".join(
                    line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                    for line in lines
                )
            )
        diff = "".join(chunks)
        if not diff or diff == parent.diff:
            return None
        return child(parent, self.name, diff=diff, text=None, source_revision=self.revision)
