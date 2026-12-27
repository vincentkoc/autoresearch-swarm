"""The campaign's attempt history and its default comparable-fidelity selection rule."""

from __future__ import annotations

import heapq
import math
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from statistics import fmean
from typing import overload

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


class _ArchiveView(Sequence[Result]):
    """Read-only fixed prefix of an append-only archive; creation does not copy history."""

    def __init__(self, records: list[Result]) -> None:
        self._records = records
        self._length = len(records)

    def __len__(self) -> int:
        return self._length

    @overload
    def __getitem__(self, index: int) -> Result: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[Result, ...]: ...

    def __getitem__(self, index: int | slice) -> Result | tuple[Result, ...]:
        if isinstance(index, slice):
            return tuple(self._records[i] for i in range(*index.indices(self._length)))
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError("archive index out of range")
        return self._records[index]


@dataclass(frozen=True)
class Ranked:
    result: Result
    score: float
    replicates: int


# Heap keys contain score, serial ordinal (or zero for parallel), ID and version.
_HeapEntry = tuple[float, int, str, int]


class Population:
    def __init__(
        self,
        spec: CampaignSpec,
        *,
        min_replicates: int = 1,
        incremental_index: bool = True,
    ) -> None:
        if min_replicates < 1:
            raise ValueError("min_replicates must be positive")
        self.spec = spec
        self.min_replicates = min_replicates
        self.incremental_index = incremental_index
        self._archive: list[Result] = []
        self._archive_view: Sequence[Result] | None = None
        self._candidates: dict[str, Candidate] = {}
        self._groups: dict[tuple[float, str], dict[int, Result]] = defaultdict(dict)
        # Ordinals preserve serial ties after metadata replacement.
        self._eligible_by_fidelity: dict[float, set[str]] = {}
        self._eligible_by_family: dict[str, dict[float, set[str]]] = {}
        self._candidate_fidelities: dict[str, set[float]] = defaultdict(set)
        self._group_order: dict[tuple[float, str], int] = {}
        self._versions: dict[tuple[float, str], int] = defaultdict(int)
        self._heaps: dict[tuple[str | None, float, bool], list[_HeapEntry]] = {}
        self._measured: dict[tuple[float, str], Ranked] = {}
        self._ranked_cache: dict[tuple[str | None, bool], list[Ranked]] = {}
        self._constraint_evals: dict[tuple[float, str], list[ConstraintEvaluation]] = defaultdict(
            list
        )
        self._disqualified: set[tuple[float, str]] = set()

    @property
    def archive(self) -> Sequence[Result]:
        if not self.incremental_index:
            return tuple(self._archive)
        if self._archive_view is None:
            self._archive_view = _ArchiveView(self._archive)
        return self._archive_view

    def add(self, result: Result) -> None:
        trial = result.attempt.trial
        if trial.campaign_id != self.spec.campaign_id:
            raise ValueError("Observation belongs to another campaign")
        self._archive.append(result)
        self._archive_view = None
        cid = trial.candidate.candidate_id
        touched: set[tuple[float, str]] = set()
        previous = self._candidates.get(cid)
        self._candidates[cid] = trial.candidate
        if (
            self.incremental_index
            and previous is not None
            and previous.family != trial.candidate.family
        ):
            # Failed results also replace family metadata for all fidelities.
            for fid in self._candidate_fidelities[cid]:
                touched.add((fid, cid))
                self._remove_member(self._eligible_by_family[previous.family], fid, cid)
                family_index = self._eligible_by_family.setdefault(trial.candidate.family, {})
                family_index.setdefault(fid, set()).add(cid)
            self._ranked_cache.clear()
        group_key = (trial.fidelity, cid)
        if result.status == "ok" and self.spec.constraints:
            evaluation = evaluate_constraints(result.metrics, self.spec.constraints)
            if evaluation.violations:
                self._constraint_evals[group_key].append(evaluation)
            if not evaluation.satisfied:
                self._disqualified.add(group_key)
                touched.add(group_key)
                if self.incremental_index:
                    self._remove_member(self._eligible_by_fidelity, trial.fidelity, cid)
                    family_index = self._eligible_by_family.get(trial.candidate.family, {})
                    self._remove_member(family_index, trial.fidelity, cid)
                    self._candidate_fidelities[cid].discard(trial.fidelity)
                    self._ranked_cache.clear()
        score = result.metrics.get(self.spec.metric)
        if result.status == "ok" and score is not None and math.isfinite(score):
            if self.incremental_index:
                self._group_order.setdefault(group_key, len(self._group_order))
            runs = self._groups[group_key]
            runs[trial.seed] = result
            touched.add(group_key)
            self._measured.pop(group_key, None)
            self._ranked_cache.clear()
            if (
                self.incremental_index
                and len(runs) >= self.min_replicates
                and group_key not in self._disqualified
            ):
                self._eligible_by_fidelity.setdefault(trial.fidelity, set()).add(cid)
                family_index = self._eligible_by_family.setdefault(trial.candidate.family, {})
                family_index.setdefault(trial.fidelity, set()).add(cid)
                self._candidate_fidelities[cid].add(trial.fidelity)

        if self.incremental_index:
            for key in touched:
                self._versions[key] += 1
                self._refresh_heaps(key, previous.family if previous is not None else None)

    @staticmethod
    def _remove_member(index: dict[float, set[str]], fidelity: float, cid: str) -> None:
        members = index.get(fidelity)
        if members is not None:
            members.discard(cid)
            if not members:
                del index[fidelity]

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
        key = (fidelity, candidate_id)
        if self.incremental_index:
            cached = self._measured.get(key)
            if cached is not None:
                return cached
        runs = self._groups[key]
        ranked_item = Ranked(
            min(runs.values(), key=lambda r: r.attempt.trial.trial_id),
            fmean(r.metrics[self.spec.metric] for r in runs.values()),
            len(runs),
        )
        if self.incremental_index:
            self._measured[key] = ranked_item
        return ranked_item

    def _membership(self, family: str | None) -> dict[float, set[str]]:
        return (
            self._eligible_by_fidelity
            if family is None
            else self._eligible_by_family.get(family, {})
        )

    def _heap_entry(self, fidelity: float, cid: str) -> _HeapEntry:
        item = self.measure(fidelity, cid)
        score = item.score if self.spec.direction == "minimize" else -item.score
        serial = self.spec.max_workers == 1 and self.spec.top_k == 1
        order = self._group_order[fidelity, cid] if serial else 0
        return score, order, cid, self._versions[fidelity, cid]

    def _build_heap(self, family: str | None, fidelity: float, floor: bool) -> list[_HeapEntry]:
        heap = [
            self._heap_entry(fidelity, cid)
            for cid in self._membership(family).get(fidelity, ())
            if not floor or self.meets_baseline_floor(self.measure(fidelity, cid).score)
        ]
        heapq.heapify(heap)
        return heap

    def _refresh_heaps(self, key: tuple[float, str], old_family: str | None) -> None:
        fidelity, cid = key
        family = self._candidates[cid].family
        for scope in {None, family, old_family}:
            members = self._membership(scope).get(fidelity, ())
            for floor in (False, True):
                heap_key = (scope, fidelity, floor)
                heap = self._heaps.get(heap_key)
                if heap is None:
                    continue
                if not members:
                    del self._heaps[heap_key]
                elif len(heap) > 2 * len(members) + 64:
                    # Bound stale versions. Rebuilds are occasional linear work,
                    # not a per-observation full-frontier scan.
                    self._heaps[heap_key] = self._build_heap(scope, fidelity, floor)
                elif cid in members and (
                    not floor or self.meets_baseline_floor(self.measure(fidelity, cid).score)
                ):
                    heapq.heappush(heap, self._heap_entry(fidelity, cid))

    def iter_ranked(
        self, *, family: str | None = None, require_baseline_floor: bool = False
    ) -> Iterator[Ranked]:
        """Yield exact ranked candidates lazily; consume before the next add().

        Initial heap construction is linear in the selected frontier. Updates
        push only changed groups; stale versions are pruned lazily and periodically
        compacted. Requesting the whole frontier still has output-sized cost.
        """
        if not self.incremental_index:
            yield from self.ranked(family=family, require_baseline_floor=require_baseline_floor)
            return
        index = self._membership(family)
        if not index:
            return
        fidelity = max(index)
        key = (family, fidelity, require_baseline_floor)
        if key not in self._heaps:
            self._heaps[key] = self._build_heap(*key)
        heap = self._heaps[key]

        def valid(entry: _HeapEntry) -> bool:
            cid, version = entry[2:]
            return cid in index[fidelity] and version == self._versions[fidelity, cid]

        while heap and not valid(heap[0]):
            heapq.heappop(heap)
        if not heap:
            return
        # Best-first traversal leaves the shared heap intact, even on early
        # iterator close. No full heap copy or pop-and-restore transaction.
        pending = [(heap[0], 0)]
        while pending:
            entry, position = heapq.heappop(pending)
            if valid(entry):
                yield self.measure(fidelity, entry[2])
            for child in (2 * position + 1, 2 * position + 2):
                if child < len(heap):
                    heapq.heappush(pending, (heap[child], child))

    def ranked(
        self,
        *,
        family: str | None = None,
        require_baseline_floor: bool = False,
    ) -> list[Ranked]:
        cache_key = (family, require_baseline_floor)
        if self.incremental_index:
            cached = self._ranked_cache.get(cache_key)
            if cached is not None:
                return list(cached)
            index = (
                self._eligible_by_fidelity
                if family is None
                else self._eligible_by_family.get(family, {})
            )
            if not index:
                self._ranked_cache[cache_key] = []
                return []
            fidelity = max(index)
            cids = sorted(index[fidelity], key=lambda cid: self._group_order[fidelity, cid])
            ranked = [self.measure(fidelity, cid) for cid in cids]
        else:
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
        if self.incremental_index:
            self._ranked_cache[cache_key] = ranked
            return list(ranked)
        return ranked

    def top(
        self,
        *,
        family: str | None = None,
        require_baseline_floor: bool = False,
    ) -> list[Ranked]:
        return list(
            islice(
                self.iter_ranked(family=family, require_baseline_floor=require_baseline_floor),
                self.spec.top_k,
            )
        )
