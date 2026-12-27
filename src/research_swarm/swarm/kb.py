"""Negative-memory ledger, roofline architecture-pivot detector, and cross-run KB.

This module provides three composable memory primitives for iterative research
campaigns:

- Killed-Hypothesis Negative-Memory Ledger (KillReason, KilledHypothesis,
  NegativeMemoryLedger): records falsified, constraint-violating, or
  roofline-capped dead ends with deduplication and bounded "Do Not Retry"
  prompt rendering.
- Roofline / Bottleneck Architecture-Pivot Detector (RooflinePivotConfig,
  PivotDirective, RooflinePivotDetector): detects consecutive stagnant or
  near-roofline trials per family/lineage and emits concrete architecture-level
  pivot directives.
- Cross-Run Persistent Hardware/Domain Knowledge Base (KBEntry,
  PersistentKB): atomic JSONL-backed store of verified wins, killed dead
  ends, and hardware facts shared across campaigns.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_swarm.swarm.interfaces import Direction

PivotBottleneck = Literal["memory", "compute", "launch", "accuracy"]
KBKind = Literal["win", "killed", "hardware_fact"]

_PIVOT_BOTTLENECKS: frozenset[str] = frozenset({"memory", "compute", "launch", "accuracy"})
_DEFAULT_FAMILY = "default"
_DEFAULT_HARDWARE = "generic"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _norm_key(text: str) -> str:
    return _collapse_ws(text).lower()


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _require_finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite real number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


def _optional_finite(name: str, value: Any) -> float | None:
    if value is None:
        return None
    return _require_finite(name, value)


def _render_bullet_block(
    header: str,
    items: Sequence[str],
    *,
    max_items: int,
    max_chars: int,
) -> str:
    """Render a strictly bounded bulleted prompt block."""
    if not items or max_items <= 0 or max_chars <= 0:
        return ""
    if len(header) >= max_chars:
        return _truncate(header, max_chars)

    lines: list[str] = [header]
    used = len(header)
    for item in list(items)[:max_items]:
        cleaned = _collapse_ws(item)
        if not cleaned:
            continue
        bullet = f"- {cleaned}"
        needed = 1 + len(bullet)
        if used + needed <= max_chars:
            lines.append(bullet)
            used += needed
            continue
        remaining = max_chars - used - 3  # newline + "- "
        min_room = 4 if len(lines) == 1 else 16
        if remaining >= min_room:
            lines.append(f"- {_truncate(cleaned, remaining)}")
        break
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 1. Structured Killed-Hypothesis Negative-Memory Ledger
# ---------------------------------------------------------------------------


class KillReason(StrEnum):
    """Canonical root-cause classifications for killed research hypotheses."""

    FALSIFIED_MULTISEED = "falsified_multiseed"
    CONSTRAINT_VIOLATION = "constraint_violation"
    ROOFLINE_CAPPED = "roofline_capped"
    REGRESSION = "regression"
    VERIFIER_REJECTED = "verifier_rejected"
    SOL_VIOLATION = "sol_violation"
    DUPLICATE_DEAD_END = "duplicate_dead_end"


class KilledHypothesis(BaseModel):
    """One structured dead-end record tracked in negative memory."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    reason: KillReason
    family: str = Field(default=_DEFAULT_FAMILY, min_length=1)
    signature: str = Field(min_length=1)
    evidence: str = ""
    occurrences: int = Field(default=1, ge=1)
    recorded_at: str = Field(default_factory=_utc_now_iso)
    last_seen_at: str | None = None

    @property
    def hypothesis(self) -> str:
        """Alias for summary to align with hypothesis-oriented callers."""
        return self.summary

    def dedup_key(self) -> tuple[str, str]:
        """Normalized (family, signature) identity used for deduplication."""
        return (_norm_key(self.family), _norm_key(self.signature))

    def format_line(self, *, max_chars: int = 240) -> str:
        """Render a concise single-line summary suitable for prompts or scratchpads."""
        tags: list[str] = [self.reason.value]
        if self.family and _norm_key(self.family) != _DEFAULT_FAMILY:
            tags.append(self.family)
        if self.occurrences > 1:
            tags.append(f"x{self.occurrences}")
        prefix = f"[{' | '.join(tags)}] "
        body = f"{self.summary} — {self.evidence}" if self.evidence else self.summary
        return _truncate(prefix + body, max_chars)


class _LedgerState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal[1] = 1
    entries: list[KilledHypothesis] = Field(default_factory=list)


class NegativeMemoryLedger:
    """Deduplicated ledger of killed hypotheses with bounded prompt rendering."""

    def __init__(self, entries: Sequence[KilledHypothesis] | None = None) -> None:
        self._entries: dict[tuple[str, str], KilledHypothesis] = {}
        self._touch_order: dict[tuple[str, str], int] = {}
        self._counter = 0
        if entries is not None:
            for item in entries:
                self._insert_existing(item)

    def _insert_existing(self, item: KilledHypothesis) -> None:
        key = item.dedup_key()
        self._counter += 1
        if key in self._entries:
            prev = self._entries[key]
            merged_reason = (
                item.reason
                if prev.reason == KillReason.DUPLICATE_DEAD_END
                and item.reason != KillReason.DUPLICATE_DEAD_END
                else prev.reason
            )
            self._entries[key] = KilledHypothesis(
                candidate_id=prev.candidate_id,
                summary=prev.summary,
                reason=merged_reason,
                family=prev.family,
                signature=prev.signature,
                evidence=item.evidence or prev.evidence,
                occurrences=prev.occurrences + item.occurrences,
                recorded_at=prev.recorded_at,
                last_seen_at=item.last_seen_at or item.recorded_at,
            )
        else:
            self._entries[key] = item
        self._touch_order[key] = self._counter

    def record(
        self,
        *,
        candidate_id: str,
        summary: str | None = None,
        hypothesis: str | None = None,
        reason: KillReason | str,
        family: str = _DEFAULT_FAMILY,
        signature: str | None = None,
        evidence: str = "",
        recorded_at: str | None = None,
    ) -> KilledHypothesis:
        """Record a killed hypothesis, deduplicating by (family, signature)."""
        raw_summary = summary if summary is not None else hypothesis
        if raw_summary is None:
            raise ValueError("summary (or hypothesis) must be provided")
        clean_summary = _collapse_ws(raw_summary)
        if not clean_summary:
            raise ValueError("summary must be non-empty")

        clean_cid = _collapse_ws(candidate_id)
        if not clean_cid:
            raise ValueError("candidate_id must be non-empty")

        clean_family = _collapse_ws(family) or _DEFAULT_FAMILY
        clean_sig = _collapse_ws(signature) if signature is not None else ""
        if not clean_sig:
            clean_sig = _norm_key(clean_summary)

        clean_evidence = _collapse_ws(evidence)
        kill_reason = reason if isinstance(reason, KillReason) else KillReason(reason)
        timestamp = _collapse_ws(recorded_at) if recorded_at else _utc_now_iso()

        key = (_norm_key(clean_family), _norm_key(clean_sig))
        self._counter += 1
        existing = self._entries.get(key)
        if existing is not None:
            merged_reason = (
                kill_reason
                if existing.reason == KillReason.DUPLICATE_DEAD_END
                and kill_reason != KillReason.DUPLICATE_DEAD_END
                else existing.reason
            )
            updated = KilledHypothesis(
                candidate_id=existing.candidate_id,
                summary=existing.summary,
                reason=merged_reason,
                family=existing.family,
                signature=existing.signature,
                evidence=clean_evidence or existing.evidence,
                occurrences=existing.occurrences + 1,
                recorded_at=existing.recorded_at,
                last_seen_at=timestamp,
            )
            self._entries[key] = updated
            self._touch_order[key] = self._counter
            return updated

        entry = KilledHypothesis(
            candidate_id=clean_cid,
            summary=clean_summary,
            reason=kill_reason,
            family=clean_family,
            signature=clean_sig,
            evidence=clean_evidence,
            occurrences=1,
            recorded_at=timestamp,
            last_seen_at=None,
        )
        self._entries[key] = entry
        self._touch_order[key] = self._counter
        return entry

    @property
    def entries(self) -> tuple[KilledHypothesis, ...]:
        """All deduplicated killed-hypothesis entries in insertion order."""
        return tuple(self._entries.values())

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[KilledHypothesis]:
        return iter(self._entries.values())

    def get(self, signature: str, *, family: str = _DEFAULT_FAMILY) -> KilledHypothesis | None:
        """Look up a killed hypothesis by (family, signature)."""
        clean_family = _collapse_ws(family) or _DEFAULT_FAMILY
        return self._entries.get((_norm_key(clean_family), _norm_key(signature)))

    def is_killed(self, signature: str, *, family: str = _DEFAULT_FAMILY) -> bool:
        """Return True if (family, signature) is already recorded as killed."""
        return self.get(signature, family=family) is not None

    def by_reason(self, reason: KillReason | str) -> list[KilledHypothesis]:
        """Return all entries matching a given KillReason."""
        target = reason if isinstance(reason, KillReason) else KillReason(reason)
        return [entry for entry in self._entries.values() if entry.reason == target]

    def _prioritized(self) -> list[KilledHypothesis]:
        ranked = sorted(
            self._entries.items(),
            key=lambda pair: (pair[1].occurrences, self._touch_order.get(pair[0], 0)),
            reverse=True,
        )
        return [entry for _, entry in ranked]

    def format_entries(
        self,
        *,
        max_items: int = 8,
        max_item_chars: int = 240,
    ) -> list[str]:
        """Return bounded single-line summaries ordered by recurrence and recency."""
        if max_items <= 0 or max_item_chars <= 0:
            return []
        return [
            entry.format_line(max_chars=max_item_chars) for entry in self._prioritized()[:max_items]
        ]

    def format_for_prompt(
        self,
        *,
        max_items: int = 8,
        max_chars: int = 1500,
    ) -> str:
        """Render a bounded Do Not Retry section suitable for proposer prompts."""
        if not self._entries or max_items <= 0 or max_chars <= 0:
            return ""
        lines = self.format_entries(max_items=max_items, max_item_chars=max_chars)
        return _render_bullet_block(
            "Do Not Retry (killed hypotheses):",
            lines,
            max_items=max_items,
            max_chars=max_chars,
        )

    def checkpoint_state(self) -> dict[str, Any]:
        """Serialize the ledger to a strict-JSON checkpoint dictionary."""
        state = _LedgerState(entries=list(self._entries.values()))
        return state.model_dump(mode="json")

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """Restore ledger state from a checkpoint dictionary."""
        saved = _LedgerState.model_validate_json(json.dumps(dict(state), allow_nan=False))
        self._entries.clear()
        self._touch_order.clear()
        self._counter = 0
        for entry in saved.entries:
            self._insert_existing(entry)

    def to_json(self) -> str:
        """Serialize ledger checkpoint to strict JSON."""
        return json.dumps(self.checkpoint_state(), allow_nan=False)

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> NegativeMemoryLedger:
        ledger = cls()
        ledger.restore_state(state)
        return ledger

    @classmethod
    def from_json(cls, raw: str) -> NegativeMemoryLedger:
        loaded = json.loads(raw)
        if not isinstance(loaded, Mapping):
            raise ValueError("ledger checkpoint JSON must decode to an object")
        return cls.from_state(loaded)


# ---------------------------------------------------------------------------
# 2. Roofline / Bottleneck Architecture-Pivot Detector
# ---------------------------------------------------------------------------


class RooflinePivotConfig(BaseModel):
    """Configuration for roofline and bottleneck architecture-pivot detection."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    direction: Direction = "maximize"
    consecutive_threshold: int = Field(default=2, ge=1)
    min_relative_improvement: float = Field(default=0.02, ge=0.0)
    min_absolute_improvement: float = Field(default=1e-9, ge=0.0)
    roofline_utilization_pct: float = Field(default=80.0, gt=0.0, le=100.0)
    max_abs_err_threshold: float | None = Field(default=None, ge=0.0)
    vram_warning_mb: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _validate_config(self) -> RooflinePivotConfig:
        if isinstance(self.consecutive_threshold, bool):
            raise ValueError("consecutive_threshold must be an integer")
        return self


class PivotDirective(BaseModel):
    """Actionable architecture-level pivot recommendation for a stalled lineage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    family: str = Field(min_length=1)
    bottleneck: PivotBottleneck
    consecutive_count: int = Field(ge=1)
    evidence: str = Field(min_length=1)
    recommendation: str = Field(min_length=1)

    def format_line(self, *, max_chars: int = 240) -> str:
        """Render a concise single-line directive for prompts or scratchpads."""
        prefix = f"[pivot:{self.bottleneck} | {self.family} | x{self.consecutive_count}] "
        return _truncate(f"{prefix}{self.recommendation} ({self.evidence})", max_chars)


class _FamilyRooflineState(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    best_score: float | None = None
    streak_bottleneck: PivotBottleneck | None = None
    consecutive_count: int = Field(default=0, ge=0)
    trials_observed: int = Field(default=0, ge=0)
    active_directive: PivotDirective | None = None


class _PivotDetectorState(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    format: Literal[1] = 1
    config: RooflinePivotConfig
    families: dict[str, _FamilyRooflineState] = Field(default_factory=dict)


def _recommendation_for(
    bottleneck: PivotBottleneck,
    *,
    near_roofline: bool,
    vram_pressure: bool,
) -> str:
    if bottleneck == "memory":
        base = (
            "Memory bandwidth is near the hardware roofline; stop micro-tuning tile sizes and "
            "pivot to operator fusion, lower-precision storage/activations (FP16/BF16/FP8), "
            "shared-memory/register reuse, or memory layout changes to reduce bytes moved."
            if near_roofline
            else "Repeated memory-bound stalls without primary gain; pivot architecture via "
            "kernel fusion, coalesced/vectorized layout, shared-memory staging, or reduced-"
            "precision memory traffic instead of parameter micro-tuning."
        )
    elif bottleneck == "compute":
        base = (
            "Compute utilization is near the hardware roofline; stop parameter micro-tuning and "
            "pivot algorithmically via tensor-core/mixed-precision (BF16/FP8) math, lower-FLOP "
            "algebraic reformulation, or sparsity."
            if near_roofline
            else "Repeated compute-bound stalls without primary gain; pivot to tensor-core or "
            "mixed-precision math, algorithmic FLOP reduction, or warp-level restructuring instead "
            "of parameter micro-tuning."
        )
    elif bottleneck == "launch":
        base = (
            "Repeated launch-overhead-bound stalls; pivot to persistent kernels, CUDA graphs, "
            "multi-op fusion, or larger batched work per launch instead of per-kernel micro-tuning."
        )
    else:
        base = (
            "Repeated numerical accuracy failures; pivot to FP32/higher-precision accumulators, "
            "numerically stable formulations (online softmax, log-sum-exp, compensated summation), "
            "or guarded scaling before further performance tuning."
        )

    if vram_pressure:
        return (
            base + " Also reduce peak VRAM via tiling, activation recomputation, or in-place ops."
        )
    return base


class RooflinePivotDetector:
    """Detect consecutive roofline/bottleneck stalls and emit architecture pivots."""

    def __init__(self, config: RooflinePivotConfig | None = None) -> None:
        self.config = config or RooflinePivotConfig()
        self._families: dict[str, _FamilyRooflineState] = {}

    def _signed_delta(self, score: float, reference: float) -> float:
        if self.config.direction == "maximize":
            return score - reference
        return reference - score

    def _is_meaningful_gain(self, score: float, reference: float) -> bool:
        delta = self._signed_delta(score, reference)
        if delta <= self.config.min_absolute_improvement:
            return False
        scale = max(abs(reference), 1.0)
        return (delta / scale) >= self.config.min_relative_improvement

    def _resolve_bottleneck(
        self,
        *,
        raw_bottleneck: Any,
        bw_util: float | None,
        compute_util: float | None,
        max_abs_err: float | None,
        accuracy_passed: Any,
    ) -> PivotBottleneck | None:
        if isinstance(raw_bottleneck, str):
            norm = _norm_key(raw_bottleneck)
            if norm in _PIVOT_BOTTLENECKS:
                return norm  # type: ignore[return-value]
        if accuracy_passed is False:
            return "accuracy"
        if (
            self.config.max_abs_err_threshold is not None
            and max_abs_err is not None
            and max_abs_err > self.config.max_abs_err_threshold
        ):
            return "accuracy"
        threshold = self.config.roofline_utilization_pct
        bw_high = bw_util is not None and bw_util >= threshold
        compute_high = compute_util is not None and compute_util >= threshold
        if bw_high and (not compute_high or (bw_util or 0.0) >= (compute_util or 0.0)):
            return "memory"
        if compute_high:
            return "compute"
        return None

    def observe(
        self,
        *,
        family: str = _DEFAULT_FAMILY,
        bottleneck: str | None = None,
        score: float | None = None,
        bw_utilization_pct: float | None = None,
        compute_utilization_pct: float | None = None,
        peak_vram_mb: float | None = None,
        max_abs_err: float | None = None,
        sol_violation: bool | None = None,
        metrics: Mapping[str, Any] | None = None,
        telemetry: Mapping[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> PivotDirective | None:
        """Observe one trial's roofline/telemetry signal and emit a pivot if triggered."""
        clean_family = _collapse_ws(family) or _DEFAULT_FAMILY

        merged_metrics: dict[str, Any] = {}
        merged_telemetry: dict[str, Any] = {}
        if payload is not None:
            raw_pm = payload.get("metrics")
            if isinstance(raw_pm, Mapping):
                merged_metrics.update(raw_pm)
            raw_pt = payload.get("telemetry")
            if isinstance(raw_pt, Mapping):
                merged_telemetry.update(raw_pt)
        if metrics is not None:
            merged_metrics.update(metrics)
        if telemetry is not None:
            merged_telemetry.update(telemetry)

        raw_score = (
            score
            if score is not None
            else merged_metrics.get("score")
            if "score" in merged_metrics
            else (payload.get("score") if payload is not None else None)
        )
        raw_bw = (
            bw_utilization_pct
            if bw_utilization_pct is not None
            else merged_metrics.get(
                "bw_utilization_pct", merged_telemetry.get("bw_utilization_pct")
            )
        )
        raw_compute = (
            compute_utilization_pct
            if compute_utilization_pct is not None
            else merged_metrics.get(
                "compute_utilization_pct", merged_telemetry.get("compute_utilization_pct")
            )
        )
        raw_vram = (
            peak_vram_mb
            if peak_vram_mb is not None
            else merged_metrics.get("peak_vram_mb", merged_telemetry.get("peak_vram_mb"))
        )
        raw_err = (
            max_abs_err
            if max_abs_err is not None
            else merged_metrics.get("max_abs_err", merged_telemetry.get("max_abs_err"))
        )
        raw_sol = (
            sol_violation
            if sol_violation is not None
            else bool(merged_telemetry.get("sol_violation", False))
        )
        raw_bottleneck = (
            bottleneck
            if bottleneck is not None
            else merged_telemetry.get("bottleneck", merged_metrics.get("bottleneck"))
        )
        accuracy_passed = merged_telemetry.get("accuracy_passed")

        val_score = _optional_finite("score", raw_score)
        val_bw = _optional_finite("bw_utilization_pct", raw_bw)
        val_compute = _optional_finite("compute_utilization_pct", raw_compute)
        val_vram = _optional_finite("peak_vram_mb", raw_vram)
        val_err = _optional_finite("max_abs_err", raw_err)

        resolved_bottleneck = self._resolve_bottleneck(
            raw_bottleneck=raw_bottleneck,
            bw_util=val_bw,
            compute_util=val_compute,
            max_abs_err=val_err,
            accuracy_passed=accuracy_passed,
        )

        state = self._families.setdefault(clean_family, _FamilyRooflineState())
        state.trials_observed += 1

        meaningful_gain = False
        if not raw_sol and resolved_bottleneck != "accuracy" and val_score is not None:
            if state.best_score is None:
                state.best_score = val_score
            elif self._is_meaningful_gain(val_score, state.best_score):
                state.best_score = val_score
                meaningful_gain = True

        near_bw = (
            resolved_bottleneck == "memory"
            and val_bw is not None
            and val_bw >= self.config.roofline_utilization_pct
        )
        near_compute = (
            resolved_bottleneck == "compute"
            and val_compute is not None
            and val_compute >= self.config.roofline_utilization_pct
        )
        near_roofline = near_bw or near_compute

        if resolved_bottleneck is None:
            state.streak_bottleneck = None
            state.consecutive_count = 0
            state.active_directive = None
            return None

        if meaningful_gain and not near_roofline:
            state.streak_bottleneck = None
            state.consecutive_count = 0
            state.active_directive = None
            return None

        if state.streak_bottleneck == resolved_bottleneck:
            state.consecutive_count += 1
        else:
            state.streak_bottleneck = resolved_bottleneck
            state.consecutive_count = 1
            state.active_directive = None

        if state.consecutive_count < self.config.consecutive_threshold:
            state.active_directive = None
            return None

        vram_pressure = (
            self.config.vram_warning_mb is not None
            and val_vram is not None
            and val_vram >= self.config.vram_warning_mb
        )
        evidence_parts: list[str] = [
            f"bottleneck={resolved_bottleneck}",
            f"streak={state.consecutive_count}",
        ]
        if val_bw is not None:
            evidence_parts.append(f"bw_util={val_bw:.1f}%")
        if val_compute is not None:
            evidence_parts.append(f"compute_util={val_compute:.1f}%")
        if val_vram is not None:
            evidence_parts.append(f"peak_vram={val_vram:.1f}MB")
        if val_err is not None:
            evidence_parts.append(f"max_abs_err={val_err:.3e}")
        if val_score is not None:
            evidence_parts.append(f"score={val_score:.6g}")
        if state.best_score is not None:
            evidence_parts.append(f"best={state.best_score:.6g}")
        if near_roofline:
            evidence_parts.append("near_roofline=true")
        if raw_sol:
            evidence_parts.append("sol_violation=true")

        directive = PivotDirective(
            family=clean_family,
            bottleneck=resolved_bottleneck,
            consecutive_count=state.consecutive_count,
            evidence=", ".join(evidence_parts),
            recommendation=_recommendation_for(
                resolved_bottleneck,
                near_roofline=near_roofline,
                vram_pressure=vram_pressure,
            ),
        )
        state.active_directive = directive
        return directive

    def directive_for(self, family: str) -> PivotDirective | None:
        """Return the active PivotDirective for family, if any."""
        clean_family = _collapse_ws(family) or _DEFAULT_FAMILY
        state = self._families.get(clean_family)
        return state.active_directive if state is not None else None

    def active_directives(self) -> list[PivotDirective]:
        """Return all currently active pivot directives across families."""
        return [
            state.active_directive
            for state in self._families.values()
            if state.active_directive is not None
        ]

    def reset_family(self, family: str) -> None:
        """Clear tracked roofline streak and directive for family."""
        clean_family = _collapse_ws(family) or _DEFAULT_FAMILY
        self._families.pop(clean_family, None)

    def format_entries(
        self,
        *,
        max_items: int = 8,
        max_item_chars: int = 240,
    ) -> list[str]:
        """Return bounded single-line summaries for active pivot directives."""
        if max_items <= 0 or max_item_chars <= 0:
            return []
        directives = sorted(
            self.active_directives(),
            key=lambda item: (-item.consecutive_count, item.family),
        )
        return [item.format_line(max_chars=max_item_chars) for item in directives[:max_items]]

    def format_for_prompt(
        self,
        *,
        max_items: int = 8,
        max_chars: int = 1500,
    ) -> str:
        """Render active architecture-pivot directives as a bounded prompt section."""
        lines = self.format_entries(max_items=max_items, max_item_chars=max_chars)
        return _render_bullet_block(
            "Architecture Pivot Directives:",
            lines,
            max_items=max_items,
            max_chars=max_chars,
        )

    def checkpoint_state(self) -> dict[str, Any]:
        """Serialize detector configuration and per-family streaks to strict JSON."""
        state = _PivotDetectorState(config=self.config, families=self._families)
        return state.model_dump(mode="json")

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """Restore detector configuration and per-family state from a checkpoint."""
        saved = _PivotDetectorState.model_validate_json(json.dumps(dict(state), allow_nan=False))
        self.config = saved.config
        self._families = {k: v.model_copy(deep=True) for k, v in saved.families.items()}

    def to_json(self) -> str:
        """Serialize detector checkpoint to strict JSON."""
        return json.dumps(self.checkpoint_state(), allow_nan=False)

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> RooflinePivotDetector:
        detector = cls()
        detector.restore_state(state)
        return detector

    @classmethod
    def from_json(cls, raw: str) -> RooflinePivotDetector:
        loaded = json.loads(raw)
        if not isinstance(loaded, Mapping):
            raise ValueError("pivot detector checkpoint JSON must decode to an object")
        return cls.from_state(loaded)


# ---------------------------------------------------------------------------
# 3. Cross-Run Persistent Hardware/Domain Knowledge Base
# ---------------------------------------------------------------------------


class KBEntry(BaseModel):
    """One verified finding persisted across research campaigns."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: KBKind
    domain: str = Field(min_length=1)
    hardware: str = Field(default=_DEFAULT_HARDWARE, min_length=1)
    summary: str = Field(min_length=1)
    evidence: str = ""
    source_campaign: str = ""
    created_at: str = Field(default_factory=_utc_now_iso)

    def dedup_key(self) -> tuple[str, str, str, str]:
        """Normalized (kind, domain, hardware, summary) deduplication key."""
        return (
            self.kind,
            _norm_key(self.domain),
            _norm_key(self.hardware),
            _norm_key(self.summary),
        )

    def format_line(self, *, max_chars: int = 240) -> str:
        """Render a concise single-line summary for prompts or scratchpads."""
        prefix = f"[{self.kind} | {self.domain} | {self.hardware}] "
        body = f"{self.summary} — {self.evidence}" if self.evidence else self.summary
        return _truncate(prefix + body, max_chars)


def format_kb_entry(entry: KBEntry, *, max_chars: int = 240) -> str:
    """Format a KBEntry as a single bounded prompt line."""
    return entry.format_line(max_chars=max_chars)


class PersistentKB:
    """Atomic JSONL-backed cross-run knowledge base for hardware/domain findings."""

    def __init__(self, kb_path: str | Path) -> None:
        self.kb_path = Path(kb_path)
        self._lock_path = self.kb_path.with_name(f".{self.kb_path.name}.lock")

    def _read_entries_unlocked(self) -> list[KBEntry]:
        try:
            raw = self.kb_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        entries: list[KBEntry] = []
        seen: set[tuple[str, str, str, str]] = set()
        for line_no, line in enumerate(raw.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = KBEntry.model_validate_json(stripped)
            except Exception as exc:
                raise ValueError(f"Malformed KB entry at {self.kb_path}:{line_no}: {exc}") from exc
            key = entry.dedup_key()
            if key not in seen:
                seen.add(key)
                entries.append(entry)
        return entries

    def _write_entries_atomic(self, entries: Sequence[KBEntry]) -> None:
        self.kb_path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(entry.model_dump_json() + "\n" for entry in entries)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.kb_path.parent,
                prefix=f".{self.kb_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.kb_path)
        except Exception:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            raise

    def load_all(self) -> list[KBEntry]:
        """Load all deduplicated entries from disk; returns empty list if missing."""
        return self._read_entries_unlocked()

    def __len__(self) -> int:
        return len(self.load_all())

    def _build_entry(
        self,
        entry: KBEntry | None,
        *,
        kind: KBKind | None,
        domain: str | None,
        hardware: str,
        summary: str | None,
        evidence: str,
        source_campaign: str,
        created_at: str | None,
    ) -> KBEntry:
        if entry is not None:
            return KBEntry(
                kind=entry.kind,
                domain=_collapse_ws(entry.domain),
                hardware=_collapse_ws(entry.hardware) or _DEFAULT_HARDWARE,
                summary=_collapse_ws(entry.summary),
                evidence=_collapse_ws(entry.evidence),
                source_campaign=_collapse_ws(entry.source_campaign),
                created_at=_collapse_ws(entry.created_at) or _utc_now_iso(),
            )
        if kind is None or domain is None or summary is None:
            raise ValueError("kind, domain, and summary are required when entry is not provided")
        return KBEntry(
            kind=kind,
            domain=_collapse_ws(domain),
            hardware=_collapse_ws(hardware) or _DEFAULT_HARDWARE,
            summary=_collapse_ws(summary),
            evidence=_collapse_ws(evidence),
            source_campaign=_collapse_ws(source_campaign),
            created_at=_collapse_ws(created_at) if created_at else _utc_now_iso(),
        )

    def add(
        self,
        entry: KBEntry | None = None,
        *,
        kind: KBKind | None = None,
        domain: str | None = None,
        hardware: str = _DEFAULT_HARDWARE,
        summary: str | None = None,
        evidence: str = "",
        source_campaign: str = "",
        created_at: str | None = None,
    ) -> KBEntry:
        """Atomically persist one entry, deduplicating identical keys."""
        candidate = self._build_entry(
            entry,
            kind=kind,
            domain=domain,
            hardware=hardware,
            summary=summary,
            evidence=evidence,
            source_campaign=source_campaign,
            created_at=created_at,
        )
        self.kb_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self._lock_path)):
            existing = self._read_entries_unlocked()
            key = candidate.dedup_key()
            for idx, item in enumerate(existing):
                if item.dedup_key() == key:
                    if not item.evidence and candidate.evidence:
                        updated = item.model_copy(update={"evidence": candidate.evidence})
                        existing[idx] = updated
                        self._write_entries_atomic(existing)
                        return updated
                    return item
            existing.append(candidate)
            self._write_entries_atomic(existing)
            return candidate

    def add_many(self, entries: Sequence[KBEntry]) -> int:
        """Atomically persist multiple entries, returning the count of newly added records."""
        if not entries:
            return 0
        normalized = [
            self._build_entry(
                item,
                kind=None,
                domain=None,
                hardware=_DEFAULT_HARDWARE,
                summary=None,
                evidence="",
                source_campaign="",
                created_at=None,
            )
            for item in entries
        ]
        self.kb_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self._lock_path)):
            existing = self._read_entries_unlocked()
            index_by_key = {item.dedup_key(): idx for idx, item in enumerate(existing)}
            added = 0
            mutated = False
            for candidate in normalized:
                key = candidate.dedup_key()
                existing_idx = index_by_key.get(key)
                if existing_idx is not None:
                    prev = existing[existing_idx]
                    if not prev.evidence and candidate.evidence:
                        existing[existing_idx] = prev.model_copy(
                            update={"evidence": candidate.evidence}
                        )
                        mutated = True
                    continue
                index_by_key[key] = len(existing)
                existing.append(candidate)
                added += 1
                mutated = True
            if mutated:
                self._write_entries_atomic(existing)
            return added

    def import_killed(
        self,
        ledger: NegativeMemoryLedger,
        *,
        domain: str,
        hardware: str = _DEFAULT_HARDWARE,
        source_campaign: str = "",
    ) -> int:
        """Export killed hypotheses from a ledger into the cross-run KB."""
        to_add = [
            KBEntry(
                kind="killed",
                domain=domain,
                hardware=hardware,
                summary=item.summary,
                evidence=(
                    f"{item.reason.value}: {item.evidence}" if item.evidence else item.reason.value
                ),
                source_campaign=source_campaign,
                created_at=item.last_seen_at or item.recorded_at,
            )
            for item in ledger.entries
        ]
        return self.add_many(to_add)

    def query(
        self,
        *,
        domain: str | None = None,
        hardware: str | None = None,
        kind: KBKind | None = None,
        limit: int | None = None,
    ) -> list[KBEntry]:
        """Query entries by optional domain, hardware, and kind (newest first)."""
        if limit is not None and limit <= 0:
            return []
        norm_domain = _norm_key(domain) if domain is not None else None
        norm_hardware = _norm_key(hardware) if hardware is not None else None

        entries = self.load_all()
        matched: list[KBEntry] = []
        for entry in reversed(entries):
            if kind is not None and entry.kind != kind:
                continue
            if norm_domain is not None and _norm_key(entry.domain) != norm_domain:
                continue
            if norm_hardware is not None and _norm_key(entry.hardware) != norm_hardware:
                continue
            matched.append(entry)
            if limit is not None and len(matched) >= limit:
                break
        return matched

    def format_entries(
        self,
        *,
        domain: str | None = None,
        hardware: str | None = None,
        kind: KBKind | None = None,
        limit: int = 8,
        max_item_chars: int = 240,
    ) -> list[str]:
        """Return bounded single-line summaries matching the given filters."""
        if limit <= 0 or max_item_chars <= 0:
            return []
        return [
            entry.format_line(max_chars=max_item_chars)
            for entry in self.query(domain=domain, hardware=hardware, kind=kind, limit=limit)
        ]

    def format_for_prompt(
        self,
        *,
        domain: str | None = None,
        hardware: str | None = None,
        kind: KBKind | None = None,
        max_items: int = 8,
        max_chars: int = 1500,
    ) -> str:
        """Render matching cross-run KB findings as a bounded prompt section."""
        if max_items <= 0 or max_chars <= 0:
            return ""
        lines = self.format_entries(
            domain=domain,
            hardware=hardware,
            kind=kind,
            limit=max_items,
            max_item_chars=max_chars,
        )
        return _render_bullet_block(
            "Prior Cross-Run Knowledge:",
            lines,
            max_items=max_items,
            max_chars=max_chars,
        )
