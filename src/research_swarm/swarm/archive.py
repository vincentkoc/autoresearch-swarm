"""Frontier evolutionary selection archives: CMP, Pareto dominance, and MAP-Elites."""

from __future__ import annotations

import math
import random
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import fmean
from typing import Any, Protocol

from research_swarm.swarm.interfaces import Result


class CandidateRecord(Protocol):
    @property
    def candidate_id(self) -> str: ...

    @property
    def score(self) -> float: ...


@dataclass(frozen=True)
class ArchiveRecord:
    """Normalized candidate observation for evolutionary archive algorithms."""

    candidate_id: str
    score: float
    parents: tuple[str, ...] = ()
    metrics: Mapping[str, float] = field(default_factory=dict)
    feedback: Mapping[str, Any] = field(default_factory=dict)


RecordLike = CandidateRecord | Mapping[str, Any]


@dataclass(frozen=True)
class CladeStats:
    """Clade-Metaproductivity summary for one candidate in the lineage DAG."""

    candidate_id: str
    own_score: float
    best_descendant_score: float | None
    descendant_count: int
    improved_count: int
    improvement_rate: float
    cmp_score: float


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _extract_case_scores(feedback: Mapping[str, Any]) -> dict[str, float]:
    raw = feedback.get("case_scores")
    if not isinstance(raw, Mapping):
        return {}
    return {
        key: float(val)
        for key, val in raw.items()
        if isinstance(key, str) and _is_finite_number(val)
    }


def _normalize_records(records: Sequence[RecordLike]) -> list[ArchiveRecord]:
    grouped_scores: dict[str, list[float]] = defaultdict(list)
    grouped_parents: dict[str, list[str]] = defaultdict(list)
    grouped_metrics: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    grouped_feedback: dict[str, dict[str, Any]] = {}
    grouped_cases: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    order: list[str] = []

    for item in records:
        if isinstance(item, Mapping):
            cid = item["candidate_id"]
            raw_score = item["score"]
            raw_parents = item.get("parents", ())
            raw_metrics = item.get("metrics", {})
            raw_feedback = item.get("feedback", {})
        else:
            cid = item.candidate_id
            raw_score = item.score
            raw_parents = getattr(item, "parents", ())
            raw_metrics = getattr(item, "metrics", {})
            raw_feedback = getattr(item, "feedback", {})

        if not isinstance(cid, str) or not cid:
            raise ValueError("candidate_id must be a non-empty string")
        if not _is_finite_number(raw_score):
            raise ValueError(f"score for {cid!r} must be finite")

        if cid not in grouped_scores:
            order.append(cid)
        grouped_scores[cid].append(float(raw_score))

        if isinstance(raw_parents, Sequence) and not isinstance(raw_parents, (str, bytes)):
            existing_parents = grouped_parents[cid]
            for parent_id in raw_parents:
                if isinstance(parent_id, str) and parent_id and parent_id not in existing_parents:
                    existing_parents.append(parent_id)

        if isinstance(raw_metrics, Mapping):
            for key, val in raw_metrics.items():
                if isinstance(key, str) and _is_finite_number(val):
                    grouped_metrics[cid][key].append(float(val))

        if isinstance(raw_feedback, Mapping):
            merged_fb = grouped_feedback.setdefault(cid, {})
            for key, val in raw_feedback.items():
                if isinstance(key, str) and key != "case_scores":
                    merged_fb[key] = val
            for case_name, case_val in _extract_case_scores(raw_feedback).items():
                grouped_cases[cid][case_name].append(case_val)

    normalized: list[ArchiveRecord] = []
    for cid in order:
        metrics = {k: fmean(vals) for k, vals in grouped_metrics[cid].items()}
        feedback = dict(grouped_feedback.get(cid, {}))
        if grouped_cases[cid]:
            feedback["case_scores"] = {k: fmean(vals) for k, vals in grouped_cases[cid].items()}
        normalized.append(
            ArchiveRecord(
                candidate_id=cid,
                score=fmean(grouped_scores[cid]),
                parents=tuple(grouped_parents[cid]),
                metrics=metrics,
                feedback=feedback,
            )
        )
    return normalized


def records_from_results(
    results: Sequence[Result], metric: str, *, minimize: bool = True
) -> list[ArchiveRecord]:
    """Convert successful swarm Result observations into normalized ArchiveRecords."""
    del minimize  # Direction is applied by consumers; records preserve raw metric values.
    raw: list[ArchiveRecord] = []
    for res in results:
        if res.status != "ok":
            continue
        value = res.metrics.get(metric)
        if value is None or not math.isfinite(value):
            continue
        candidate = res.attempt.trial.candidate
        raw.append(
            ArchiveRecord(
                candidate_id=candidate.candidate_id,
                score=float(value),
                parents=candidate.parents,
                metrics=res.metrics,
                feedback=res.feedback,
            )
        )
    return _normalize_records(raw)


def clade_statistics(
    records: Sequence[RecordLike],
    *,
    minimize: bool = True,
    decay: float = 0.7,
) -> dict[str, CladeStats]:
    """Compute per-candidate Clade-Metaproductivity (CMP) statistics over a lineage DAG.

    Returned cmp_score values lie in [0.0, 1.0] where higher always means stronger
    combined quality and lineage evolvability.
    """
    if not _is_finite_number(decay) or not 0.0 <= float(decay) <= 1.0:
        raise ValueError("decay must be finite and between 0 and 1")
    decay_f = float(decay)
    normalized = _normalize_records(records)
    if not normalized:
        return {}

    by_id = {rec.candidate_id: rec for rec in normalized}
    utilities = {rec.candidate_id: (-rec.score if minimize else rec.score) for rec in normalized}
    lo = min(utilities.values())
    hi = max(utilities.values())
    span = hi - lo
    norm_u = {cid: ((val - lo) / span if span > 0.0 else 1.0) for cid, val in utilities.items()}

    children: dict[str, list[str]] = defaultdict(list)
    for rec in normalized:
        for parent_id in rec.parents:
            if parent_id in by_id and parent_id != rec.candidate_id:
                children[parent_id].append(rec.candidate_id)

    stats: dict[str, CladeStats] = {}
    for rec in normalized:
        cid = rec.candidate_id
        # BFS discovers all strict descendants and their shortest directed depth.
        descendants: dict[str, int] = {}
        queue: deque[tuple[str, int]] = deque()
        for child_id in children.get(cid, ()):
            if child_id not in descendants:
                descendants[child_id] = 1
                queue.append((child_id, 1))
        while queue:
            node, depth = queue.popleft()
            for nxt in children.get(node, ()):
                if nxt != cid and nxt not in descendants:
                    descendants[nxt] = depth + 1
                    queue.append((nxt, depth + 1))

        desc_count = len(descendants)
        own_u = utilities[cid]
        own_norm = norm_u[cid]

        if desc_count == 0:
            stats[cid] = CladeStats(
                candidate_id=cid,
                own_score=rec.score,
                best_descendant_score=None,
                descendant_count=0,
                improved_count=0,
                improvement_rate=0.0,
                cmp_score=own_norm,
            )
            continue

        best_desc_id = max(descendants, key=lambda d_id: (utilities[d_id], d_id))
        improved_count = sum(1 for d_id in descendants if utilities[d_id] > own_u)
        improvement_rate = improved_count / desc_count

        best_discounted_gain = 0.0
        for d_id, dist in descendants.items():
            gain = norm_u[d_id] - own_norm
            if gain > 0.0:
                discounted = (decay_f ** (dist - 1)) * gain
                if discounted > best_discounted_gain:
                    best_discounted_gain = discounted

        # Smooth improvement-rate evidence so consistent improving lineages outrank
        # high-variance parents that got lucky once among many regressions.
        smoothed_rate = (improved_count + 0.5) / (desc_count + 0.6)
        rate_factor = 0.5 + 0.5 * smoothed_rate
        cmp_score = min(1.0, own_norm + decay_f * rate_factor * best_discounted_gain)

        stats[cid] = CladeStats(
            candidate_id=cid,
            own_score=rec.score,
            best_descendant_score=by_id[best_desc_id].score,
            descendant_count=desc_count,
            improved_count=improved_count,
            improvement_rate=improvement_rate,
            cmp_score=cmp_score,
        )

    return stats


def clade_metaproductivity(
    records: Sequence[RecordLike],
    *,
    minimize: bool = True,
    decay: float = 0.7,
) -> dict[str, float]:
    """Return mapping of candidate_id to CMP score (higher is more productive)."""
    return {
        cid: item.cmp_score
        for cid, item in clade_statistics(records, minimize=minimize, decay=decay).items()
    }


def _dominates(vec_a: tuple[float, ...], vec_b: tuple[float, ...]) -> bool:
    strictly_better = False
    for a_val, b_val in zip(vec_a, vec_b, strict=True):
        if a_val < b_val:
            return False
        if a_val > b_val:
            strictly_better = True
    return strictly_better


def _non_dominated_fronts(vectors: Mapping[str, tuple[float, ...]]) -> list[list[str]]:
    ids = list(vectors)
    dominates_map: dict[str, list[str]] = {cid: [] for cid in ids}
    dominated_count: dict[str, int] = {cid: 0 for cid in ids}

    for i, cid_a in enumerate(ids):
        vec_a = vectors[cid_a]
        for cid_b in ids[i + 1 :]:
            vec_b = vectors[cid_b]
            if _dominates(vec_a, vec_b):
                dominates_map[cid_a].append(cid_b)
                dominated_count[cid_b] += 1
            elif _dominates(vec_b, vec_a):
                dominates_map[cid_b].append(cid_a)
                dominated_count[cid_a] += 1

    fronts: list[list[str]] = []
    current = [cid for cid in ids if dominated_count[cid] == 0]
    while current:
        fronts.append(current)
        next_front: list[str] = []
        for cid in current:
            for other in dominates_map[cid]:
                dominated_count[other] -= 1
                if dominated_count[other] == 0:
                    next_front.append(other)
        current = next_front
    return fronts


def _crowding_distances(
    front: Sequence[str], vectors: Mapping[str, tuple[float, ...]]
) -> tuple[dict[str, float], dict[str, tuple[float, ...]], dict[str, int]]:
    if not front:
        return {}, {}, {}
    dims = len(vectors[front[0]])
    distances: dict[str, float] = {cid: 0.0 for cid in front}
    max_wins: dict[str, int] = {cid: 0 for cid in front}
    norm_cols: dict[str, list[float]] = {cid: [] for cid in front}

    for dim in range(dims):
        ordered = sorted(front, key=lambda cid: (vectors[cid][dim], cid))
        finite_vals = [vectors[cid][dim] for cid in ordered if math.isfinite(vectors[cid][dim])]
        if not finite_vals:
            for cid in front:
                norm_cols[cid].append(0.0)
            continue
        lo = min(finite_vals)
        hi = max(finite_vals)
        span = hi - lo
        if span <= 0.0:
            for cid in front:
                norm_cols[cid].append(1.0 if math.isfinite(vectors[cid][dim]) else 0.0)
            continue

        for cid in front:
            val = vectors[cid][dim]
            if math.isfinite(val):
                norm_cols[cid].append((val - lo) / span)
                if val == hi:
                    max_wins[cid] += 1
            else:
                norm_cols[cid].append(0.0)

        distances[ordered[0]] = math.inf
        distances[ordered[-1]] = math.inf
        for idx in range(1, len(ordered) - 1):
            prev_val = vectors[ordered[idx - 1]][dim]
            next_val = vectors[ordered[idx + 1]][dim]
            if math.isfinite(prev_val) and math.isfinite(next_val):
                distances[ordered[idx]] += (next_val - prev_val) / span
            else:
                distances[ordered[idx]] = math.inf

    norm_vectors = {cid: tuple(cols) for cid, cols in norm_cols.items()}
    return distances, norm_vectors, max_wins


def _select_from_front(
    front: Sequence[str],
    needed: int,
    vectors: Mapping[str, tuple[float, ...]],
    utilities: Mapping[str, float],
) -> list[str]:
    if needed <= 0 or not front:
        return []
    distances, norm_vectors, max_wins = _crowding_distances(front, vectors)
    remaining = list(front)
    selected: list[str] = []

    def l1_dist(cid_a: str, cid_b: str) -> float:
        return sum(
            abs(x - y) for x, y in zip(norm_vectors[cid_a], norm_vectors[cid_b], strict=True)
        )

    while remaining and len(selected) < needed:
        if not selected:
            chosen = max(
                remaining,
                key=lambda cid: (
                    1 if math.isinf(distances[cid]) else 0,
                    0.0 if math.isinf(distances[cid]) else distances[cid],
                    max_wins[cid],
                    utilities[cid],
                    cid,
                ),
            )
        else:
            chosen = max(
                remaining,
                key=lambda cid: (
                    1 if math.isinf(distances[cid]) else 0,
                    min(l1_dist(cid, prev) for prev in selected),
                    0.0 if math.isinf(distances[cid]) else distances[cid],
                    max_wins[cid],
                    utilities[cid],
                    cid,
                ),
            )
        remaining.remove(chosen)
        selected.append(chosen)
    return selected


def pareto_parents(
    records: Sequence[RecordLike],
    count: int,
    *,
    minimize: bool = True,
    metrics: Sequence[str] = (),
) -> list[str]:
    """Select parent candidate IDs from non-dominated Pareto fronts with diversity tie-breaking.

    Builds objective vectors (oriented higher-is-better) from feedback["case_scores"]
    when present and/or explicit metrics (honoring minimize). Falls back to scalar
    score if neither is available.
    """
    if count < 0:
        raise ValueError("count must be nonnegative")
    if count == 0 or not records:
        return []

    normalized = _normalize_records(records)
    case_maps = {rec.candidate_id: _extract_case_scores(rec.feedback) for rec in normalized}
    all_cases = sorted({case_name for mapping in case_maps.values() for case_name in mapping})

    case_defaults: dict[str, float] = {}
    for case_name in all_cases:
        observed = [mapping[case_name] for mapping in case_maps.values() if case_name in mapping]
        case_defaults[case_name] = min(0.0, min(observed)) if observed else 0.0

    vectors: dict[str, tuple[float, ...]] = {}
    utilities: dict[str, float] = {}
    for rec in normalized:
        cid = rec.candidate_id
        utilities[cid] = -rec.score if minimize else rec.score
        dims: list[float] = []
        if all_cases:
            c_map = case_maps[cid]
            for case_name in all_cases:
                dims.append(c_map.get(case_name, case_defaults[case_name]))
        for metric_name in metrics:
            raw_val = rec.metrics.get(metric_name)
            if raw_val is None and metric_name == "score":
                raw_val = rec.score
            if raw_val is None or not _is_finite_number(raw_val):
                dims.append(-math.inf)
            else:
                dims.append(-float(raw_val) if minimize else float(raw_val))
        if not dims:
            dims.append(utilities[cid])
        vectors[cid] = tuple(dims)

    selected: list[str] = []
    for front in _non_dominated_fronts(vectors):
        if len(selected) >= count:
            break
        remaining_slots = count - len(selected)
        selected.extend(
            _select_from_front(front, min(len(front), remaining_slots), vectors, utilities)
        )
    return selected


def complementary_pair(records: Sequence[RecordLike]) -> tuple[str, str] | None:
    """Pick two Pareto/high-scoring parents maximizing complementary case-score gain.

    Complementary gain for pair (a, b) is defined over shared case keys as:
    mean_k(max(a[k], b[k])) - max(mean(a), mean(b)).
    Returns None if fewer than two candidates carry case_scores or if no pair yields
    strictly positive complementary gain.
    """
    normalized = _normalize_records(records)
    eligible: list[ArchiveRecord] = []
    case_maps: dict[str, dict[str, float]] = {}
    for rec in normalized:
        c_map = _extract_case_scores(rec.feedback)
        if c_map:
            eligible.append(rec)
            case_maps[rec.candidate_id] = c_map

    if len(eligible) < 2:
        return None

    all_cases = sorted({case_name for mapping in case_maps.values() for case_name in mapping})
    if not all_cases:
        return None

    # Bound pair search on large archives to the Pareto frontier plus top mean scorers.
    pool = eligible
    if len(eligible) > 64:
        pareto_ids = set(pareto_parents(eligible, min(len(eligible), 64), minimize=False))
        ranked_by_mean = sorted(
            eligible,
            key=lambda r: (
                fmean(case_maps[r.candidate_id].get(k, 0.0) for k in all_cases),
                r.candidate_id,
            ),
            reverse=True,
        )
        top_ids = {r.candidate_id for r in ranked_by_mean[:16]}
        keep = pareto_ids | top_ids
        pool = [r for r in eligible if r.candidate_id in keep]

    vecs = {
        rec.candidate_id: tuple(case_maps[rec.candidate_id].get(k, 0.0) for k in all_cases)
        for rec in pool
    }
    means = {cid: fmean(vec) for cid, vec in vecs.items()}
    scores = {rec.candidate_id: rec.score for rec in pool}
    pool_ids = [rec.candidate_id for rec in pool]

    best_key: tuple[float, float, float, str, str] | None = None
    best_pair: tuple[str, str] | None = None

    for i, cid_a in enumerate(pool_ids):
        vec_a = vecs[cid_a]
        mean_a = means[cid_a]
        for cid_b in pool_ids[i + 1 :]:
            vec_b = vecs[cid_b]
            mean_b = means[cid_b]
            combined_mean = fmean(max(x, y) for x, y in zip(vec_a, vec_b, strict=True))
            gain = combined_mean - max(mean_a, mean_b)
            if gain <= 0.0:
                continue
            first, second = (
                (cid_a, cid_b)
                if (mean_a, scores[cid_a], cid_a) >= (mean_b, scores[cid_b], cid_b)
                else (cid_b, cid_a)
            )
            key = (gain, combined_mean, mean_a + mean_b, first, second)
            if best_key is None or key > best_key:
                best_key = key
                best_pair = (first, second)

    return best_pair


@dataclass(frozen=True)
class EliteEntry:
    """One occupied cell entry in a MAP-Elites behavioral grid."""

    candidate_id: str
    score: float
    descriptors: tuple[float, ...]
    island: int = 0


def _bin_index(value: float, lo: float, hi: float, bins: int) -> int:
    if bins <= 1 or hi <= lo:
        return 0
    ratio = (value - lo) / (hi - lo)
    idx = int(ratio * bins)
    return max(0, min(bins - 1, idx))


class MapElitesGrid:
    """Adaptive 1D/2D MAP-Elites behavioral archive with optional island ring migration."""

    def __init__(
        self,
        axes: Sequence[str] = (),
        *,
        bins_per_axis: int = 5,
        minimize: bool = True,
        num_islands: int = 1,
    ) -> None:
        if bins_per_axis < 1:
            raise ValueError("bins_per_axis must be at least 1")
        if num_islands < 1:
            raise ValueError("num_islands must be at least 1")
        axes_tuple = tuple(axes)
        if axes_tuple and not 1 <= len(axes_tuple) <= 2:
            raise ValueError("MapElitesGrid supports 1 or 2 behavioral axes")
        if len(set(axes_tuple)) != len(axes_tuple):
            raise ValueError("behavioral axis names must be unique")

        self._axes: tuple[str, ...] = axes_tuple
        self._ndim: int | None = len(axes_tuple) if axes_tuple else None
        self._bins_per_axis = bins_per_axis
        self._minimize = minimize
        self._num_islands = num_islands
        self._bounds: list[tuple[float, float]] | None = None
        self._cells: list[dict[tuple[int, ...], EliteEntry]] = [{} for _ in range(num_islands)]

    @property
    def axes(self) -> tuple[str, ...]:
        return self._axes

    @property
    def bins_per_axis(self) -> int:
        return self._bins_per_axis

    @property
    def num_islands(self) -> int:
        return self._num_islands

    def _is_better(self, score: float, other: float) -> bool:
        return score < other if self._minimize else score > other

    def _validate_island(self, island: int) -> None:
        if island < 0 or island >= self._num_islands:
            raise ValueError(f"island must be in [0, {self._num_islands - 1}]")

    def _extract_descriptors(
        self, descriptors: Sequence[float] | Mapping[str, float]
    ) -> tuple[float, ...]:
        if isinstance(descriptors, Mapping):
            if not self._axes:
                keys = tuple(sorted(descriptors))
                if not 1 <= len(keys) <= 2:
                    raise ValueError("descriptors must provide 1 or 2 behavioral axes")
                self._axes = keys
                self._ndim = len(keys)
            raw_vals = []
            for axis in self._axes:
                if axis not in descriptors:
                    raise ValueError(f"missing descriptor axis {axis!r}")
                raw_vals.append(descriptors[axis])
        else:
            raw_vals = list(descriptors)
            if self._ndim is None:
                if not 1 <= len(raw_vals) <= 2:
                    raise ValueError("descriptors must have length 1 or 2")
                self._ndim = len(raw_vals)
            elif len(raw_vals) != self._ndim:
                raise ValueError(f"expected {self._ndim} descriptors, got {len(raw_vals)}")

        values: list[float] = []
        for val in raw_vals:
            if not _is_finite_number(val):
                raise ValueError("descriptor values must be finite")
            values.append(float(val))
        return tuple(values)

    def _cell_for(self, coords: tuple[float, ...]) -> tuple[int, ...]:
        assert self._bounds is not None
        return tuple(
            _bin_index(val, lo, hi, self._bins_per_axis)
            for val, (lo, hi) in zip(coords, self._bounds, strict=True)
        )

    def _rebin_all(self) -> None:
        for island_idx in range(self._num_islands):
            old_entries = list(self._cells[island_idx].values())
            rebinned: dict[tuple[int, ...], EliteEntry] = {}
            for entry in old_entries:
                cell = self._cell_for(entry.descriptors)
                existing = rebinned.get(cell)
                if existing is None or self._is_better(entry.score, existing.score):
                    rebinned[cell] = entry
            self._cells[island_idx] = rebinned

    def _insert_entry(self, entry: EliteEntry, island: int) -> bool:
        cell = self._cell_for(entry.descriptors)
        cells = self._cells[island]
        existing = cells.get(cell)
        if existing is not None:
            if existing.candidate_id == entry.candidate_id and existing.score == entry.score:
                return False
            if not self._is_better(entry.score, existing.score):
                return False
        cells[cell] = EliteEntry(
            candidate_id=entry.candidate_id,
            score=entry.score,
            descriptors=entry.descriptors,
            island=island,
        )
        return True

    def add(
        self,
        candidate_id: str,
        score: float,
        descriptors: Sequence[float] | Mapping[str, float],
        *,
        island: int = 0,
    ) -> bool:
        """Insert a candidate into the island behavioral grid, replacing weaker elites."""
        if not candidate_id:
            raise ValueError("candidate_id must be non-empty")
        if not _is_finite_number(score):
            raise ValueError("score must be finite")
        self._validate_island(island)
        coords = self._extract_descriptors(descriptors)

        bounds_changed = False
        if self._bounds is None:
            self._bounds = [(val, val) for val in coords]
        else:
            new_bounds: list[tuple[float, float]] = []
            for val, (lo, hi) in zip(coords, self._bounds, strict=True):
                new_lo = min(lo, val)
                new_hi = max(hi, val)
                if new_lo != lo or new_hi != hi:
                    bounds_changed = True
                new_bounds.append((new_lo, new_hi))
            if bounds_changed:
                self._bounds = new_bounds
                self._rebin_all()

        entry = EliteEntry(
            candidate_id=candidate_id,
            score=float(score),
            descriptors=coords,
            island=island,
        )
        return self._insert_entry(entry, island)

    def elites(self, *, island: int | None = None) -> list[EliteEntry]:
        """Return current elites sorted best-first, optionally scoped to one island."""
        if island is not None:
            self._validate_island(island)
            entries = list(self._cells[island].values())
        else:
            best_by_id: dict[str, EliteEntry] = {}
            for cells in self._cells:
                for entry in cells.values():
                    existing = best_by_id.get(entry.candidate_id)
                    if existing is None or self._is_better(entry.score, existing.score):
                        best_by_id[entry.candidate_id] = entry
            entries = list(best_by_id.values())
        return sorted(
            entries,
            key=lambda e: (e.score if self._minimize else -e.score, e.candidate_id),
        )

    def sample_parents(
        self,
        count: int,
        rng: random.Random | None = None,
        *,
        island: int | None = None,
    ) -> list[str]:
        """Sample up to count distinct elite candidate IDs uniformly across cells."""
        if count < 0:
            raise ValueError("count must be nonnegative")
        if count == 0:
            return []
        entries = self.elites(island=island)
        if not entries:
            return []
        generator = rng if rng is not None else random.Random()
        pool = [entry.candidate_id for entry in entries]
        return generator.sample(pool, k=min(count, len(pool)))

    def coverage(self, *, island: int | None = None) -> float:
        """Return fraction of behavioral grid cells currently occupied in [0.0, 1.0]."""
        if self._ndim is None:
            return 0.0
        total_cells = self._bins_per_axis**self._ndim
        if island is not None:
            self._validate_island(island)
            occupied = len(self._cells[island])
        else:
            occupied_keys: set[tuple[int, ...]] = set()
            for cells in self._cells:
                occupied_keys.update(cells.keys())
            occupied = len(occupied_keys)
        return float(occupied) / float(total_cells)

    def migrate(self, *, count: int = 1) -> int:
        """Perform synchronous ring migration of top elites from island i to (i + 1) % N."""
        if count < 0:
            raise ValueError("count must be nonnegative")
        if self._num_islands < 2 or count == 0:
            return 0
        migrants_by_island = [self.elites(island=i)[:count] for i in range(self._num_islands)]
        migrated = 0
        for src_island, migrants in enumerate(migrants_by_island):
            dst_island = (src_island + 1) % self._num_islands
            for entry in migrants:
                if self._insert_entry(entry, dst_island):
                    migrated += 1
        return migrated
