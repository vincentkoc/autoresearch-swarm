"""Proxy yardstick and fidelity correlation gate for two-tier evaluation.

Inspired by SkyOpt/DuoDiscover and AlphaEvolve two-tier evaluation, this module
tracks fast proxy evaluations alongside periodic and new-best ground-truth
audits, computes pure-Python rank-correlation diagnostics (Spearman rho,
Kendall tau-b, top-k agreement, rank inversions), and flags proxy drift or
suspected proxy gaming without requiring external scientific dependencies.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_swarm.swarm.interfaces import Direction

FidelityStatus = Literal[
    "insufficient_samples",
    "healthy",
    "drifted",
    "gaming_suspected",
]

_EPS = 1e-12


def _require_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite real number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


def _clamp(value: float, lower: float = -1.0, upper: float = 1.0) -> float:
    if value < lower:
        return lower
    if value > upper:
        return upper
    return value


def _direction_sign(direction: Direction) -> float:
    return 1.0 if direction == "maximize" else -1.0


def _is_better(candidate: float, incumbent: float, direction: Direction) -> bool:
    if direction == "maximize":
        return candidate > incumbent
    return candidate < incumbent


def _signed_delta(value: float, reference: float, direction: Direction) -> float:
    """Positive delta means improvement over reference in the configured direction."""
    return (value - reference) * _direction_sign(direction)


def _relative_gain(value: float, baseline: float, direction: Direction) -> float:
    """Relative improvement over baseline, scaled by max(|baseline|, 1.0)."""
    scale = max(abs(baseline), 1.0)
    return _signed_delta(value, baseline, direction) / scale


class PairedObservation(BaseModel):
    """One paired (proxy, ground-truth) observation for a candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    candidate_id: str = Field(min_length=1)
    proxy_score: float
    truth_score: float
    metadata: dict[str, Any] = Field(default_factory=dict)


class YardstickConfig(BaseModel):
    """Configuration for proxy-to-truth fidelity monitoring and audit cadence."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    direction: Direction = "maximize"
    min_samples: int = Field(default=5, ge=2)
    min_spearman: float = Field(default=0.7, ge=-1.0, le=1.0)
    audit_every_n: int = Field(default=5, ge=1)
    audit_on_new_best: bool = True
    max_rank_inversion_rate: float = Field(default=0.25, ge=0.0, le=1.0)
    top_k: int = Field(default=3, ge=1)
    gaming_proxy_gain_threshold: float = Field(default=0.10, ge=0.0)
    gaming_truth_tolerance: float = Field(default=1e-9, ge=0.0)

    @model_validator(mode="after")
    def _validate_config(self) -> YardstickConfig:
        if isinstance(self.min_samples, bool) or isinstance(self.audit_every_n, bool):
            raise ValueError("min_samples and audit_every_n must be integers")
        return self


class FidelityReport(BaseModel):
    """Structured fidelity assessment comparing proxy scores to ground truth."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    status: FidelityStatus
    direction: Direction
    sample_count: int = Field(ge=0)
    proxy_eval_count: int = Field(ge=0)
    spearman: float | None = None
    kendall: float | None = None
    top_k_agreement: float | None = None
    inversions: int = Field(default=0, ge=0)
    total_pairs: int = Field(default=0, ge=0)
    inversion_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    baseline_candidate_id: str | None = None
    best_proxy_candidate_id: str | None = None
    best_truth_candidate_id: str | None = None
    gaming_candidates: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), indent=indent, allow_nan=False)


def average_ranks(values: Sequence[float]) -> list[float]:
    """Compute 1-based midranks (average rank for tied values)."""
    n = len(values)
    if n == 0:
        return []
    validated = [_require_finite("value", v) for v in values]
    indexed = sorted(enumerate(validated), key=lambda item: item[1])
    ranks = [0.0] * n
    idx = 0
    while idx < n:
        end = idx + 1
        while end < n and indexed[end][1] == indexed[idx][1]:
            end += 1
        # 1-based positions idx+1 .. end have average (idx + 1 + end) / 2
        avg_rank = 0.5 * (idx + 1 + end)
        for pos in range(idx, end):
            ranks[indexed[pos][0]] = avg_rank
        idx = end
    return ranks


def spearman_correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Pure-Python Spearman rank correlation (with midranks for ties).

    Returns None when fewer than 2 samples are provided or either series is
    constant (zero rank variance).
    """
    if len(xs) != len(ys):
        raise ValueError(f"Input sequences must have equal length ({len(xs)} != {len(ys)})")
    n = len(xs)
    if n < 2:
        return None
    rx = average_ranks(xs)
    ry = average_ranks(ys)
    mean_x = sum(rx) / n
    mean_y = sum(ry) / n
    cov = 0.0
    var_x = 0.0
    var_y = 0.0
    for a, b in zip(rx, ry, strict=True):
        dx = a - mean_x
        dy = b - mean_y
        cov += dx * dy
        var_x += dx * dx
        var_y += dy * dy
    denom = math.sqrt(var_x * var_y)
    if denom <= _EPS:
        return None
    return _clamp(cov / denom)


def kendall_tau(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Pure-Python Kendall tau-b rank correlation (adjusted for ties).

    Returns None when fewer than 2 samples are provided or either series is
    constant.
    """
    if len(xs) != len(ys):
        raise ValueError(f"Input sequences must have equal length ({len(xs)} != {len(ys)})")
    n = len(xs)
    if n < 2:
        return None
    vx = [_require_finite("x", v) for v in xs]
    vy = [_require_finite("y", v) for v in ys]

    concordant = 0
    discordant = 0
    ties_x = 0
    ties_y = 0
    for i in range(n - 1):
        xi = vx[i]
        yi = vy[i]
        for j in range(i + 1, n):
            dx = xi - vx[j]
            dy = yi - vy[j]
            if dx == 0.0 and dy == 0.0:
                continue
            if dx == 0.0:
                ties_x += 1
            elif dy == 0.0:
                ties_y += 1
            elif dx * dy > 0.0:
                concordant += 1
            else:
                discordant += 1
    denom = math.sqrt((concordant + discordant + ties_x) * (concordant + discordant + ties_y))
    if denom <= _EPS:
        return None
    return _clamp((concordant - discordant) / denom)


def rank_inversion_stats(xs: Sequence[float], ys: Sequence[float]) -> tuple[int, int, float]:
    """Count strict rank inversions between two score sequences.

    Returns (inversions, total_pairs, inversion_rate) where an inversion is
    any pair (i, j) with (xs[i] - xs[j]) * (ys[i] - ys[j]) < 0.
    """
    if len(xs) != len(ys):
        raise ValueError(f"Input sequences must have equal length ({len(xs)} != {len(ys)})")
    n = len(xs)
    if n < 2:
        return 0, 0, 0.0
    vx = [_require_finite("x", v) for v in xs]
    vy = [_require_finite("y", v) for v in ys]
    inversions = 0
    total_pairs = n * (n - 1) // 2
    for i in range(n - 1):
        xi = vx[i]
        yi = vy[i]
        for j in range(i + 1, n):
            if (xi - vx[j]) * (yi - vy[j]) < 0.0:
                inversions += 1
    return inversions, total_pairs, inversions / total_pairs


def top_k_agreement(
    observations: Sequence[PairedObservation],
    *,
    k: int = 3,
    direction: Direction = "maximize",
) -> float | None:
    """Fraction of top-k candidates by proxy score that are also top-k by truth score."""
    if not observations or k <= 0:
        return None
    eff_k = min(k, len(observations))
    sign = -1.0 if direction == "maximize" else 1.0
    proxy_sorted = sorted(
        observations,
        key=lambda obs: (sign * obs.proxy_score, obs.candidate_id),
    )
    truth_sorted = sorted(
        observations,
        key=lambda obs: (sign * obs.truth_score, obs.candidate_id),
    )
    proxy_top = {obs.candidate_id for obs in proxy_sorted[:eff_k]}
    truth_top = {obs.candidate_id for obs in truth_sorted[:eff_k]}
    return len(proxy_top & truth_top) / eff_k


def detect_proxy_gaming(
    observations: Sequence[PairedObservation],
    *,
    direction: Direction = "maximize",
    proxy_gain_threshold: float = 0.10,
    truth_tolerance: float = 1e-9,
    baseline_candidate_id: str | None = None,
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Detect candidates where proxy improves materially while ground truth stalls or regresses.

    Returns (gaming_suspected, gaming_candidate_ids, warnings).
    """
    if len(observations) < 2:
        return False, (), ()

    baseline = observations[0]
    if baseline_candidate_id is not None:
        for obs in observations:
            if obs.candidate_id == baseline_candidate_id:
                baseline = obs
                break

    flagged: list[str] = []
    warnings: list[str] = []

    for obs in observations:
        if obs.candidate_id == baseline.candidate_id:
            continue
        proxy_gain = _relative_gain(obs.proxy_score, baseline.proxy_score, direction)
        truth_delta = _signed_delta(obs.truth_score, baseline.truth_score, direction)
        if proxy_gain >= proxy_gain_threshold and truth_delta <= truth_tolerance:
            flagged.append(obs.candidate_id)

    best_proxy = max(
        observations,
        key=lambda obs: (_direction_sign(direction) * obs.proxy_score, obs.candidate_id),
    )
    best_proxy_gain = _relative_gain(best_proxy.proxy_score, baseline.proxy_score, direction)
    best_proxy_truth_delta = _signed_delta(best_proxy.truth_score, baseline.truth_score, direction)

    proxy_scores = [obs.proxy_score for obs in observations]
    truth_scores = [obs.truth_score for obs in observations]
    rho = spearman_correlation(proxy_scores, truth_scores)

    best_proxy_gamed = (
        best_proxy.candidate_id != baseline.candidate_id
        and best_proxy_gain >= proxy_gain_threshold
        and best_proxy_truth_delta <= truth_tolerance
    )
    inverted_under_gain = rho is not None and rho < 0.0 and best_proxy_gain >= proxy_gain_threshold
    flat_truth_under_gain = (
        len({obs.truth_score for obs in observations}) == 1
        and best_proxy_gain >= proxy_gain_threshold
    )

    if best_proxy_gamed:
        warnings.append(
            f"Proxy best candidate {best_proxy.candidate_id!r} gained "
            f"{best_proxy_gain * 100.0:.1f}% on proxy over baseline "
            f"{baseline.candidate_id!r} while ground truth changed by "
            f"{best_proxy_truth_delta:+.4g}"
        )
    if inverted_under_gain and rho is not None:
        warnings.append(
            f"Negative Spearman correlation ({rho:.3f}) while proxy improved "
            f"{best_proxy_gain * 100.0:.1f}% over baseline"
        )
    if flat_truth_under_gain:
        warnings.append(
            f"Ground truth remained flat at {baseline.truth_score:.4g} while proxy "
            f"improved {best_proxy_gain * 100.0:.1f}% over baseline"
        )
    if flagged and not (best_proxy_gamed or inverted_under_gain or flat_truth_under_gain):
        warnings.append(
            f"{len(flagged)} candidate(s) improved proxy by >={proxy_gain_threshold * 100.0:.1f}% "
            f"without ground-truth gain: {', '.join(flagged[:5])}"
        )

    suspected = best_proxy_gamed or inverted_under_gain or flat_truth_under_gain
    return suspected, tuple(flagged), tuple(warnings)


class YardstickGate:
    """Two-tier proxy yardstick tracker, audit scheduler, and fidelity gate."""

    def __init__(self, config: YardstickConfig | None = None) -> None:
        self.config = config or YardstickConfig()
        self._observations: list[PairedObservation] = []
        self._obs_index: dict[str, int] = {}
        self._proxy_scores: dict[str, float] = {}
        self._proxy_metadata: dict[str, dict[str, Any]] = {}
        self._proxy_eval_count: int = 0
        self._best_proxy_score: float | None = None
        self._best_proxy_candidate_id: str | None = None
        self._baseline_candidate_id: str | None = None

    @property
    def observations(self) -> tuple[PairedObservation, ...]:
        return tuple(self._observations)

    @property
    def proxy_eval_count(self) -> int:
        return self._proxy_eval_count

    @property
    def best_proxy_score(self) -> float | None:
        return self._best_proxy_score

    @property
    def best_proxy_candidate_id(self) -> str | None:
        return self._best_proxy_candidate_id

    def should_audit(
        self,
        candidate_id: str,
        proxy_score: float,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Record a proxy evaluation and return whether ground-truth auditing is due.

        Audits trigger on periodic cadence (every audit_every_n proxy
        evaluations) and, when audit_on_new_best is enabled, whenever a
        candidate establishes a new best proxy score.
        """
        if not candidate_id or not candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        score = _require_finite("proxy_score", proxy_score)

        self._proxy_eval_count += 1
        self._proxy_scores[candidate_id] = score
        if metadata is not None:
            self._proxy_metadata[candidate_id] = dict(metadata)

        is_new_best = self._best_proxy_score is None or _is_better(
            score, self._best_proxy_score, self.config.direction
        )
        if is_new_best:
            self._best_proxy_score = score
            self._best_proxy_candidate_id = candidate_id

        periodic_due = self._proxy_eval_count % self.config.audit_every_n == 0
        return periodic_due or (self.config.audit_on_new_best and is_new_best)

    def record_truth(
        self,
        candidate_id: str,
        truth_score: float,
        *,
        proxy_score: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> FidelityReport:
        """Record a ground-truth audit result and return the updated fidelity report."""
        if not candidate_id or not candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        truth = _require_finite("truth_score", truth_score)

        if proxy_score is None:
            if candidate_id not in self._proxy_scores:
                raise ValueError(
                    f"No proxy score recorded for candidate {candidate_id!r}; "
                    "pass proxy_score or call should_audit first"
                )
            proxy = self._proxy_scores[candidate_id]
        else:
            proxy = _require_finite("proxy_score", proxy_score)
            if candidate_id not in self._proxy_scores:
                self._proxy_eval_count += 1
            self._proxy_scores[candidate_id] = proxy
            if self._best_proxy_score is None or _is_better(
                proxy, self._best_proxy_score, self.config.direction
            ):
                self._best_proxy_score = proxy
                self._best_proxy_candidate_id = candidate_id

        merged_metadata: dict[str, Any] = {}
        if candidate_id in self._proxy_metadata:
            merged_metadata.update(self._proxy_metadata[candidate_id])
        if metadata is not None:
            merged_metadata.update(metadata)

        observation = PairedObservation(
            candidate_id=candidate_id,
            proxy_score=proxy,
            truth_score=truth,
            metadata=merged_metadata,
        )
        if candidate_id in self._obs_index:
            self._observations[self._obs_index[candidate_id]] = observation
        else:
            self._obs_index[candidate_id] = len(self._observations)
            self._observations.append(observation)
            if self._baseline_candidate_id is None:
                self._baseline_candidate_id = candidate_id

        return self.report()

    def report(self) -> FidelityReport:
        """Compute a structured FidelityReport over all paired observations."""
        obs = self._observations
        n = len(obs)
        proxy_scores = [item.proxy_score for item in obs]
        truth_scores = [item.truth_score for item in obs]

        spearman = spearman_correlation(proxy_scores, truth_scores) if n >= 2 else None
        kendall = kendall_tau(proxy_scores, truth_scores) if n >= 2 else None
        inversions, total_pairs, inversion_rate = rank_inversion_stats(proxy_scores, truth_scores)
        top_k = top_k_agreement(obs, k=self.config.top_k, direction=self.config.direction)

        sign = _direction_sign(self.config.direction)
        best_proxy_id = (
            max(obs, key=lambda item: (sign * item.proxy_score, item.candidate_id)).candidate_id
            if obs
            else self._best_proxy_candidate_id
        )
        best_truth_id = (
            max(obs, key=lambda item: (sign * item.truth_score, item.candidate_id)).candidate_id
            if obs
            else None
        )

        gaming_suspected, gaming_candidates, gaming_warnings = detect_proxy_gaming(
            obs,
            direction=self.config.direction,
            proxy_gain_threshold=self.config.gaming_proxy_gain_threshold,
            truth_tolerance=self.config.gaming_truth_tolerance,
            baseline_candidate_id=self._baseline_candidate_id,
        )

        warnings: list[str] = list(gaming_warnings)

        if n < self.config.min_samples:
            status: FidelityStatus = "insufficient_samples"
            warnings.append(
                f"Need at least {self.config.min_samples} paired observations "
                f"for fidelity gating (currently {n})"
            )
        elif gaming_suspected:
            status = "gaming_suspected"
            if spearman is not None and spearman < self.config.min_spearman:
                warnings.append(
                    f"Spearman correlation {spearman:.3f} is below "
                    f"min_spearman={self.config.min_spearman:.3f}"
                )
        else:
            drifted = False
            if spearman is None:
                drifted = True
                warnings.append("Spearman correlation is undefined due to constant scores")
            elif spearman < self.config.min_spearman:
                drifted = True
                warnings.append(
                    f"Spearman correlation {spearman:.3f} dropped below "
                    f"min_spearman={self.config.min_spearman:.3f}"
                )
            if inversion_rate > self.config.max_rank_inversion_rate:
                drifted = True
                warnings.append(
                    f"Rank inversion rate {inversion_rate:.3f} ({inversions}/{total_pairs}) "
                    f"exceeded max_rank_inversion_rate={self.config.max_rank_inversion_rate:.3f}"
                )
            status = "drifted" if drifted else "healthy"

        return FidelityReport(
            status=status,
            direction=self.config.direction,
            sample_count=n,
            proxy_eval_count=self._proxy_eval_count,
            spearman=round(spearman, 6) if spearman is not None else None,
            kendall=round(kendall, 6) if kendall is not None else None,
            top_k_agreement=round(top_k, 6) if top_k is not None else None,
            inversions=inversions,
            total_pairs=total_pairs,
            inversion_rate=round(inversion_rate, 6),
            baseline_candidate_id=self._baseline_candidate_id,
            best_proxy_candidate_id=best_proxy_id,
            best_truth_candidate_id=best_truth_id,
            gaming_candidates=gaming_candidates,
            warnings=tuple(warnings),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize full gate state to a JSON-compatible dictionary."""
        return {
            "version": 1,
            "config": self.config.model_dump(mode="json"),
            "proxy_eval_count": self._proxy_eval_count,
            "proxy_scores": dict(self._proxy_scores),
            "proxy_metadata": {k: dict(v) for k, v in self._proxy_metadata.items()},
            "best_proxy_score": self._best_proxy_score,
            "best_proxy_candidate_id": self._best_proxy_candidate_id,
            "baseline_candidate_id": self._baseline_candidate_id,
            "observations": [item.model_dump(mode="json") for item in self._observations],
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize full gate state to strict JSON (no NaN/Inf)."""
        return json.dumps(self.to_dict(), indent=indent, allow_nan=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> YardstickGate:
        """Restore a YardstickGate from a dictionary created by to_dict."""
        version = data.get("version", 1)
        if version != 1:
            raise ValueError(f"Unsupported YardstickGate checkpoint version: {version!r}")
        config = YardstickConfig.model_validate(data.get("config", {}))
        gate = cls(config)

        proxy_eval_count = data.get("proxy_eval_count", 0)
        if (
            isinstance(proxy_eval_count, bool)
            or not isinstance(proxy_eval_count, int)
            or proxy_eval_count < 0
        ):
            raise ValueError("proxy_eval_count must be a non-negative integer")
        gate._proxy_eval_count = proxy_eval_count

        raw_proxy_scores = data.get("proxy_scores", {})
        if not isinstance(raw_proxy_scores, dict):
            raise ValueError("proxy_scores must be a mapping")
        for cid, score in raw_proxy_scores.items():
            if not isinstance(cid, str) or not cid:
                raise ValueError("proxy_scores keys must be non-empty strings")
            gate._proxy_scores[cid] = _require_finite("proxy_score", score)

        raw_proxy_meta = data.get("proxy_metadata", {})
        if not isinstance(raw_proxy_meta, dict):
            raise ValueError("proxy_metadata must be a mapping")
        for cid, meta in raw_proxy_meta.items():
            if not isinstance(cid, str) or not isinstance(meta, dict):
                raise ValueError("proxy_metadata must map candidate_id strings to dicts")
            gate._proxy_metadata[cid] = dict(meta)

        raw_best_score = data.get("best_proxy_score")
        gate._best_proxy_score = (
            None if raw_best_score is None else _require_finite("best_proxy_score", raw_best_score)
        )
        raw_best_cid = data.get("best_proxy_candidate_id")
        if raw_best_cid is not None and not isinstance(raw_best_cid, str):
            raise ValueError("best_proxy_candidate_id must be a string or null")
        gate._best_proxy_candidate_id = raw_best_cid

        raw_baseline = data.get("baseline_candidate_id")
        if raw_baseline is not None and not isinstance(raw_baseline, str):
            raise ValueError("baseline_candidate_id must be a string or null")
        gate._baseline_candidate_id = raw_baseline

        raw_obs = data.get("observations", [])
        if not isinstance(raw_obs, list):
            raise ValueError("observations must be a list")
        for entry in raw_obs:
            obs = PairedObservation.model_validate(entry)
            gate._obs_index[obs.candidate_id] = len(gate._observations)
            gate._observations.append(obs)
            gate._proxy_scores.setdefault(obs.candidate_id, obs.proxy_score)

        return gate

    @classmethod
    def from_json(cls, raw: str) -> YardstickGate:
        """Restore a YardstickGate from JSON created by to_json."""
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("YardstickGate checkpoint JSON must decode to an object")
        return cls.from_dict(parsed)
