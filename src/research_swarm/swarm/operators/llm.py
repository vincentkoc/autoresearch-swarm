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
from statistics import fmean
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_swarm.swarm.archive import ArchiveRecord, complementary_pair
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import candidate_key
from research_swarm.swarm.operators.novelty import NoveltyFilter
from research_swarm.swarm.operators.params import child
from research_swarm.swarm.operators.providers import (
    Anthropic as Anthropic,
)
from research_swarm.swarm.operators.providers import (
    ClaudeCLI as ClaudeCLI,
)
from research_swarm.swarm.operators.providers import (
    CodexCLI as CodexCLI,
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
    UsageTotals as UsageTotals,
)
from research_swarm.swarm.operators.providers import (
    build_provider as build_provider,
)
from research_swarm.swarm.scratchpad import Scratchpad

__all__ = [
    "Anthropic",
    "ArtifactEdit",
    "ClaudeCLI",
    "CodeCrossover",
    "CodexCLI",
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
    "UsageTotals",
    "build_provider",
]

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MIN_RETRY_BUDGET_SECONDS = 2.0
_MAX_RATIONALES = 256
_SEARCH_ANGLES: dict[str, str] = {
    "refine": (
        "Make a targeted, disciplined refinement of the current parent/incumbent to improve the "
        "metric."
    ),
    "explore": (
        "Propose a bold algorithmic, architectural, or structural alternative distinct from "
        "recent trials."
    ),
    "combine_simplify": (
        "Combine winning ideas from best_so_far or simplify bottlenecks cleanly for a stronger "
        "result."
    ),
    "repair": (
        "Address patterns from recent_failures or the observed failure so the candidate avoids "
        "prior failure modes while improving the metric."
    ),
    "edge_cases": (
        "Focus on robustness, boundary conditions, and edge cases that may be limiting performance."
    ),
    "ablate": (
        "Isolate or ablate key components of the incumbent to find simpler or higher-leverage "
        "improvements."
    ),
}
_BASE_BATCH_ANGLES: tuple[str, ...] = ("refine", "explore", "combine_simplify")
_FAILURE_DIAGNOSIS_EXTRA_ANGLES: tuple[str, ...] = (
    "explore",
    "edge_cases",
    "ablate",
    "refine",
    "combine_simplify",
)


def _excerpt(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    if len(text) <= limit:
        return text
    marker = "\n...[truncated]"
    return text[: max(0, limit - len(marker))] + marker


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _compact_feedback(feedback: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(feedback, Mapping) or not feedback:
        return None
    compact: dict[str, Any] = {}

    summary = feedback.get("summary")
    if isinstance(summary, str) and summary.strip():
        compact["summary"] = _excerpt(summary.strip(), 512)

    failing_tests = feedback.get("failing_tests")
    if isinstance(failing_tests, Sequence) and not isinstance(failing_tests, (str, bytes)):
        compact["failing_tests"] = [str(item)[:128] for item in failing_tests[:16]]

    raw_cases = feedback.get("case_scores")
    if isinstance(raw_cases, Mapping):
        valid_cases = [
            (key[:128], float(val))
            for key, val in raw_cases.items()
            if isinstance(key, str) and _is_finite_number(val)
        ]
        if valid_cases:
            if len(valid_cases) > 32:
                valid_cases.sort(key=lambda item: (item[1], item[0]))
                valid_cases = valid_cases[:32]
            compact["case_scores"] = dict(valid_cases)

    raw_profile = feedback.get("profile")
    if isinstance(raw_profile, str) and raw_profile.strip():
        compact["profile"] = _excerpt(raw_profile.strip(), 512)
    elif isinstance(raw_profile, Mapping) and raw_profile:
        bounded_profile: dict[str, Any] = {}
        for key, val in list(raw_profile.items())[:16]:
            if not isinstance(key, str):
                continue
            k_str = key[:64]
            if _is_finite_number(val) or isinstance(val, bool):
                bounded_profile[k_str] = val
            elif isinstance(val, str):
                bounded_profile[k_str] = _excerpt(val, 128)
            else:
                bounded_profile[k_str] = _excerpt(json.dumps(val, default=str), 128)
        if bounded_profile:
            compact["profile"] = bounded_profile

    trace = feedback.get("trace")
    if isinstance(trace, str) and trace.strip():
        compact["trace"] = _excerpt(trace.strip(), 512)

    return compact or None


def _format_edit_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        parts = [
            f"{'.'.join(str(part) for part in err['loc']) or 'root'}: {err['msg']}"
            for err in exc.errors()[:3]
        ]
        summary = "; ".join(parts)
        return _excerpt(summary, 512) or "validation error"
    return _excerpt(str(exc), 512) or exc.__class__.__name__


def _angle_for_slot(
    slot_index: int, *, has_recent_failures: bool, is_diagnosis: bool
) -> tuple[str, str]:
    if is_diagnosis:
        if slot_index == 0:
            angle = "repair"
        else:
            angle = _FAILURE_DIAGNOSIS_EXTRA_ANGLES[
                (slot_index - 1) % len(_FAILURE_DIAGNOSIS_EXTRA_ANGLES)
            ]
    else:
        extra = (
            ("repair", "edge_cases", "ablate") if has_recent_failures else ("edge_cases", "ablate")
        )
        rotation = _BASE_BATCH_ANGLES + extra
        angle = rotation[slot_index % len(rotation)]
    return angle, _SEARCH_ANGLES[angle]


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

    def __init__(
        self,
        generate: Generate,
        objective: str,
        *,
        concurrency: int = 4,
        max_edit_retries: int = 1,
        top_k_memory: int = 5,
        novelty_threshold: float | None = None,
        novelty_filter: NoveltyFilter | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be positive")
        if max_edit_retries < 0:
            raise ValueError("max_edit_retries must be non-negative")
        if top_k_memory < 1:
            raise ValueError("top_k_memory must be positive")
        self.generate = generate
        self.objective = objective
        self.concurrency = concurrency
        self.max_edit_retries = max_edit_retries
        self.top_k_memory = top_k_memory
        self.novelty_filter: NoveltyFilter | None = (
            novelty_filter
            if novelty_filter is not None
            else (NoveltyFilter(novelty_threshold) if novelty_threshold is not None else None)
        )
        self._slots = threading.BoundedSemaphore(concurrency)
        self._lock = threading.Lock()
        self._sequence = 0
        self._seen_attempts: dict[str, set[str]] = {}
        self._recent: dict[str, deque[dict[str, Any]]] = {}
        self._scored: dict[str, dict[str, dict[str, Any]]] = {}
        self._recent_failures: dict[str, deque[dict[str, Any]]] = {}
        self._rejected_edits: dict[str, deque[dict[str, str]]] = {}
        self._diagnoses: dict[str, deque[tuple[str, dict[str, str]]]] = {}
        self._rationales: dict[str, str] = {}
        self._feedback_by_candidate: dict[str, dict[str, dict[str, Any]]] = {}
        self._scratchpad: Scratchpad | None = None
        self._research_program: str | None = None
        self.errors = 0
        self.timeouts = 0

    def usage(self) -> UsageTotals:
        raw = getattr(self.generate, "usage", None)
        if isinstance(raw, UsageTotals):
            return raw.snapshot()
        return UsageTotals()

    def set_scratchpad(self, scratchpad: Scratchpad | None) -> None:
        with self._lock:
            self._scratchpad = scratchpad

    def set_research_program(self, program: str | None) -> None:
        with self._lock:
            self._research_program = _excerpt(program.strip(), 4000) if program else None

    def _remember_rationale(self, candidate_id: str, rationale: str) -> None:
        with self._lock:
            self._rationales[candidate_id] = rationale[:512]
            if len(self._rationales) > _MAX_RATIONALES:
                oldest = next(iter(self._rationales))
                self._rationales.pop(oldest, None)

    def _record_rejected_edit(self, campaign_id: str, error_message: str) -> None:
        with self._lock:
            history = self._rejected_edits.setdefault(campaign_id, deque(maxlen=6))
            history.append({"operator": self.name, "error": error_message})

    def _register_novelty(self, candidate: Candidate) -> None:
        if self.novelty_filter is not None:
            self.novelty_filter.register(candidate)

    def _check_novelty(
        self, candidate: Candidate, *, files: Mapping[str, str] | None = None
    ) -> None:
        if self.novelty_filter is None:
            return
        novel, sim, closest_id = self.novelty_filter.check_and_register(candidate, files=files)
        if not novel:
            raise _RejectedEdit(
                f"candidate is structurally too similar to {closest_id!r} "
                f"(similarity={sim:.3f} >= threshold={self.novelty_filter.threshold:.3f}); "
                "propose a meaningfully different approach"
            )

    def tell(self, result: Result) -> None:
        trial = result.attempt.trial
        campaign_id = trial.campaign_id
        candidate = trial.candidate
        with self._lock:
            seen = self._seen_attempts.setdefault(campaign_id, set())
            if result.attempt.attempt_id in seen:
                return
            seen.add(result.attempt.attempt_id)
            rationale = self._rationales.get(candidate.candidate_id)
            feedback = _compact_feedback(result.feedback)
            if feedback is not None:
                self._feedback_by_candidate.setdefault(campaign_id, {})[candidate.candidate_id] = (
                    feedback
                )
            recent = self._recent.setdefault(campaign_id, deque(maxlen=8))
            recent_entry: dict[str, Any] = {
                "candidate": candidate.candidate_id,
                "params": candidate.params,
                "parents": candidate.parents,
                "operator": candidate.operator,
                "metrics": dict(result.metrics),
                "cost": result.cost,
                "status": result.status,
                "error": result.error,
            }
            if rationale is not None:
                recent_entry["rationale"] = rationale
            if feedback is not None:
                recent_entry["feedback"] = feedback
            recent.append(recent_entry)

            if result.status == "failed":
                failures = self._recent_failures.setdefault(campaign_id, deque(maxlen=6))
                failure_entry: dict[str, Any] = {
                    "candidate_id": candidate.candidate_id,
                    "operator": candidate.operator,
                    "params": dict(candidate.params),
                    "error": result.error,
                    "output_tail": [entry[-512:] for entry in result.logs[-2:]],
                }
                if candidate.diff:
                    failure_entry["diff"] = _excerpt(candidate.diff, 1000)
                if candidate.text:
                    failure_entry["text"] = _excerpt(candidate.text, 500)
                if rationale is not None:
                    failure_entry["rationale"] = rationale
                if feedback is not None:
                    failure_entry["feedback"] = feedback
                failures.append(failure_entry)
            elif result.status == "ok" and result.metrics:
                finite_metrics = {
                    k: float(v)
                    for k, v in result.metrics.items()
                    if isinstance(v, (int, float)) and math.isfinite(v)
                }
                if finite_metrics:
                    key = candidate_key(candidate)
                    recipes = self._scored.setdefault(campaign_id, {})
                    rec = recipes.get(key)
                    if rec is None:
                        rec = {
                            "candidate_id": candidate.candidate_id,
                            "operator": candidate.operator,
                            "params": dict(candidate.params),
                            "diff_excerpt": _excerpt(candidate.diff, 1500),
                            "text_excerpt": _excerpt(candidate.text, 800),
                            "rationale": rationale,
                            "feedback": feedback,
                            "fidelities": {},
                        }
                        recipes[key] = rec
                    else:
                        if rationale is not None and rec["rationale"] is None:
                            rec["rationale"] = rationale
                        if feedback is not None:
                            rec["feedback"] = feedback
                    fidelities: dict[float, dict[int, dict[str, float]]] = rec["fidelities"]
                    seeds = fidelities.setdefault(trial.fidelity, {})
                    seeds.setdefault(trial.seed, finite_metrics)
        self._register_novelty(candidate)

    def _recipe_score(
        self, spec: CampaignSpec, rec: Mapping[str, Any]
    ) -> tuple[float, float] | None:
        fidelities: dict[float, dict[int, dict[str, float]]] = rec["fidelities"]
        for fidelity in sorted(fidelities, reverse=True):
            vals = [
                metrics[spec.metric]
                for metrics in fidelities[fidelity].values()
                if spec.metric in metrics
            ]
            if vals:
                return fidelity, fmean(vals)
        return None

    def _best_so_far_locked(self, spec: CampaignSpec) -> list[dict[str, Any]]:
        recipes = self._scored.get(spec.campaign_id, {})
        ranked: list[tuple[float, float, str, dict[str, Any]]] = []
        minimize = spec.direction == "minimize"
        for rec in recipes.values():
            measured = self._recipe_score(spec, rec)
            if measured is None:
                continue
            best_fidelity, score = measured
            entry: dict[str, Any] = {
                "candidate_id": rec["candidate_id"],
                "score": score,
                "operator": rec["operator"],
                "params": rec["params"],
            }
            if rec["diff_excerpt"]:
                entry["diff"] = rec["diff_excerpt"]
            if rec["text_excerpt"]:
                entry["text"] = rec["text_excerpt"]
            if rec["rationale"]:
                entry["rationale"] = rec["rationale"]
            if rec.get("feedback"):
                entry["feedback"] = rec["feedback"]
            sort_score = score if minimize else -score
            ranked.append((-best_fidelity, sort_score, str(rec["candidate_id"]), entry))
        ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        return [row[3] for row in ranked[: self.top_k_memory]]

    def _parent_feedback_locked(self, campaign_id: str, parent: Candidate) -> dict[str, Any] | None:
        direct = self._feedback_by_candidate.get(campaign_id, {}).get(parent.candidate_id)
        if direct is not None:
            return direct
        rec = self._scored.get(campaign_id, {}).get(candidate_key(parent))
        if rec is not None:
            fb = rec.get("feedback")
            if isinstance(fb, dict):
                return fb
        return None

    def _source(self, parent: Candidate) -> dict[str, Any]:
        return {"original_text": parent.text}

    def _edit(self, parent: Candidate, raw: str) -> Candidate | None:
        parsed = ArtifactEdit.model_validate_json(raw)
        if parsed.content == parent.text:
            return None
        proposed = child(parent, self.name, text=parsed.content, diff=None)
        self._check_novelty(proposed)
        self._remember_rationale(proposed.candidate_id, parsed.rationale)
        return proposed

    async def _one(
        self,
        spec: CampaignSpec,
        parent: Candidate,
        sequence: int,
        failure: Result | None,
        *,
        slot_index: int = 0,
        batch_size: int = 1,
        deadline: float | None = None,
    ) -> Candidate | None:
        # Worker results can include held-out measurements alongside the search metric.
        with self._lock:
            recent_rows = tuple(self._recent.get(spec.campaign_id, ()))
            recent_failures = list(self._recent_failures.get(spec.campaign_id, ()))
            rejected_edits = list(self._rejected_edits.get(spec.campaign_id, ()))
            diagnoses = tuple(self._diagnoses.get(spec.campaign_id, ()))
            best_so_far = self._best_so_far_locked(spec)
            parent_feedback = self._parent_feedback_locked(spec.campaign_id, parent)
            scratchpad = self._scratchpad
            research_program = self._research_program
        recent: list[dict[str, Any]] = []
        for row in recent_rows:
            metrics = row["metrics"]
            search_metrics = {spec.metric: metrics[spec.metric]} if spec.metric in metrics else {}
            recent.append({**row, "metrics": search_metrics})
        parent_recipe = asdict(parent)
        if parent_feedback is not None:
            parent_recipe["feedback"] = parent_feedback
        angle, guidance = _angle_for_slot(
            slot_index,
            has_recent_failures=bool(recent_failures),
            is_diagnosis=failure is not None,
        )
        context: dict[str, Any] = {
            "objective": self.objective,
            "metric": spec.metric,
            "direction": spec.direction,
            "operator": self.name,
            "best_so_far": best_so_far,
            "parent_recipe": parent_recipe,
            "source": self._source(parent),
            "recent_results": recent,
            "recent_failures": recent_failures,
            "search_angle": angle,
            "batch_slot": {
                "index": slot_index,
                "of": batch_size,
                "angle": angle,
                "guidance": guidance,
            },
            "instruction": self.instruction,
        }
        if scratchpad is not None:
            sp_dict = scratchpad.as_prompt_dict()
            if any(sp_dict.values()):
                context["scratchpad"] = sp_dict
        if research_program:
            context["research_program"] = research_program
        if rejected_edits:
            context["recent_rejected_edits"] = rejected_edits
        if diagnoses:
            context["recent_diagnoses"] = [record for _, record in diagnoses]
        if failure is not None:
            failure_payload: dict[str, Any] = {
                "attempt_number": failure.attempt.number,
                "error": failure.error,
                "output_tail": [entry[-1024:] for entry in failure.logs[-2:]],
                "seed": failure.attempt.trial.seed,
                "fidelity": failure.attempt.trial.fidelity,
            }
            failure_fb = _compact_feedback(failure.feedback)
            if failure_fb is not None:
                failure_payload["feedback"] = failure_fb
            context["failure"] = failure_payload
            diagnostic_prompt = {
                "instruction": (
                    "Classify the observed failure and explain the evidence. A defect in the "
                    "candidate source, artifact or parameters is workload. An unavailable "
                    "worker or runtime is environment. Use unknown if the evidence is inconclusive."
                ),
                "parent_recipe": context["parent_recipe"],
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
                with self._lock:
                    history = self._diagnoses.setdefault(spec.campaign_id, deque(maxlen=8))
                    history.append((attempt_id, record))
            context["diagnosis"] = record
            if record["cause"] != "workload":
                return None
        prompt_context = context
        for attempt in range(self.max_edit_retries + 1):
            raw = await self.generate(json.dumps(prompt_context), self.schema, spec.seed + sequence)
            try:
                return self._edit(parent, raw)
            except (_RejectedEdit, ValidationError) as exc:
                error_message = _format_edit_error(exc)
                self._record_rejected_edit(spec.campaign_id, error_message)
                can_retry = attempt < self.max_edit_retries and (
                    deadline is None
                    or (asyncio.get_running_loop().time() + _MIN_RETRY_BUDGET_SECONDS) < deadline
                )
                if not can_retry:
                    raise
                prompt_context = {
                    **context,
                    "previous_error": error_message,
                    "retry_instruction": (
                        "Your previous proposal was rejected with previous_error. "
                        "Fix the JSON schema, exact substring match, allowed path, Python "
                        "syntax, or structural novelty and return a valid, distinct proposal."
                    ),
                }
        return None

    def _start(
        self,
        spec: CampaignSpec,
        parent: Candidate,
        sequence: int,
        timeout: float,
        failure: Result | None,
        *,
        slot_index: int = 0,
        batch_size: int = 1,
    ) -> asyncio.Future[Candidate | None]:
        result: Future[Candidate | None] = Future()
        result.set_running_or_notify_cancel()

        async def request() -> Candidate | None:
            deadline = asyncio.get_running_loop().time() + timeout
            async with asyncio.timeout(timeout):
                return await self._one(
                    spec,
                    parent,
                    sequence,
                    failure,
                    slot_index=slot_index,
                    batch_size=batch_size,
                    deadline=deadline,
                )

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
            repair_k = 1 if (k > 1 and parents) else k
            repairs = await self.diagnose(spec, failure, repair_k)
            remaining = end - clock.time()
            needed = k - len(repairs)
            if needed <= 0 or not parents or remaining <= 0:
                return repairs
            # Fill remaining slots (or all slots on abstention) with ordinary exploration.
            explore_spec = replace(spec, proposal_timeout_seconds=remaining)
            explored = await self._batch(explore_spec, parents, needed, None)
            combined: list[Candidate] = []
            seen_keys: set[str] = set()
            for candidate in (*repairs, *explored):
                key = candidate_key(candidate)
                if key not in seen_keys:
                    seen_keys.add(key)
                    combined.append(candidate)
            return combined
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
        for parent in parents:
            self._register_novelty(parent)
        end = asyncio.get_running_loop().time() + timeout
        unique_parents: list[Candidate] = []
        seen_parent_keys: set[str] = set()
        for parent in parents:
            pkey = candidate_key(parent)
            if pkey not in seen_parent_keys:
                seen_parent_keys.add(pkey)
                unique_parents.append(parent)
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
                    self._start(
                        spec,
                        unique_parents[i % len(unique_parents)],
                        self._sequence,
                        timeout,
                        failure,
                        slot_index=i,
                        batch_size=reserved,
                    )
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
        batch: list[Candidate] = []
        seen_keys: set[str] = set()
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
                key = candidate_key(candidate)
                if key not in seen_keys:
                    seen_keys.add(key)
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
        max_edit_retries: int = 1,
        top_k_memory: int = 5,
        novelty_threshold: float | None = None,
        novelty_filter: NoveltyFilter | None = None,
    ) -> None:
        super().__init__(
            generate,
            objective,
            concurrency=concurrency,
            max_edit_retries=max_edit_retries,
            top_k_memory=top_k_memory,
            novelty_filter=novelty_filter,
        )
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
        if self.novelty_filter is None and novelty_threshold is not None:
            self.novelty_filter = NoveltyFilter(novelty_threshold, base_files=self.base_files)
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

    def _register_novelty(self, candidate: Candidate) -> None:
        if self.novelty_filter is None:
            return
        files: dict[str, str] | None = None
        try:
            files = self._current_files(candidate)
        except _RejectedEdit:
            files = None
        self.novelty_filter.register(candidate, files=files)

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

    def _apply_edit_with_files(
        self, parent: Candidate, raw: str
    ) -> tuple[str, str, dict[str, str]] | None:
        current = self._current_files(parent)
        edits: list[tuple[str, str, str]]
        rationale: str
        if self._multi_file:
            parsed = MultiFileEdit.model_validate_json(raw)
            edits = [(item.path, item.before, item.after) for item in parsed.edits]
            rationale = parsed.rationale
        else:
            single = SourceEdit.model_validate_json(raw)
            edits = [(self.path, single.before, single.after)]
            rationale = single.rationale

        updated = dict(current)
        for target_path, before, after in edits:
            if target_path not in updated:
                allowed = ", ".join(self.paths)
                raise _RejectedEdit(
                    f"edit path {target_path!r} is not in allowed paths ({allowed})"
                )
            matches = updated[target_path].count(before)
            if matches != 1:
                raise _RejectedEdit(
                    f"before substring in {target_path!r} matched {matches} times "
                    "(must match exactly 1 time)"
                )
            updated[target_path] = updated[target_path].replace(before, after, 1)

        for target_path in self.paths:
            if target_path.endswith(".py") and updated[target_path] != current[target_path]:
                try:
                    compile(updated[target_path], target_path, "exec", dont_inherit=True)
                except SyntaxError as exc:
                    line_info = f" at line {exc.lineno}" if exc.lineno is not None else ""
                    raise _RejectedEdit(
                        f"SyntaxError in {target_path!r}{line_info}: {exc.msg}"
                    ) from exc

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
        if not diff:
            return None
        return diff, rationale, updated

    def _apply_edit(self, parent: Candidate, raw: str) -> tuple[str, str] | None:
        applied = self._apply_edit_with_files(parent, raw)
        if applied is None:
            return None
        diff, rationale, _ = applied
        return diff, rationale

    def _edit(self, parent: Candidate, raw: str) -> Candidate | None:
        applied = self._apply_edit_with_files(parent, raw)
        if applied is None:
            return None
        diff, rationale, updated = applied
        if diff == parent.diff:
            return None
        proposed = child(parent, self.name, diff=diff, text=None, source_revision=self.revision)
        self._check_novelty(proposed, files=updated)
        self._remember_rationale(proposed.candidate_id, rationale)
        return proposed


class CodeCrossover(CodeDiff):
    """Multi-parent LLM code synthesis combining complementary parent diffs."""

    name = "llm-code-crossover"
    instruction = (
        "Synthesize the best complementary improvements from parent_a and parent_b cleanly "
        "onto parent_a's current_file. Copy one exact, unique substring of parent_a's "
        "current_file into before and put its combined replacement in after, preserving "
        "indentation, plus a brief rationale."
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
        max_edit_retries: int = 1,
        top_k_memory: int = 5,
        novelty_threshold: float | None = None,
        novelty_filter: NoveltyFilter | None = None,
    ) -> None:
        super().__init__(
            generate,
            objective,
            path=path,
            source=source,
            revision=revision,
            repo_dir=repo_dir,
            paths=paths,
            concurrency=concurrency,
            max_edit_retries=max_edit_retries,
            top_k_memory=top_k_memory,
            novelty_threshold=novelty_threshold,
            novelty_filter=novelty_filter,
        )
        if self._multi_file:
            self.instruction = (
                "Synthesize the best complementary improvements from parent_a and parent_b cleanly "
                "onto parent_a's current_files. Return one or more edits in edits, each naming an "
                "allowed path from paths, one exact, unique substring of parent_a's "
                "current_files[path] in before, and its combined replacement preserving "
                "indentation in after, plus a brief rationale. Edits are applied cumulatively "
                "on top of parent_a's current_files."
            )
        else:
            self.instruction = type(self).instruction

    def _pairs_for_spec(
        self, spec: CampaignSpec, parents: Sequence[Candidate]
    ) -> list[tuple[Candidate, Candidate]]:
        fallback = self._select_pairs(parents)
        if not fallback:
            return []
        by_id: dict[str, Candidate] = {}
        records: list[ArchiveRecord] = []
        with self._lock:
            scored = self._scored.get(spec.campaign_id, {})
            for parent in parents:
                if parent.candidate_id in by_id:
                    continue
                by_id[parent.candidate_id] = parent
                fb = self._parent_feedback_locked(spec.campaign_id, parent)
                if fb is None or "case_scores" not in fb:
                    continue
                rec = scored.get(candidate_key(parent))
                measured = self._recipe_score(spec, rec) if rec is not None else None
                score = measured[1] if measured is not None else 0.0
                records.append(
                    ArchiveRecord(
                        candidate_id=parent.candidate_id,
                        score=score,
                        parents=parent.parents,
                        feedback=fb,
                    )
                )
        if len(records) < 2:
            return fallback
        pair_ids = complementary_pair(records)
        if pair_ids is None:
            return fallback
        cand_a = by_id.get(pair_ids[0])
        cand_b = by_id.get(pair_ids[1])
        if cand_a is None or cand_b is None:
            return fallback
        target_ids = {cand_a.candidate_id, cand_b.candidate_id}
        ordered = [(cand_a, cand_b)]
        ordered.extend(
            pair for pair in fallback if {pair[0].candidate_id, pair[1].candidate_id} != target_ids
        )
        return ordered

    @staticmethod
    def _select_pairs(parents: Sequence[Candidate]) -> list[tuple[Candidate, Candidate]]:
        unique_parents: list[Candidate] = []
        seen_keys: set[str] = set()
        for parent in parents:
            pkey = candidate_key(parent)
            if pkey not in seen_keys:
                seen_keys.add(pkey)
                unique_parents.append(parent)
        if len(unique_parents) < 2:
            return []
        ranked: list[tuple[int, int, int, tuple[Candidate, Candidate]]] = []
        for i, parent_a in enumerate(unique_parents):
            for j in range(i + 1, len(unique_parents)):
                parent_b = unique_parents[j]
                diff_family = parent_a.family != parent_b.family
                diff_patch = parent_a.diff != parent_b.diff
                if diff_family and diff_patch:
                    tier = 0
                elif diff_family:
                    tier = 1
                elif diff_patch:
                    tier = 2
                else:
                    tier = 3
                ranked.append((tier, i, j, (parent_a, parent_b)))
        ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        return [row[3] for row in ranked]

    def _parent_summary_locked(
        self,
        spec: CampaignSpec,
        parent: Candidate,
        current_files: Mapping[str, str],
    ) -> dict[str, Any]:
        rec = self._scored.get(spec.campaign_id, {}).get(candidate_key(parent))
        score: float | None = None
        rationale = self._rationales.get(parent.candidate_id)
        if rec is not None:
            measured = self._recipe_score(spec, rec)
            if measured is not None:
                score = measured[1]
            if rationale is None:
                rationale = rec.get("rationale")
        summary: dict[str, Any] = {
            "candidate_id": parent.candidate_id,
            "family": parent.family,
            "operator": parent.operator,
            "params": dict(parent.params),
            "score": score,
            "rationale": rationale,
            "diff": parent.diff,
        }
        parent_feedback = self._parent_feedback_locked(spec.campaign_id, parent)
        if parent_feedback is not None:
            summary["feedback"] = parent_feedback
        if self._multi_file:
            summary["paths"] = list(self.paths)
            summary["current_files"] = dict(current_files)
        else:
            summary["path"] = self.path
            summary["current_file"] = current_files[self.path]
        return summary

    def _edit_pair(self, parent_a: Candidate, parent_b: Candidate, raw: str) -> Candidate | None:
        applied = self._apply_edit_with_files(parent_a, raw)
        if applied is None:
            return None
        diff, rationale, updated = applied
        if diff == parent_a.diff or diff == parent_b.diff:
            return None
        proposed = child(
            parent_a,
            self.name,
            parents=(parent_a.candidate_id, parent_b.candidate_id),
            diff=diff,
            text=None,
            source_revision=self.revision,
        )
        self._check_novelty(proposed, files=updated)
        self._remember_rationale(proposed.candidate_id, rationale)
        return proposed

    async def _one_pair(
        self,
        spec: CampaignSpec,
        parent_a: Candidate,
        parent_b: Candidate,
        sequence: int,
        *,
        slot_index: int = 0,
        batch_size: int = 1,
        deadline: float | None = None,
    ) -> Candidate | None:
        files_a = self._current_files(parent_a)
        files_b = self._current_files(parent_b)
        with self._lock:
            recent_rows = tuple(self._recent.get(spec.campaign_id, ()))
            recent_failures = list(self._recent_failures.get(spec.campaign_id, ()))
            rejected_edits = list(self._rejected_edits.get(spec.campaign_id, ()))
            best_so_far = self._best_so_far_locked(spec)
            summary_a = self._parent_summary_locked(spec, parent_a, files_a)
            summary_b = self._parent_summary_locked(spec, parent_b, files_b)
            scratchpad = self._scratchpad
            research_program = self._research_program
        recent: list[dict[str, Any]] = []
        for row in recent_rows:
            metrics = row["metrics"]
            search_metrics = {spec.metric: metrics[spec.metric]} if spec.metric in metrics else {}
            recent.append({**row, "metrics": search_metrics})
        source = (
            {
                "paths": list(self.paths),
                "base_revision": self.revision,
                "current_files": files_a,
                "previous_diff": parent_a.diff,
            }
            if self._multi_file
            else {
                "path": self.path,
                "base_revision": self.revision,
                "current_file": files_a[self.path],
                "previous_diff": parent_a.diff,
            }
        )
        context: dict[str, Any] = {
            "objective": self.objective,
            "metric": spec.metric,
            "direction": spec.direction,
            "operator": self.name,
            "base_revision": self.revision,
            "best_so_far": best_so_far,
            "parent_a": summary_a,
            "parent_b": summary_b,
            "source": source,
            "recent_results": recent,
            "recent_failures": recent_failures,
            "batch_slot": {
                "index": slot_index,
                "of": batch_size,
                "angle": "combine_simplify",
                "guidance": (
                    "Synthesize complementary improvements from both parent_a and parent_b cleanly "
                    "onto parent_a's current files."
                ),
            },
            "instruction": self.instruction,
        }
        if scratchpad is not None:
            sp_dict = scratchpad.as_prompt_dict()
            if any(sp_dict.values()):
                context["scratchpad"] = sp_dict
        if research_program:
            context["research_program"] = research_program
        if rejected_edits:
            context["recent_rejected_edits"] = rejected_edits
        prompt_context = context
        for attempt in range(self.max_edit_retries + 1):
            raw = await self.generate(json.dumps(prompt_context), self.schema, spec.seed + sequence)
            try:
                return self._edit_pair(parent_a, parent_b, raw)
            except (_RejectedEdit, ValidationError) as exc:
                error_message = _format_edit_error(exc)
                self._record_rejected_edit(spec.campaign_id, error_message)
                can_retry = attempt < self.max_edit_retries and (
                    deadline is None
                    or (asyncio.get_running_loop().time() + _MIN_RETRY_BUDGET_SECONDS) < deadline
                )
                if not can_retry:
                    raise
                prompt_context = {
                    **context,
                    "previous_error": error_message,
                    "retry_instruction": (
                        "Your previous synthesis proposal was rejected with previous_error. "
                        "Fix the JSON schema, exact substring match against parent_a's current "
                        "file(s), allowed path, Python syntax, or structural novelty and return a "
                        "valid, distinct proposal."
                    ),
                }
        return None

    def _start_pair(
        self,
        spec: CampaignSpec,
        parent_a: Candidate,
        parent_b: Candidate,
        sequence: int,
        timeout: float,
        *,
        slot_index: int = 0,
        batch_size: int = 1,
    ) -> asyncio.Future[Candidate | None]:
        result: Future[Candidate | None] = Future()
        result.set_running_or_notify_cancel()

        async def request() -> Candidate | None:
            deadline = asyncio.get_running_loop().time() + timeout
            async with asyncio.timeout(timeout):
                return await self._one_pair(
                    spec,
                    parent_a,
                    parent_b,
                    sequence,
                    slot_index=slot_index,
                    batch_size=batch_size,
                    deadline=deadline,
                )

        def run() -> None:
            try:
                try:
                    candidate = asyncio.run(request())
                finally:
                    self._slots.release()
            except (Exception, asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
                result.set_exception(exc)
            except BaseException as exc:
                result.set_exception(exc)
                raise
            else:
                result.set_result(candidate)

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
        del failure
        timeout = spec.proposal_timeout_seconds
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("proposal timeout must be finite and positive")
        if k <= 0 or len(parents) < 2:
            return []
        for parent in parents:
            self._register_novelty(parent)
        pairs = self._pairs_for_spec(spec, parents)
        if not pairs:
            return []
        end = asyncio.get_running_loop().time() + timeout
        reserved = 0
        for _ in range(min(k, self.concurrency)):
            if not self._slots.acquire(blocking=False):
                break
            reserved += 1
        jobs = []
        unstarted = reserved
        try:
            for i in range(reserved):
                unstarted -= 1
                self._sequence += 1
                parent_a, parent_b = pairs[i % len(pairs)]
                jobs.append(
                    self._start_pair(
                        spec,
                        parent_a,
                        parent_b,
                        self._sequence,
                        timeout,
                        slot_index=i,
                        batch_size=reserved,
                    )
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
        batch: list[Candidate] = []
        seen_keys: set[str] = set()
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
                key = candidate_key(candidate)
                if key not in seen_keys:
                    seen_keys.add(key)
                    batch.append(candidate)
        return batch
