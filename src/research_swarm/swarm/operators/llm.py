"""Bounded model proposals for text and single- or multi-file source edits."""

from __future__ import annotations

import asyncio
import json
import math
import re
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from dataclasses import asdict, replace
from socket import gaierror
from statistics import fmean
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_swarm.swarm.diff import (
    DiffError as _RejectedEdit,
)
from research_swarm.swarm.diff import (
    apply_unified_diff as _apply_unified_diff,  # noqa: F401
)
from research_swarm.swarm.diff import (
    parse_diff_header_path as _parse_diff_header_path,  # noqa: F401
)
from research_swarm.swarm.diff import (
    validate_relative_path as _validate_relative_path,  # noqa: F401
)
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import candidate_key
from research_swarm.swarm.operators.adaptive import ContrastivePair, LineageTrajectory
from research_swarm.swarm.operators.coordination import ContextPolicy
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


class FailureDiagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cause: Literal["workload", "environment", "unknown"]
    reason: str = Field(min_length=1, max_length=1024)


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
        # Standalone API compatibility; portfolios install the campaign policy.
        self.context_policy = ContextPolicy(blind=False)
        self._context_history: list[dict[str, Any]] = []
        self._context_parents: set[str] = set()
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
        self._contrastive_pairs: list[dict[str, Any]] = []
        self._lineage_trajectories: list[dict[str, Any]] = []
        self._adaptive_guidance: dict[str, Any] | None = None
        self.errors = 0
        self.timeouts = 0

    def configure_context(self, policy: ContextPolicy) -> None:
        self.context_policy = policy

    def set_context_history(
        self, history: list[dict[str, Any]], parents: Sequence[Candidate]
    ) -> None:
        with self._lock:
            self._context_history = history
            self._context_parents = {p.candidate_id for p in parents}

    def _context_parent_allowed(self, parent: Candidate) -> bool:
        return not self.context_policy.blind or parent.candidate_id in self._context_parents

    def _private_context(self, context: dict[str, Any]) -> dict[str, Any]:
        if not self.context_policy.blind:
            return context
        allowed = {
            "objective",
            "metric",
            "direction",
            "operator",
            "source",
            "instruction",
            "batch_slot",
            "search_angle",
            "base_revision",
        }
        clean = {key: val for key, val in context.items() if key in allowed}
        for key in ("parent_recipe", "parent_a", "parent_b"):
            if key in context:
                clean[key] = {
                    k: v
                    for k, v in context[key].items()
                    if k
                    in {
                        "candidate_id",
                        "params",
                        "text",
                        "diff",
                        "source_revision",
                        "path",
                        "paths",
                        "current_file",
                        "current_files",
                    }
                }
        with self._lock:
            if self._context_history:
                clean["retrieved_history"] = list(self._context_history)
        return clean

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

    def set_contrastive_context(
        self,
        contrastive_pairs: Sequence[ContrastivePair | Mapping[str, Any]] | None = None,
        lineage_trajectories: Sequence[LineageTrajectory | Mapping[str, Any]] | None = None,
        *,
        adaptive_guidance: Mapping[str, Any] | None = None,
    ) -> None:
        formatted_pairs = [
            item.as_prompt_dict() if isinstance(item, ContrastivePair) else dict(item)
            for item in (contrastive_pairs or ())
        ]
        formatted_trajectories = [
            item.as_prompt_dict() if isinstance(item, LineageTrajectory) else dict(item)
            for item in (lineage_trajectories or ())
        ]
        guidance = dict(adaptive_guidance) if adaptive_guidance else None
        with self._lock:
            self._contrastive_pairs = formatted_pairs
            self._lineage_trajectories = formatted_trajectories
            self._adaptive_guidance = guidance

    def rationales_snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._rationales)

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
            if self.context_policy.blind:
                raise _RejectedEdit("proposal not admitted; try a different proposal")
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
        if not self._context_parent_allowed(parent):
            return None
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
            contrastive_pairs = list(self._contrastive_pairs)
            lineage_trajectories = list(self._lineage_trajectories)
            adaptive_guidance = dict(self._adaptive_guidance) if self._adaptive_guidance else None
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
        if contrastive_pairs:
            context["contrastive_pairs"] = contrastive_pairs
        if lineage_trajectories:
            context["lineage_trajectories"] = lineage_trajectories
        if adaptive_guidance:
            context["adaptive_search"] = adaptive_guidance
        if rejected_edits:
            context["recent_rejected_edits"] = rejected_edits
        if diagnoses:
            context["recent_diagnoses"] = [record for _, record in diagnoses]
        context = self._private_context(context)
        if self.context_policy.blind:
            failure = None  # Shared runtime diagnostics are not trusted prompt context.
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
                error_message = (
                    "proposal not admitted; return a valid, distinct proposal"
                    if self.context_policy.blind
                    else _format_edit_error(exc)
                )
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
        if self.context_policy.blind:
            failure = None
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


from research_swarm.swarm.operators.code import CodeCrossover as CodeCrossover  # noqa: E402
from research_swarm.swarm.operators.code import CodeDiff as CodeDiff  # noqa: E402
from research_swarm.swarm.operators.code import FileEdit as FileEdit  # noqa: E402
from research_swarm.swarm.operators.code import MultiFileEdit as MultiFileEdit  # noqa: E402
from research_swarm.swarm.operators.code import SourceEdit as SourceEdit  # noqa: E402
