"""The campaign's attempt history and its default comparable-fidelity selection rule."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import fmean

from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.selection import (
    BaselineComparison,
    ConstraintEvaluation,
    ConstraintViolation,
    compare_against_baselines,
    evaluate_constraints,
    meets_baseline_floor,
    merge_constraint_evaluations,
)


@dataclass(frozen=True)
class Ranked:
    result: Result
    score: float
    replicates: int


class Population:
    def __init__(self, spec: CampaignSpec, *, min_replicates: int = 1) -> None:
        if min_replicates < 1:
            raise ValueError("min_replicates must be positive")
        self.spec = spec
        self.min_replicates = min_replicates
        self._archive: list[Result] = []
        self._candidates: dict[str, Candidate] = {}
        self._groups: dict[tuple[float, str], dict[int, Result]] = defaultdict(dict)
        self._constraint_evals: dict[tuple[float, str], list[ConstraintEvaluation]] = defaultdict(
            list
        )
        self._disqualified: set[tuple[float, str]] = set()

    @property
    def archive(self) -> Sequence[Result]:
        return tuple(self._archive)

    def add(self, result: Result) -> None:
        trial = result.attempt.trial
        if trial.campaign_id != self.spec.campaign_id:
            raise ValueError("Observation belongs to another campaign")
        self._archive.append(result)
        self._candidates[trial.candidate.candidate_id] = trial.candidate
        group_key = (trial.fidelity, trial.candidate.candidate_id)
        if result.status == "ok" and self.spec.constraints:
            evaluation = evaluate_constraints(result.metrics, self.spec.constraints)
            if evaluation.violations:
                self._constraint_evals[group_key].append(evaluation)
            if not evaluation.satisfied:
                self._disqualified.add(group_key)
        score = result.metrics.get(self.spec.metric)
        if result.status == "ok" and score is not None and math.isfinite(score):
            self._groups[group_key][trial.seed] = result

    def lineage(self, candidate_id: str) -> tuple[str, ...]:
        return self._candidates[candidate_id].parents

    def disqualified(self, fidelity: float, candidate_id: str) -> bool:
        return (fidelity, candidate_id) in self._disqualified

    def constraint_evaluation(self, fidelity: float, candidate_id: str) -> ConstraintEvaluation:
        evals = self._constraint_evals.get((fidelity, candidate_id))
        if not evals:
            return ConstraintEvaluation(satisfied=True)
        return merge_constraint_evaluations(evals)

    def violations(self, fidelity: float, candidate_id: str) -> tuple[ConstraintViolation, ...]:
        return self.constraint_evaluation(fidelity, candidate_id).violations

    def baseline_comparisons(
        self,
        score: float,
        *,
        metrics: Mapping[str, float] | None = None,
        min_margin: float | None = None,
    ) -> dict[str, BaselineComparison]:
        margin = (
            max(self.spec.min_delta, self.spec.min_improvement_margin)
            if min_margin is None
            else min_margin
        )
        return compare_against_baselines(
            score,
            self.spec.reference_baselines,
            minimize=self.spec.direction == "minimize",
            metrics=metrics,
            min_margin=margin,
        )

    def meets_baseline_floor(self, score: float, *, min_margin: float | None = None) -> bool:
        if self.spec.baseline_floor is None:
            return True
        margin = (
            max(self.spec.min_delta, self.spec.min_improvement_margin)
            if min_margin is None
            else min_margin
        )
        return meets_baseline_floor(
            score,
            self.spec.reference_baselines,
            self.spec.baseline_floor,
            minimize=self.spec.direction == "minimize",
            min_margin=margin,
        ).beats

    def measure(self, fidelity: float, candidate_id: str) -> Ranked:
        runs = self._groups[fidelity, candidate_id]
        return Ranked(
            min(runs.values(), key=lambda r: r.attempt.trial.trial_id),
            fmean(r.metrics[self.spec.metric] for r in runs.values()),
            len(runs),
        )

    def ranked(
        self,
        *,
        family: str | None = None,
        require_baseline_floor: bool = False,
    ) -> list[Ranked]:
        eligible = [
            key
            for key, runs in self._groups.items()
            if len(runs) >= self.min_replicates
            and key not in self._disqualified
            and (family is None or self._candidates[key[1]].family == family)
        ]
        if not eligible:
            return []
        fidelity = max(key[0] for key in eligible)
        ranked = [self.measure(*key) for key in eligible if key[0] == fidelity]
        if require_baseline_floor and self.spec.baseline_floor is not None:
            ranked = [item for item in ranked if self.meets_baseline_floor(item.score)]
        sign = 1 if self.spec.direction == "minimize" else -1
        # Serial greedy keeps the first observation at a tied score. Parallel
        # campaigns need an ID tie-break because completion order can vary.
        if self.spec.max_workers != 1 or self.spec.top_k != 1:
            ranked.sort(key=lambda item: item.result.attempt.trial.candidate.candidate_id)
        ranked.sort(key=lambda item: sign * item.score)
        return ranked

    def top(
        self,
        *,
        family: str | None = None,
        require_baseline_floor: bool = False,
    ) -> list[Ranked]:
        return self.ranked(family=family, require_baseline_floor=require_baseline_floor)[
            : self.spec.top_k
        ]
