"""Seed-aware incumbent comparisons and diverse parent selection."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from math import copysign, inf, isfinite, sqrt
from statistics import fmean, variance
from typing import Literal

from research_swarm.swarm.interfaces import (
    CampaignSpec,
    Candidate,
    ConstraintOp,
    MetricConstraint,
    ReferenceBaseline,
    Result,
)


@dataclass(frozen=True)
class ConstraintViolation:
    """One failed metric constraint on a candidate observation."""

    metric: str
    op: ConstraintOp
    threshold: float
    observed: float | None
    required: bool
    reason: Literal["missing", "non_finite", "violated"]


@dataclass(frozen=True)
class ConstraintEvaluation:
    """Structured result of checking candidate metrics against declared constraints."""

    satisfied: bool
    violations: tuple[ConstraintViolation, ...] = ()
    required_violations: tuple[ConstraintViolation, ...] = ()
    advisory_violations: tuple[ConstraintViolation, ...] = ()


def _check_op(observed: float, op: ConstraintOp, threshold: float) -> bool:
    if op == "<=":
        return observed <= threshold
    if op == "<":
        return observed < threshold
    if op == ">=":
        return observed >= threshold
    if op == ">":
        return observed > threshold
    return observed == threshold


def evaluate_constraints(
    metrics: Mapping[str, float],
    constraints: Sequence[MetricConstraint],
) -> ConstraintEvaluation:
    """Evaluate observed metrics against required and advisory MetricConstraints."""
    if not constraints:
        return ConstraintEvaluation(satisfied=True)
    violations: list[ConstraintViolation] = []
    for constraint in constraints:
        raw = metrics.get(constraint.metric)
        if raw is None:
            violations.append(
                ConstraintViolation(
                    metric=constraint.metric,
                    op=constraint.op,
                    threshold=constraint.threshold,
                    observed=None,
                    required=constraint.required,
                    reason="missing",
                )
            )
            continue
        if isinstance(raw, bool) or not isfinite(raw):
            violations.append(
                ConstraintViolation(
                    metric=constraint.metric,
                    op=constraint.op,
                    threshold=constraint.threshold,
                    observed=None,
                    required=constraint.required,
                    reason="non_finite",
                )
            )
            continue
        observed = float(raw)
        if not _check_op(observed, constraint.op, constraint.threshold):
            violations.append(
                ConstraintViolation(
                    metric=constraint.metric,
                    op=constraint.op,
                    threshold=constraint.threshold,
                    observed=observed,
                    required=constraint.required,
                    reason="violated",
                )
            )
    all_violations = tuple(violations)
    required_violations = tuple(v for v in all_violations if v.required)
    advisory_violations = tuple(v for v in all_violations if not v.required)
    return ConstraintEvaluation(
        satisfied=not required_violations,
        violations=all_violations,
        required_violations=required_violations,
        advisory_violations=advisory_violations,
    )


def merge_constraint_evaluations(
    evaluations: Sequence[ConstraintEvaluation],
) -> ConstraintEvaluation:
    """Combine constraint evaluations across replicates, deduplicating identical violations."""
    seen: set[ConstraintViolation] = set()
    merged: list[ConstraintViolation] = []
    for evaluation in evaluations:
        for violation in evaluation.violations:
            if violation not in seen:
                seen.add(violation)
                merged.append(violation)
    all_violations = tuple(merged)
    required_violations = tuple(v for v in all_violations if v.required)
    advisory_violations = tuple(v for v in all_violations if not v.required)
    return ConstraintEvaluation(
        satisfied=not required_violations,
        violations=all_violations,
        required_violations=required_violations,
        advisory_violations=advisory_violations,
    )


@dataclass(frozen=True)
class BaselineComparison:
    """Comparison of a candidate score and auxiliary metrics against one reference baseline."""

    name: str
    baseline_score: float
    observed_score: float
    improvement: float
    beats: bool
    metric_deltas: dict[str, float]


def compare_against_baselines(
    score: float,
    baselines: Sequence[ReferenceBaseline],
    *,
    minimize: bool = True,
    metrics: Mapping[str, float] | None = None,
    min_margin: float = 0.0,
) -> dict[str, BaselineComparison]:
    """Compare a candidate score against all named reference baselines."""
    if isinstance(score, bool) or not isfinite(score):
        raise ValueError("score must be finite")
    if isinstance(min_margin, bool) or not isfinite(min_margin) or min_margin < 0:
        raise ValueError("min_margin must be finite and nonnegative")
    observed_score = float(score)
    comparisons: dict[str, BaselineComparison] = {}
    for baseline in baselines:
        improvement = (
            baseline.score - observed_score if minimize else observed_score - baseline.score
        )
        beats = improvement > 0.0 if min_margin == 0.0 else improvement >= min_margin
        deltas: dict[str, float] = {}
        if metrics is not None:
            for metric_name, base_val in baseline.metrics.items():
                raw = metrics.get(metric_name)
                if raw is not None and not isinstance(raw, bool) and isfinite(raw):
                    deltas[metric_name] = float(raw) - base_val
        comparisons[baseline.name] = BaselineComparison(
            name=baseline.name,
            baseline_score=baseline.score,
            observed_score=observed_score,
            improvement=improvement,
            beats=beats,
            metric_deltas=deltas,
        )
    return comparisons


def meets_baseline_floor(
    score: float,
    baselines: Sequence[ReferenceBaseline],
    baseline_name: str,
    *,
    minimize: bool = True,
    metrics: Mapping[str, float] | None = None,
    min_margin: float = 0.0,
) -> BaselineComparison:
    """Compare a candidate score against one required named reference baseline floor."""
    comparisons = compare_against_baselines(
        score,
        baselines,
        minimize=minimize,
        metrics=metrics,
        min_margin=min_margin,
    )
    if baseline_name not in comparisons:
        raise ValueError(f"Unknown reference baseline: {baseline_name!r}")
    return comparisons[baseline_name]


@dataclass(frozen=True)
class Comparison:
    decision: Literal["replicate", "retain", "promote"]
    gain: float | None
    z_score: float | None
    paired_seeds: int = 0
    reason: str | None = None


def compare_seeds(
    incumbent: Mapping[int, float],
    challenger: Mapping[int, float],
    *,
    minimize: bool = True,
    min_replicates: int = 2,
    seed_std: float = 0.0,
    threshold: float = 1.96,
    min_improvement_margin: float = 0.0,
) -> Comparison:
    """Compare independent seed means at the same fidelity, metric and panel.

    Each recipe's observations are keyed by distinct evaluation seed.
    When incumbent and challenger share at least min_replicates seeds,
    paired seed differences cancel shared seed-difficulty variance; otherwise
    an unpaired two-sample mean-and-variance test is used.
    Calibration supplies a standard-deviation floor, so two lucky identical
    measurements cannot erase known seed noise.
    """
    if min_replicates < 2 or not isfinite(seed_std) or seed_std < 0:
        raise ValueError("need at least two replicates and a finite nonnegative seed_std")
    if not isfinite(threshold) or threshold < 0:
        raise ValueError("threshold must be finite and nonnegative")
    if (
        isinstance(min_improvement_margin, bool)
        or not isfinite(min_improvement_margin)
        or min_improvement_margin < 0
    ):
        raise ValueError("min_improvement_margin must be finite and nonnegative")
    for scores in (incumbent, challenger):
        if any(not isfinite(score) for score in scores.values()):
            raise ValueError("scores must be finite")
    if min(len(incumbent), len(challenger)) < min_replicates:
        return Comparison("replicate", None, None, paired_seeds=0, reason="insufficient_replicates")

    common_seeds = sorted(set(incumbent) & set(challenger))
    if len(common_seeds) >= min_replicates:
        diffs = [
            (incumbent[s] - challenger[s]) if minimize else (challenger[s] - incumbent[s])
            for s in common_seeds
        ]
        gain = fmean(diffs)
        error = sqrt(max(variance(diffs), 2.0 * seed_std**2) / len(diffs))
        paired_seeds = len(common_seeds)
    else:
        gain = fmean(challenger.values()) - fmean(incumbent.values())
        if minimize:
            gain = -gain
        error = sqrt(
            sum(
                max(variance(scores.values()), seed_std**2) / len(scores)
                for scores in (incumbent, challenger)
            )
        )
        paired_seeds = 0
    z_score = gain / error if error else copysign(inf, gain) if gain else 0.0
    meets_margin = gain > 0.0 if min_improvement_margin == 0.0 else gain >= min_improvement_margin
    if meets_margin and z_score >= threshold:
        return Comparison("promote", gain, z_score, paired_seeds=paired_seeds, reason="promoted")
    if gain <= 0.0:
        reason = "non_positive_gain"
    elif not meets_margin:
        reason = "below_margin"
    else:
        reason = "insufficient_confidence"
    return Comparison("retain", gain, z_score, paired_seeds=paired_seeds, reason=reason)


@dataclass(frozen=True)
class FalsificationRecord:
    """Record of a candidate that completed confirmation replicates but failed promotion."""

    candidate_id: str
    candidate_key: str
    reason: Literal["falsified_multiseed"]
    incumbent_key: str
    incumbent_mean: float
    candidate_mean: float
    gain: float | None
    z_score: float | None
    replicates: int
    seed_scores: dict[int, float]


@dataclass(frozen=True)
class ReplicatedEvaluation:
    """Deterministic multi-seed confirmation, constraint, and falsification state."""

    selected: tuple[Result, float, int] | None
    selected_key: str | None
    groups: dict[str, dict[int, Result]]
    confirmed: frozenset[str]
    falsified: dict[str, FalsificationRecord]
    disqualified: dict[str, ConstraintEvaluation]


def evaluate_replicated(
    spec: CampaignSpec,
    archive: Sequence[Result],
    *,
    key_fn: Callable[[Candidate], str],
    min_replicates: int = 2,
    seed_std: float = 0.0,
    threshold: float = 1.96,
    min_improvement_margin: float = 0.0,
) -> ReplicatedEvaluation:
    """Evaluate full-fidelity replicate groups with constraints, baselines, and falsification."""
    compare_seeds(
        {},
        {},
        min_replicates=min_replicates,
        seed_std=seed_std,
        threshold=threshold,
        min_improvement_margin=min_improvement_margin,
    )
    raw_groups: dict[str, dict[int, Result]] = defaultdict(dict)
    disqualified_evals: dict[str, list[ConstraintEvaluation]] = defaultdict(list)
    completed_at: dict[str, int] = {}
    for idx, result in enumerate(archive):
        trial = result.attempt.trial
        if (
            trial.campaign_id != spec.campaign_id
            or trial.fidelity != spec.fidelity
            or result.status != "ok"
        ):
            continue
        key = key_fn(trial.candidate)
        if spec.constraints:
            ce = evaluate_constraints(result.metrics, spec.constraints)
            if not ce.satisfied:
                disqualified_evals[key].append(ce)
        score = result.metrics.get(spec.metric)
        if score is not None and not isinstance(score, bool) and isfinite(score):
            raw_groups[key].setdefault(trial.seed, result)
            if key not in completed_at and len(raw_groups[key]) >= min_replicates:
                completed_at[key] = idx

    disqualified = {k: merge_constraint_evaluations(v) for k, v in disqualified_evals.items()}
    valid_groups = {k: seeds for k, seeds in raw_groups.items() if k not in disqualified}
    completed_keys = sorted(
        (k for k in valid_groups if k in completed_at), key=lambda k: completed_at[k]
    )

    minimize = spec.direction == "minimize"
    leader_key: str | None = None
    leader_scores: dict[int, float] = {}
    selected: tuple[Result, float, int] | None = None
    confirmed: set[str] = set()
    falsified: dict[str, FalsificationRecord] = {}

    for key in completed_keys:
        replicates = valid_groups[key]
        scores = {seed: float(r.metrics[spec.metric]) for seed, r in replicates.items()}
        mean = fmean(scores.values())
        passes_baseline = (
            True
            if spec.baseline_floor is None
            else meets_baseline_floor(
                mean,
                spec.reference_baselines,
                spec.baseline_floor,
                minimize=minimize,
                min_margin=min_improvement_margin,
            ).beats
        )
        rep = replicates[min(scores, key=lambda seed: abs(scores[seed] - mean))]
        if leader_key is None:
            confirmed.add(key)
            if passes_baseline:
                leader_key = key
                leader_scores = scores
                selected = (rep, mean, len(scores))
            continue
        comparison = compare_seeds(
            leader_scores,
            scores,
            minimize=minimize,
            min_replicates=min_replicates,
            seed_std=seed_std,
            threshold=threshold,
            min_improvement_margin=min_improvement_margin,
        )
        if comparison.decision == "promote" and passes_baseline:
            leader_key = key
            leader_scores = scores
            selected = (rep, mean, len(scores))
            confirmed.add(key)
        else:
            first_result = next(iter(replicates.values()))
            falsified[key] = FalsificationRecord(
                candidate_id=first_result.attempt.trial.candidate.candidate_id,
                candidate_key=key,
                reason="falsified_multiseed",
                incumbent_key=leader_key,
                incumbent_mean=fmean(leader_scores.values()),
                candidate_mean=mean,
                gain=comparison.gain,
                z_score=comparison.z_score,
                replicates=len(scores),
                seed_scores=dict(scores),
            )

    return ReplicatedEvaluation(
        selected=selected,
        selected_key=leader_key,
        groups=valid_groups,
        confirmed=frozenset(confirmed),
        falsified=falsified,
        disqualified=disqualified,
    )


@dataclass(frozen=True)
class Parent:
    candidate_id: str
    family: str
    score: float
    # Recipe features exclude evaluation seeds and candidate identifiers.
    features: frozenset[str]


def island_parents(
    population: Sequence[Parent],
    count: int,
    *,
    minimize: bool = True,
    per_family: int = 1,
    novelty_weight: float = 0.25,
    clade_scores: Mapping[str, float] | None = None,
    cmp_weight: float = 0.0,
) -> list[Parent]:
    """Select across families without replacement using rank, CMP, and Jaccard novelty."""
    if (
        count < 0
        or per_family < 1
        or not isfinite(novelty_weight)
        or not 0 <= novelty_weight <= 1
        or not isfinite(cmp_weight)
        or not 0 <= cmp_weight <= 1
        or novelty_weight + cmp_weight > 1
    ):
        raise ValueError("invalid parent selection limits")
    if any(not isfinite(parent.score) for parent in population):
        raise ValueError("scores must be finite")
    if len({p.candidate_id for p in population}) != len(population):
        raise ValueError("expected one score per candidate")

    cmp_norm: dict[str, float] = {}
    if clade_scores is not None and cmp_weight > 0:
        present: dict[str, float] = {}
        for parent in population:
            if parent.candidate_id in clade_scores:
                val = clade_scores[parent.candidate_id]
                if not isfinite(val):
                    raise ValueError("clade scores must be finite")
                present[parent.candidate_id] = float(val)
        if present:
            lo = min(present.values())
            hi = max(present.values())
            span = hi - lo
            cmp_norm = {
                cid: ((val - lo) / span if span > 0 else 1.0) for cid, val in present.items()
            }

    ranked = sorted(population, key=lambda p: (p.score if minimize else -p.score, p.candidate_id))
    selected: list[Parent] = []
    used: dict[str, int] = defaultdict(int)
    effective_cmp_weight = cmp_weight if cmp_norm else 0.0
    quality_weight = 1 - novelty_weight - effective_cmp_weight

    def priority(item: tuple[int, Parent]) -> tuple[int, float, int]:
        rank, parent = item
        quality = 1 - rank / max(1, len(population) - 1)
        distances = []
        for other in selected:
            union = parent.features | other.features
            distance = 1 - len(parent.features & other.features) / len(union) if union else 0
            distances.append(distance)
        novelty = min(distances, default=1.0)
        cmp_val = cmp_norm.get(parent.candidate_id, quality)
        priority_score = (
            quality_weight * quality + effective_cmp_weight * cmp_val + novelty_weight * novelty
        )
        return -used[parent.family], priority_score, -rank

    remaining = list(enumerate(ranked))
    while remaining and len(selected) < count:
        eligible = [item for item in remaining if used[item[1].family] < per_family]
        if not eligible:
            break
        chosen = max(eligible, key=priority)
        remaining.remove(chosen)
        parent = chosen[1]
        used[parent.family] += 1
        selected.append(parent)
    return selected
