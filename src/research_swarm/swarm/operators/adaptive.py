"""Progress-adaptive exploration control, contrastive pair feedback, and lineage reflection."""

from __future__ import annotations

import difflib
import json
import math
import random
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import fmean
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_swarm.swarm.interfaces import Candidate, Direction, Result
from research_swarm.swarm.loop import candidate_key

DEFAULT_MIN_EXPLORATION = 0.10
DEFAULT_MAX_EXPLORATION = 0.75
DEFAULT_BASE_EXPLORATION = 0.30
DEFAULT_WINDOW_SIZE = 10
DEFAULT_STAGNATION_SCALE = 6
DEFAULT_MIN_NOVELTY_THRESHOLD = 0.65
DEFAULT_MAX_NOVELTY_THRESHOLD = 0.98

ContrastiveRelation = Literal["shared_parent", "parent_child", "same_family", "cross_family"]
StepOutcome = Literal["root", "improved", "regressed", "neutral", "failed"]
ExplorationRegime = Literal["exploit", "balanced", "explore"]


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _excerpt(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    if len(text) <= limit:
        return text
    marker = "...[truncated]"
    if limit <= len(marker):
        return text[:limit]
    return text[: limit - len(marker)] + marker


def _compact_feedback(feedback: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return a bounded, held-out-safe summary of structured worker feedback."""
    if not isinstance(feedback, Mapping) or not feedback:
        return None
    compact: dict[str, Any] = {}

    summary = feedback.get("summary")
    if isinstance(summary, str) and summary.strip():
        compact["summary"] = _excerpt(" ".join(summary.split()), 256)

    failing_tests = feedback.get("failing_tests")
    if isinstance(failing_tests, Sequence) and not isinstance(failing_tests, (str, bytes)):
        items = [str(item)[:96] for item in failing_tests[:8]]
        if items:
            compact["failing_tests"] = items

    raw_cases = feedback.get("case_scores")
    if isinstance(raw_cases, Mapping):
        valid_cases = [
            (key[:96], float(val))
            for key, val in raw_cases.items()
            if isinstance(key, str) and _is_finite_number(val)
        ]
        if valid_cases:
            if len(valid_cases) > 16:
                valid_cases.sort(key=lambda item: (item[1], item[0]))
                valid_cases = valid_cases[:16]
            compact["case_scores"] = dict(valid_cases)

    raw_profile = feedback.get("profile")
    if isinstance(raw_profile, str) and raw_profile.strip():
        compact["profile"] = _excerpt(" ".join(raw_profile.split()), 256)
    elif isinstance(raw_profile, Mapping) and raw_profile:
        bounded_profile: dict[str, Any] = {}
        for key, val in list(raw_profile.items())[:8]:
            if not isinstance(key, str):
                continue
            k_str = key[:64]
            if _is_finite_number(val) or isinstance(val, bool):
                bounded_profile[k_str] = val
            elif isinstance(val, str):
                bounded_profile[k_str] = _excerpt(val, 96)
            else:
                bounded_profile[k_str] = _excerpt(json.dumps(val, default=str), 96)
        if bounded_profile:
            compact["profile"] = bounded_profile

    trace = feedback.get("trace")
    if isinstance(trace, str) and trace.strip():
        compact["trace"] = _excerpt(trace.strip(), 256)

    return compact or None


class AdaptiveExplorationState(BaseModel):
    """Pure JSON-serializable state snapshot for AdaptiveExplorer checkpointing."""

    model_config = ConfigDict(extra="forbid", strict=True)

    format: Literal[1] = 1
    islands: int = Field(default=1, ge=1)
    window_size: int = Field(default=DEFAULT_WINDOW_SIZE, ge=1)
    min_exploration: float = Field(
        default=DEFAULT_MIN_EXPLORATION, ge=0.0, le=1.0, allow_inf_nan=False
    )
    max_exploration: float = Field(
        default=DEFAULT_MAX_EXPLORATION, ge=0.0, le=1.0, allow_inf_nan=False
    )
    base_exploration: float = Field(
        default=DEFAULT_BASE_EXPLORATION, ge=0.0, le=1.0, allow_inf_nan=False
    )
    stagnation_scale: int = Field(default=DEFAULT_STAGNATION_SCALE, ge=1)
    base_novelty_threshold: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    min_novelty_threshold: float = Field(
        default=DEFAULT_MIN_NOVELTY_THRESHOLD, ge=0.0, le=1.0, allow_inf_nan=False
    )
    max_novelty_threshold: float = Field(
        default=DEFAULT_MAX_NOVELTY_THRESHOLD, ge=0.0, le=1.0, allow_inf_nan=False
    )
    minimize: bool = True
    total_observations: int = Field(default=0, ge=0)
    total_improvements: int = Field(default=0, ge=0)
    stagnation_count: int = Field(default=0, ge=0)
    consecutive_improvements: int = Field(default=0, ge=0)
    best_score: float | None = Field(default=None, allow_inf_nan=False)
    recent_improved: list[bool] = Field(default_factory=list)
    recent_gains: list[float] = Field(default_factory=list)
    island_observations: list[int] = Field(default_factory=list)
    island_improvements: list[int] = Field(default_factory=list)
    island_recent_improved: list[list[bool]] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_invariants(self) -> AdaptiveExplorationState:
        if not (self.min_exploration <= self.base_exploration <= self.max_exploration):
            raise ValueError("expected min_exploration <= base_exploration <= max_exploration")
        if self.min_novelty_threshold > self.max_novelty_threshold:
            raise ValueError("expected min_novelty_threshold <= max_novelty_threshold")
        if len(self.recent_improved) > self.window_size:
            raise ValueError("recent_improved exceeds window_size")
        if len(self.recent_gains) > self.window_size:
            raise ValueError("recent_gains exceeds window_size")
        if any(not math.isfinite(gain) for gain in self.recent_gains):
            raise ValueError("recent_gains must contain finite numbers")
        if (
            len(self.island_observations) != self.islands
            or len(self.island_improvements) != self.islands
            or len(self.island_recent_improved) != self.islands
        ):
            raise ValueError("island arrays must match islands count")
        if any(count < 0 for count in self.island_observations) or any(
            count < 0 for count in self.island_improvements
        ):
            raise ValueError("island counters must be nonnegative")
        if any(len(window) > self.window_size for window in self.island_recent_improved):
            raise ValueError("island_recent_improved entry exceeds window_size")
        return self


class AdaptiveExplorer:
    """AdaEvolve-inspired progress-adaptive exploration and island allocation controller.

    Tracks sliding-window improvement velocity, consecutive non-improving evaluations
    (stagnation), and per-island productivity. Tightens exploitation when gains are
    compounding, and ramps up exploration, novelty pressure, and island breadth when
    stagnant.
    """

    def __init__(
        self,
        *,
        islands: int = 1,
        window_size: int = DEFAULT_WINDOW_SIZE,
        min_exploration: float = DEFAULT_MIN_EXPLORATION,
        max_exploration: float = DEFAULT_MAX_EXPLORATION,
        base_exploration: float = DEFAULT_BASE_EXPLORATION,
        stagnation_scale: int = DEFAULT_STAGNATION_SCALE,
        base_novelty_threshold: float | None = None,
        min_novelty_threshold: float = DEFAULT_MIN_NOVELTY_THRESHOLD,
        max_novelty_threshold: float = DEFAULT_MAX_NOVELTY_THRESHOLD,
        minimize: bool = True,
    ) -> None:
        if type(islands) is not int or islands < 1:
            raise ValueError("islands must be a positive integer")
        if type(window_size) is not int or window_size < 1:
            raise ValueError("window_size must be a positive integer")
        if type(stagnation_scale) is not int or stagnation_scale < 1:
            raise ValueError("stagnation_scale must be a positive integer")
        for label, value in (
            ("min_exploration", min_exploration),
            ("max_exploration", max_exploration),
            ("base_exploration", base_exploration),
            ("min_novelty_threshold", min_novelty_threshold),
            ("max_novelty_threshold", max_novelty_threshold),
        ):
            if not _is_finite_number(value) or not 0.0 <= float(value) <= 1.0:
                raise ValueError(f"{label} must be finite and in [0.0, 1.0]")
        if base_novelty_threshold is not None and (
            not _is_finite_number(base_novelty_threshold)
            or not 0.0 <= float(base_novelty_threshold) <= 1.0
        ):
            raise ValueError("base_novelty_threshold must be finite and in [0.0, 1.0]")
        if not (float(min_exploration) <= float(base_exploration) <= float(max_exploration)):
            raise ValueError("expected min_exploration <= base_exploration <= max_exploration")
        if float(min_novelty_threshold) > float(max_novelty_threshold):
            raise ValueError("expected min_novelty_threshold <= max_novelty_threshold")

        self.islands = islands
        self.window_size = window_size
        self.min_exploration = float(min_exploration)
        self.max_exploration = float(max_exploration)
        self.base_exploration = float(base_exploration)
        self.stagnation_scale = stagnation_scale
        self.base_novelty_threshold = (
            float(base_novelty_threshold) if base_novelty_threshold is not None else None
        )
        self.min_novelty_threshold = float(min_novelty_threshold)
        self.max_novelty_threshold = float(max_novelty_threshold)
        self.minimize = bool(minimize)

        self._total_observations = 0
        self._total_improvements = 0
        self._stagnation_count = 0
        self._consecutive_improvements = 0
        self._best_score: float | None = None
        self._recent_improved: list[bool] = []
        self._recent_gains: list[float] = []
        self._island_observations: list[int] = [0] * islands
        self._island_improvements: list[int] = [0] * islands
        self._island_recent_improved: list[list[bool]] = [[] for _ in range(islands)]

    @property
    def total_observations(self) -> int:
        return self._total_observations

    @property
    def total_improvements(self) -> int:
        return self._total_improvements

    @property
    def stagnation_count(self) -> int:
        return self._stagnation_count

    @property
    def consecutive_improvements(self) -> int:
        return self._consecutive_improvements

    @property
    def best_score(self) -> float | None:
        return self._best_score

    @property
    def improvement_velocity(self) -> float:
        """Recency-weighted sliding-window improvement rate in [0.0, 1.0]."""
        if not self._recent_improved:
            return 0.0
        weighted_hits = 0.0
        total_weight = 0.0
        for idx, improved in enumerate(self._recent_improved, start=1):
            weight = float(idx)
            total_weight += weight
            if improved:
                weighted_hits += weight
        return weighted_hits / total_weight if total_weight > 0.0 else 0.0

    @property
    def mean_recent_gain(self) -> float:
        """Mean positive improvement magnitude over the recent sliding window."""
        if not self._recent_gains:
            return 0.0
        return fmean(max(0.0, gain) for gain in self._recent_gains)

    @property
    def exploration_rate(self) -> float:
        """Current bounded exploration rate in [min_exploration, max_exploration]."""
        if not self._recent_improved and self._stagnation_count == 0:
            return self.base_exploration
        velocity = self.improvement_velocity
        if self._stagnation_count > 0:
            stag_factor = 1.0 - math.exp(-self._stagnation_count / float(self.stagnation_scale))
            explore_drive = min(1.0, 0.7 * stag_factor + 0.3 * (1.0 - velocity))
            rate = self.base_exploration + explore_drive * (
                self.max_exploration - self.base_exploration
            )
        else:
            streak_factor = 1.0 - math.exp(-self._consecutive_improvements / 3.0)
            exploit_signal = 0.5 * velocity + 0.5 * streak_factor
            rate = self.base_exploration - exploit_signal * (
                self.base_exploration - self.min_exploration
            )
        return max(self.min_exploration, min(self.max_exploration, rate))

    @property
    def novelty_pressure(self) -> float:
        """Normalized diversity pressure in [0.0, 1.0] derived from exploration_rate."""
        span = self.max_exploration - self.min_exploration
        if span <= 0.0:
            return 0.0
        return max(0.0, min(1.0, (self.exploration_rate - self.min_exploration) / span))

    @property
    def exploration_multiplier(self) -> float:
        """Relative multiplier around 1.0 for scaling downstream UCB exploration bonuses."""
        if self.base_exploration <= 0.0:
            return 1.0
        return self.exploration_rate / self.base_exploration

    @property
    def regime(self) -> ExplorationRegime:
        pressure = self.novelty_pressure
        if pressure <= 0.30:
            return "exploit"
        if pressure >= 0.65:
            return "explore"
        return "balanced"

    def novelty_threshold(self, base_threshold: float | None = None) -> float:
        """Compute adjusted structural similarity threshold for NoveltyFilter.

        Lower threshold rejects near-duplicates more strictly (higher diversity pressure
        during stagnation). Higher threshold allows tighter refinements when exploiting.
        """
        base = (
            float(base_threshold)
            if base_threshold is not None
            else (self.base_novelty_threshold if self.base_novelty_threshold is not None else 0.90)
        )
        if not _is_finite_number(base) or not 0.0 <= base <= 1.0:
            raise ValueError("base_threshold must be finite and in [0.0, 1.0]")
        rate = self.exploration_rate
        if rate >= self.base_exploration:
            up_span = self.max_exploration - self.base_exploration
            frac = min(1.0, (rate - self.base_exploration) / up_span) if up_span > 0.0 else 0.0
            floor = min(base, self.min_novelty_threshold)
            adjusted = base - frac * (base - floor)
        else:
            down_span = self.base_exploration - self.min_exploration
            frac = min(1.0, (self.base_exploration - rate) / down_span) if down_span > 0.0 else 0.0
            ceiling = max(base, self.max_novelty_threshold)
            adjusted = base + frac * (ceiling - base)
        return max(0.0, min(1.0, adjusted))

    def parent_novelty_weight(
        self, base_weight: float = 0.25, *, max_weight: float = 0.75, min_weight: float = 0.05
    ) -> float:
        """Compute adaptive parent-selection novelty weight bounded in [0.0, max_weight]."""
        if not _is_finite_number(base_weight) or not 0.0 <= float(base_weight) <= 1.0:
            raise ValueError("base_weight must be finite and in [0.0, 1.0]")
        if not _is_finite_number(max_weight) or not 0.0 <= float(max_weight) <= 1.0:
            raise ValueError("max_weight must be finite and in [0.0, 1.0]")
        if not _is_finite_number(min_weight) or not 0.0 <= float(min_weight) <= 1.0:
            raise ValueError("min_weight must be finite and in [0.0, 1.0]")
        base = min(float(base_weight), float(max_weight))
        lo = min(base, float(min_weight))
        hi = max(base, float(max_weight))
        rate = self.exploration_rate
        if rate >= self.base_exploration:
            up_span = self.max_exploration - self.base_exploration
            frac = min(1.0, (rate - self.base_exploration) / up_span) if up_span > 0.0 else 0.0
            weight = base + frac * (hi - base)
        else:
            down_span = self.base_exploration - self.min_exploration
            frac = min(1.0, (self.base_exploration - rate) / down_span) if down_span > 0.0 else 0.0
            weight = base - frac * (base - lo)
        return max(0.0, min(float(max_weight), weight))

    def island_improvement_rates(self) -> list[float]:
        """Return per-island recent improvement rate in [0.0, 1.0] (0.5 prior if unobserved)."""
        rates: list[float] = []
        for window in self._island_recent_improved:
            if not window:
                rates.append(0.5)
            else:
                rates.append(sum(1 for hit in window if hit) / float(len(window)))
        return rates

    def island_weights(self) -> list[float]:
        """Compute normalized island sampling probabilities summing to 1.0.

        Shifts weight toward productive islands when gains compound, and broadens
        selection (with an under-sampled island bonus) when stagnant.
        """
        if self.islands == 1:
            return [1.0]
        rates = self.island_improvement_rates()
        pressure = self.novelty_pressure
        exploit_beta = (1.0 - pressure) * 6.0
        explore_gamma = pressure * 1.5
        logits = [
            exploit_beta * rate + explore_gamma * (1.0 / math.sqrt(float(obs) + 1.0))
            for rate, obs in zip(rates, self._island_observations, strict=True)
        ]
        max_logit = max(logits)
        exp_vals = [math.exp(val - max_logit) for val in logits]
        total = sum(exp_vals)
        floor = 0.02 / float(self.islands)
        raw = (
            [val / total for val in exp_vals]
            if total > 0.0
            else [1.0 / self.islands] * self.islands
        )
        floored = [max(floor, w) for w in raw]
        norm = sum(floored)
        return [w / norm for w in floored]

    def select_island(
        self,
        rng: random.Random | None = None,
        *,
        eligible: Sequence[int] | None = None,
    ) -> int:
        """Sample an island index using the current adaptive island weights."""
        weights = self.island_weights()
        if eligible is not None:
            valid = [idx for idx in eligible if 0 <= idx < self.islands]
            if not valid:
                raise ValueError("eligible islands must contain at least one valid island index")
            pop_weights = [weights[idx] for idx in valid]
            if len(valid) == 1:
                return valid[0]
            generator = rng if rng is not None else random.Random()
            return generator.choices(valid, weights=pop_weights, k=1)[0]
        if self.islands == 1:
            return 0
        generator = rng if rng is not None else random.Random()
        return generator.choices(range(self.islands), weights=weights, k=1)[0]

    def observe(
        self,
        *,
        improved: bool | None = None,
        gain: float = 0.0,
        score: float | None = None,
        island: int = 0,
        is_baseline: bool = False,
    ) -> float:
        """Record one evaluation outcome and return the updated exploration_rate."""
        if type(island) is not int or not 0 <= island < self.islands:
            raise ValueError(f"island must be in [0, {self.islands - 1}]")
        if not _is_finite_number(gain):
            raise ValueError("gain must be a finite number")
        if score is not None and not _is_finite_number(score):
            raise ValueError("score must be a finite number")

        gain_val = float(gain)
        score_val = float(score) if score is not None else None
        baseline_event = is_baseline

        if improved is None:
            if score_val is not None:
                if self._best_score is None:
                    self._best_score = score_val
                    if gain_val > 0.0:
                        did_improve = True
                    else:
                        did_improve = False
                        baseline_event = True
                else:
                    delta = (
                        self._best_score - score_val
                        if self.minimize
                        else score_val - self._best_score
                    )
                    if gain_val == 0.0:
                        gain_val = delta
                    did_improve = delta > 0.0
                    if did_improve:
                        self._best_score = score_val
            else:
                did_improve = gain_val > 0.0
        else:
            did_improve = bool(improved)
            if score_val is not None and (
                self._best_score is None
                or (
                    (score_val < self._best_score)
                    if self.minimize
                    else (score_val > self._best_score)
                )
            ):
                self._best_score = score_val

        self._total_observations += 1
        self._island_observations[island] += 1

        if baseline_event and not did_improve:
            return self.exploration_rate

        if did_improve:
            self._total_improvements += 1
            self._island_improvements[island] += 1
            self._stagnation_count = 0
            self._consecutive_improvements += 1
        else:
            self._stagnation_count += 1
            self._consecutive_improvements = 0

        self._recent_improved.append(did_improve)
        if len(self._recent_improved) > self.window_size:
            self._recent_improved.pop(0)

        self._recent_gains.append(gain_val)
        if len(self._recent_gains) > self.window_size:
            self._recent_gains.pop(0)

        island_win = self._island_recent_improved[island]
        island_win.append(did_improve)
        if len(island_win) > self.window_size:
            island_win.pop(0)

        return self.exploration_rate

    def state(self) -> AdaptiveExplorationState:
        """Return a validated snapshot of the current adaptive controller state."""
        return AdaptiveExplorationState(
            format=1,
            islands=self.islands,
            window_size=self.window_size,
            min_exploration=self.min_exploration,
            max_exploration=self.max_exploration,
            base_exploration=self.base_exploration,
            stagnation_scale=self.stagnation_scale,
            base_novelty_threshold=self.base_novelty_threshold,
            min_novelty_threshold=self.min_novelty_threshold,
            max_novelty_threshold=self.max_novelty_threshold,
            minimize=self.minimize,
            total_observations=self._total_observations,
            total_improvements=self._total_improvements,
            stagnation_count=self._stagnation_count,
            consecutive_improvements=self._consecutive_improvements,
            best_score=self._best_score,
            recent_improved=list(self._recent_improved),
            recent_gains=[float(g) for g in self._recent_gains],
            island_observations=list(self._island_observations),
            island_improvements=list(self._island_improvements),
            island_recent_improved=[list(w) for w in self._island_recent_improved],
        )

    def checkpoint_state(self) -> dict[str, Any]:
        """Serialize adaptive state into a pure JSON-compatible dictionary."""
        return self.state().model_dump(mode="json")

    def restore_state(self, state: Mapping[str, Any] | AdaptiveExplorationState) -> None:
        """Restore adaptive state from a serialized checkpoint dictionary or state model."""
        if isinstance(state, AdaptiveExplorationState):
            saved = state
        else:
            saved = AdaptiveExplorationState.model_validate_json(
                json.dumps(dict(state), allow_nan=False)
            )
        if saved.islands != self.islands:
            raise ValueError(
                f"Adaptive checkpoint islands ({saved.islands}) does not match "
                f"configured islands ({self.islands})"
            )
        self.window_size = saved.window_size
        self.min_exploration = float(saved.min_exploration)
        self.max_exploration = float(saved.max_exploration)
        self.base_exploration = float(saved.base_exploration)
        self.stagnation_scale = saved.stagnation_scale
        self.base_novelty_threshold = (
            float(saved.base_novelty_threshold)
            if saved.base_novelty_threshold is not None
            else None
        )
        self.min_novelty_threshold = float(saved.min_novelty_threshold)
        self.max_novelty_threshold = float(saved.max_novelty_threshold)
        self.minimize = saved.minimize
        self._total_observations = saved.total_observations
        self._total_improvements = saved.total_improvements
        self._stagnation_count = saved.stagnation_count
        self._consecutive_improvements = saved.consecutive_improvements
        self._best_score = float(saved.best_score) if saved.best_score is not None else None
        self._recent_improved = list(saved.recent_improved)
        self._recent_gains = [float(g) for g in saved.recent_gains]
        self._island_observations = list(saved.island_observations)
        self._island_improvements = list(saved.island_improvements)
        self._island_recent_improved = [list(w) for w in saved.island_recent_improved]

    def summary(self) -> dict[str, Any]:
        """Compact JSON-serializable guidance snapshot for prompts and telemetry."""
        payload: dict[str, Any] = {
            "regime": self.regime,
            "exploration_rate": round(self.exploration_rate, 4),
            "improvement_velocity": round(self.improvement_velocity, 4),
            "stagnation_count": self._stagnation_count,
            "novelty_pressure": round(self.novelty_pressure, 4),
        }
        if self.islands > 1:
            payload["island_weights"] = [round(w, 4) for w in self.island_weights()]
        return payload


@dataclass(frozen=True)
class ContrastivePair:
    """High-signal comparison between a stronger candidate and a weaker or regressed peer."""

    winner_id: str
    loser_id: str
    metric: str
    direction: Direction
    winner_score: float
    loser_score: float
    metric_delta: float
    relation: ContrastiveRelation
    shared_parent_id: str | None = None
    family: str | None = None
    winner_operator: str = ""
    loser_operator: str = ""
    winner_summary: str = ""
    loser_summary: str = ""
    param_diff: dict[str, dict[str, Any]] = field(default_factory=dict)
    diff_summary: str | None = None
    winner_feedback: dict[str, Any] | None = None
    loser_feedback: dict[str, Any] | None = None
    winner_rationale: str | None = None
    loser_rationale: str | None = None

    def as_prompt_dict(
        self,
        *,
        max_summary_chars: int = 320,
        max_diff_chars: int = 480,
    ) -> dict[str, Any]:
        """Return a compact, bounded dictionary suitable for LLM proposer context."""
        payload: dict[str, Any] = {
            "relation": self.relation,
            "metric": self.metric,
            "direction": self.direction,
            "metric_delta": round(self.metric_delta, 6),
            "winner": {
                "candidate_id": self.winner_id,
                "score": self.winner_score,
                "operator": self.winner_operator,
            },
            "loser": {
                "candidate_id": self.loser_id,
                "score": self.loser_score,
                "operator": self.loser_operator,
            },
        }
        if self.shared_parent_id is not None:
            payload["shared_parent_id"] = self.shared_parent_id
        if self.family is not None:
            payload["family"] = self.family

        w_sum = _excerpt(self.winner_summary, max_summary_chars)
        if w_sum:
            payload["winner"]["summary"] = w_sum
        l_sum = _excerpt(self.loser_summary, max_summary_chars)
        if l_sum:
            payload["loser"]["summary"] = l_sum

        if self.winner_rationale:
            payload["winner"]["rationale"] = _excerpt(self.winner_rationale, 200)
        if self.loser_rationale:
            payload["loser"]["rationale"] = _excerpt(self.loser_rationale, 200)

        if self.winner_feedback:
            payload["winner"]["feedback"] = self.winner_feedback
        if self.loser_feedback:
            payload["loser"]["feedback"] = self.loser_feedback

        if self.param_diff:
            payload["param_diff"] = dict(list(self.param_diff.items())[:12])
        if self.diff_summary:
            diff_ex = _excerpt(self.diff_summary, max_diff_chars)
            if diff_ex:
                payload["diff_summary"] = diff_ex
        return payload


@dataclass(frozen=True)
class LineageStep:
    """One node along a root -> child mutation trajectory."""

    candidate_id: str
    parent_id: str | None
    operator: str
    score: float | None
    delta_from_parent: float | None
    outcome: StepOutcome
    change_summary: str = ""
    reason: str | None = None

    def as_prompt_dict(
        self,
        *,
        max_step_chars: int = 160,
        max_reason_chars: int = 160,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "candidate_id": self.candidate_id,
            "operator": self.operator,
            "outcome": self.outcome,
        }
        if self.parent_id is not None:
            payload["parent_id"] = self.parent_id
        if self.score is not None:
            payload["score"] = self.score
        if self.delta_from_parent is not None:
            payload["delta_from_parent"] = round(self.delta_from_parent, 6)
        change = _excerpt(self.change_summary, max_step_chars)
        if change:
            payload["change"] = change
        reason = _excerpt(self.reason, max_reason_chars)
        if reason:
            payload["reason"] = reason
        return payload


@dataclass(frozen=True)
class LineageTrajectory:
    """Concise Dream-RSI style root -> child mutation chain showing gains and regressions."""

    root_id: str
    leaf_id: str
    metric: str
    direction: Direction
    steps: tuple[LineageStep, ...]
    net_delta: float | None
    improvements: int
    regressions: int
    summary: str

    def as_prompt_dict(
        self,
        *,
        max_step_chars: int = 160,
        max_reason_chars: int = 160,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "root_id": self.root_id,
            "leaf_id": self.leaf_id,
            "metric": self.metric,
            "direction": self.direction,
            "improvements": self.improvements,
            "regressions": self.regressions,
            "summary": _excerpt(self.summary, 320) or self.summary[:320],
            "steps": [
                step.as_prompt_dict(
                    max_step_chars=max_step_chars,
                    max_reason_chars=max_reason_chars,
                )
                for step in self.steps
            ],
        }
        if self.net_delta is not None:
            payload["net_delta"] = round(self.net_delta, 6)
        return payload


@dataclass
class _CandidateObservation:
    candidate: Candidate
    score: float | None
    fidelity: float | None
    status: Literal["ok", "failed", "unscored"]
    feedback: dict[str, Any] | None
    error: str | None


def _collect_observations(
    results: Sequence[Result],
    candidates: Mapping[str, Candidate] | Sequence[Candidate] | None,
    *,
    metric: str,
    disqualified_keys: Collection[str],
) -> tuple[dict[str, Candidate], dict[str, _CandidateObservation]]:
    cand_by_id: dict[str, Candidate] = {}
    if isinstance(candidates, Mapping):
        for cid, cand in candidates.items():
            cand_by_id[cid] = cand
    elif candidates is not None:
        for cand in candidates:
            cand_by_id[cand.candidate_id] = cand

    scores_by_fid: dict[str, dict[float, dict[int, float]]] = defaultdict(lambda: defaultdict(dict))
    feedback_by_id: dict[str, dict[str, Any]] = {}
    error_by_id: dict[str, str] = {}
    failed_ids: set[str] = set()

    for res in results:
        trial = res.attempt.trial
        cand = trial.candidate
        cand_by_id.setdefault(cand.candidate_id, cand)
        compact_fb = _compact_feedback(res.feedback)
        if compact_fb is not None:
            feedback_by_id[cand.candidate_id] = compact_fb
        if res.status == "failed":
            failed_ids.add(cand.candidate_id)
            if res.error:
                error_by_id[cand.candidate_id] = res.error
            continue
        if res.status != "ok":
            continue
        if candidate_key(cand) in disqualified_keys:
            continue
        val = res.metrics.get(metric)
        if val is not None and _is_finite_number(val):
            scores_by_fid[cand.candidate_id][trial.fidelity].setdefault(trial.seed, float(val))

    observations: dict[str, _CandidateObservation] = {}
    for cid, cand in cand_by_id.items():
        fids = scores_by_fid.get(cid)
        if fids:
            best_fid = max(fids)
            mean_score = fmean(fids[best_fid].values())
            observations[cid] = _CandidateObservation(
                candidate=cand,
                score=mean_score,
                fidelity=best_fid,
                status="ok",
                feedback=feedback_by_id.get(cid),
                error=None,
            )
        elif cid in failed_ids:
            observations[cid] = _CandidateObservation(
                candidate=cand,
                score=None,
                fidelity=None,
                status="failed",
                feedback=feedback_by_id.get(cid),
                error=error_by_id.get(cid),
            )
        else:
            observations[cid] = _CandidateObservation(
                candidate=cand,
                score=None,
                fidelity=None,
                status="unscored",
                feedback=feedback_by_id.get(cid),
                error=None,
            )
    return cand_by_id, observations


def _candidate_summary(candidate: Candidate, max_chars: int) -> str:
    if candidate.diff:
        changed = [
            line
            for line in candidate.diff.splitlines()
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        ]
        body = "\n".join(changed) if changed else candidate.diff.strip()
        return _excerpt(body, max_chars) or ""
    if candidate.text:
        return _excerpt(" ".join(candidate.text.split()), max_chars) or ""
    if candidate.params:
        rendered = ", ".join(
            f"{k}={json.dumps(v, sort_keys=True)}" for k, v in sorted(candidate.params.items())
        )
        return _excerpt(rendered, max_chars) or ""
    return ""


def _param_diff(loser: Candidate, winner: Candidate) -> dict[str, dict[str, Any]]:
    diff: dict[str, dict[str, Any]] = {}
    all_keys = sorted(set(loser.params) | set(winner.params))
    for key in all_keys:
        l_val = loser.params.get(key)
        w_val = winner.params.get(key)
        if l_val != w_val:
            diff[key] = {"loser": l_val, "winner": w_val}
            if len(diff) >= 12:
                break
    return diff


def _diff_between(loser: Candidate, winner: Candidate, max_chars: int) -> str | None:
    loser_body = loser.diff if (loser.diff or winner.diff) else loser.text
    winner_body = winner.diff if (loser.diff or winner.diff) else winner.text
    if loser_body or winner_body:
        l_lines = (loser_body or "").splitlines()
        w_lines = (winner_body or "").splitlines()
        unified = list(
            difflib.unified_diff(
                l_lines,
                w_lines,
                fromfile=loser.candidate_id,
                tofile=winner.candidate_id,
                n=1,
                lineterm="",
            )
        )
        if unified:
            return _excerpt("\n".join(unified), max_chars)
        return _excerpt(winner_body or loser_body, max_chars)
    pdiff = _param_diff(loser, winner)
    if pdiff:
        parts = [
            (
                f"{k}: {json.dumps(v['loser'], sort_keys=True)} "
                f"-> {json.dumps(v['winner'], sort_keys=True)}"
            )
            for k, v in pdiff.items()
        ]
        return _excerpt("; ".join(parts), max_chars)
    return None


def _change_vs_parent(parent: Candidate | None, child_cand: Candidate, max_chars: int) -> str:
    if parent is None:
        return _candidate_summary(child_cand, max_chars)
    pdiff = _param_diff(parent, child_cand)
    if pdiff and not child_cand.diff and not child_cand.text:
        parts = [
            (
                f"{k}: {json.dumps(v['loser'], sort_keys=True)} "
                f"-> {json.dumps(v['winner'], sort_keys=True)}"
            )
            for k, v in pdiff.items()
        ]
        return _excerpt("; ".join(parts), max_chars) or ""
    if child_cand.diff or child_cand.text:
        delta = _diff_between(parent, child_cand, max_chars)
        if delta:
            return delta
    return _candidate_summary(child_cand, max_chars)


def _step_reason(
    obs: _CandidateObservation,
    rationale: str | None,
    max_chars: int,
) -> str | None:
    parts: list[str] = []
    if rationale:
        parts.append(" ".join(rationale.split()))
    if obs.error:
        parts.append(f"error: {' '.join(obs.error.split())}")
    if obs.feedback:
        summary = obs.feedback.get("summary")
        if isinstance(summary, str) and summary.strip():
            parts.append(summary.strip())
        failing = obs.feedback.get("failing_tests")
        if isinstance(failing, list) and failing:
            parts.append(f"failing_tests: {', '.join(str(t) for t in failing[:3])}")
    if not parts:
        return None
    return _excerpt("; ".join(parts), max_chars)


def build_contrastive_pairs(
    results: Sequence[Result],
    candidates: Mapping[str, Candidate] | Sequence[Candidate] | None = None,
    *,
    metric: str,
    direction: Direction = "minimize",
    max_pairs: int = 3,
    max_summary_chars: int = 320,
    max_diff_chars: int = 480,
    disqualified_keys: Collection[str] = frozenset(),
    rationales: Mapping[str, str] | None = None,
) -> list[ContrastivePair]:
    """Select up to max_pairs high-signal contrastive pairs from archived results.

    Pairs stronger/improving candidates against weaker or regressed peers at the same
    fidelity, preferring shared-parent siblings and parent-child transitions over
    same-family and cross-family pairs. Never inspects held-out metrics.
    """
    if max_pairs <= 0:
        return []
    minimize = direction == "minimize"
    _, observations = _collect_observations(
        results, candidates, metric=metric, disqualified_keys=disqualified_keys
    )

    scored_obs = [
        obs for obs in observations.values() if obs.status == "ok" and obs.score is not None
    ]
    if len(scored_obs) < 2:
        return []

    scored_obs.sort(
        key=lambda obs: (
            -(obs.fidelity if obs.fidelity is not None else 0.0),
            obs.score if minimize else -(obs.score if obs.score is not None else 0.0),
            obs.candidate.candidate_id,
        )
    )
    rank_by_id = {obs.candidate.candidate_id: idx for idx, obs in enumerate(scored_obs)}

    def _improvement(better: float, worse: float) -> float:
        return (worse - better) if minimize else (better - worse)

    candidate_pairs: list[
        tuple[
            tuple[float, int, int, float, str, str],
            _CandidateObservation,
            _CandidateObservation,
            ContrastiveRelation,
            str | None,
            float,
        ]
    ] = []

    for i, obs_a in enumerate(scored_obs):
        for obs_b in scored_obs[i + 1 :]:
            if obs_a.fidelity != obs_b.fidelity:
                continue
            if obs_a.score is None or obs_b.score is None:
                continue
            winner_score = obs_a.score
            loser_score = obs_b.score
            delta = _improvement(winner_score, loser_score)
            if delta <= 0.0:
                continue
            winner_obs, loser_obs = obs_a, obs_b
            w_cand = winner_obs.candidate
            l_cand = loser_obs.candidate

            shared_parents = [p for p in w_cand.parents if p in l_cand.parents]
            shared_parent_id: str | None = None
            relation: ContrastiveRelation
            tier: int
            improving_vs_regressed = False

            if shared_parents:
                relation = "shared_parent"
                shared_parent_id = shared_parents[0]
                tier = 0
                parent_obs = observations.get(shared_parent_id)
                if (
                    parent_obs is not None
                    and parent_obs.score is not None
                    and parent_obs.fidelity == winner_obs.fidelity
                ):
                    w_gain = _improvement(winner_score, parent_obs.score)
                    l_gain = _improvement(loser_score, parent_obs.score)
                    if w_gain > 0.0 and l_gain < 0.0:
                        improving_vs_regressed = True
            elif l_cand.candidate_id in w_cand.parents or w_cand.candidate_id in l_cand.parents:
                relation = "parent_child"
                shared_parent_id = (
                    l_cand.candidate_id
                    if l_cand.candidate_id in w_cand.parents
                    else w_cand.candidate_id
                )
                tier = 1
                if w_cand.candidate_id in l_cand.parents:
                    # Direct child regression from parent is especially informative.
                    improving_vs_regressed = True
            elif w_cand.family == l_cand.family:
                relation = "same_family"
                tier = 2
            else:
                relation = "cross_family"
                tier = 3

            winner_rank = rank_by_id[w_cand.candidate_id]
            signal = delta / (1.0 + 0.25 * winner_rank)
            sort_key = (
                -(winner_obs.fidelity if winner_obs.fidelity is not None else 0.0),
                tier,
                0 if improving_vs_regressed else 1,
                -signal,
                w_cand.candidate_id,
                l_cand.candidate_id,
            )
            candidate_pairs.append(
                (sort_key, winner_obs, loser_obs, relation, shared_parent_id, delta)
            )

    candidate_pairs.sort(key=lambda row: row[0])

    selected: list[ContrastivePair] = []
    used_losers: set[str] = set()
    used_winners: dict[str, int] = defaultdict(int)
    rat_map = rationales or {}

    def _emit(
        winner_obs: _CandidateObservation,
        loser_obs: _CandidateObservation,
        relation: ContrastiveRelation,
        shared_parent_id: str | None,
        delta: float,
    ) -> ContrastivePair:
        assert winner_obs.score is not None and loser_obs.score is not None
        w_cand = winner_obs.candidate
        l_cand = loser_obs.candidate
        return ContrastivePair(
            winner_id=w_cand.candidate_id,
            loser_id=l_cand.candidate_id,
            metric=metric,
            direction=direction,
            winner_score=winner_obs.score,
            loser_score=loser_obs.score,
            metric_delta=delta,
            relation=relation,
            shared_parent_id=shared_parent_id,
            family=w_cand.family if w_cand.family == l_cand.family else None,
            winner_operator=w_cand.operator,
            loser_operator=l_cand.operator,
            winner_summary=_candidate_summary(w_cand, max_summary_chars),
            loser_summary=_candidate_summary(l_cand, max_summary_chars),
            param_diff=_param_diff(l_cand, w_cand),
            diff_summary=_diff_between(l_cand, w_cand, max_diff_chars),
            winner_feedback=winner_obs.feedback,
            loser_feedback=loser_obs.feedback,
            winner_rationale=rat_map.get(w_cand.candidate_id),
            loser_rationale=rat_map.get(l_cand.candidate_id),
        )

    # First pass: maximize coverage of distinct losers and avoid over-repeating one winner.
    for _, winner_obs, loser_obs, relation, shared_parent_id, delta in candidate_pairs:
        if len(selected) >= max_pairs:
            break
        w_id = winner_obs.candidate.candidate_id
        l_id = loser_obs.candidate.candidate_id
        if l_id in used_losers or used_winners[w_id] >= 2:
            continue
        selected.append(_emit(winner_obs, loser_obs, relation, shared_parent_id, delta))
        used_losers.add(l_id)
        used_winners[w_id] += 1

    # Second pass: fill remaining slots if needed without duplicating exact pairs.
    if len(selected) < max_pairs:
        seen_pairs = {(p.winner_id, p.loser_id) for p in selected}
        for _, winner_obs, loser_obs, relation, shared_parent_id, delta in candidate_pairs:
            if len(selected) >= max_pairs:
                break
            pair_id = (winner_obs.candidate.candidate_id, loser_obs.candidate.candidate_id)
            if pair_id in seen_pairs:
                continue
            selected.append(_emit(winner_obs, loser_obs, relation, shared_parent_id, delta))
            seen_pairs.add(pair_id)

    return selected


def build_lineage_trajectories(
    results: Sequence[Result],
    candidates: Mapping[str, Candidate] | Sequence[Candidate] | None = None,
    *,
    metric: str,
    direction: Direction = "minimize",
    max_trajectories: int = 3,
    max_depth: int = 6,
    max_step_chars: int = 160,
    max_reason_chars: int = 160,
    disqualified_keys: Collection[str] = frozenset(),
    rationales: Mapping[str, str] | None = None,
) -> list[LineageTrajectory]:
    """Extract concise root -> child mutation chains showing improvements and regressions."""
    if max_trajectories <= 0 or max_depth < 2:
        return []
    minimize = direction == "minimize"
    cand_by_id, observations = _collect_observations(
        results, candidates, metric=metric, disqualified_keys=disqualified_keys
    )
    if not observations:
        return []

    rat_map = rationales or {}

    def _improvement(better: float, worse: float) -> float:
        return (worse - better) if minimize else (better - worse)

    # Identify which candidate IDs are referenced as primary parents by any observed child.
    has_children: set[str] = set()
    for cid, obs in observations.items():
        if obs.status == "unscored":
            continue
        if obs.candidate.parents:
            parent_id = obs.candidate.parents[0]
            if parent_id in cand_by_id and parent_id != cid:
                has_children.add(parent_id)

    def _build_chain(leaf_id: str) -> list[str]:
        chain: list[str] = []
        visited: set[str] = set()
        current: str | None = leaf_id
        while current is not None and current not in visited:
            visited.add(current)
            chain.append(current)
            cand = cand_by_id.get(current)
            if cand is None or not cand.parents:
                break
            parent_id = cand.parents[0]
            if parent_id not in cand_by_id:
                break
            current = parent_id
        chain.reverse()
        return chain

    trajectories: list[tuple[LineageTrajectory, float | None, float]] = []
    for cid, obs in observations.items():
        if obs.status == "unscored" or cid in has_children:
            continue
        chain = _build_chain(cid)
        if len(chain) < 2:
            continue
        if len(chain) > max_depth:
            chain = [chain[0], *chain[-(max_depth - 1) :]]

        steps: list[LineageStep] = []
        improvements = 0
        regressions = 0
        for idx, node_id in enumerate(chain):
            node_obs = observations[node_id]
            step_parent_id: str | None = chain[idx - 1] if idx > 0 else None
            parent_obs = observations[step_parent_id] if step_parent_id is not None else None
            delta_from_parent: float | None = None
            outcome: StepOutcome
            if idx == 0:
                outcome = "root"
            elif node_obs.status == "failed":
                outcome = "failed"
                regressions += 1
            elif (
                node_obs.score is not None
                and parent_obs is not None
                and parent_obs.score is not None
                and node_obs.fidelity == parent_obs.fidelity
            ):
                delta_from_parent = _improvement(node_obs.score, parent_obs.score)
                if delta_from_parent > 0.0:
                    outcome = "improved"
                    improvements += 1
                elif delta_from_parent < 0.0:
                    outcome = "regressed"
                    regressions += 1
                else:
                    outcome = "neutral"
            else:
                outcome = "neutral"

            change = _change_vs_parent(
                parent_obs.candidate if parent_obs is not None else None,
                node_obs.candidate,
                max_step_chars,
            )
            reason = _step_reason(node_obs, rat_map.get(node_id), max_reason_chars)
            steps.append(
                LineageStep(
                    candidate_id=node_id,
                    parent_id=step_parent_id,
                    operator=node_obs.candidate.operator,
                    score=node_obs.score,
                    delta_from_parent=delta_from_parent,
                    outcome=outcome,
                    change_summary=change,
                    reason=reason,
                )
            )

        root_obs = observations[chain[0]]
        leaf_obs = observations[chain[-1]]
        net_delta: float | None = None
        if (
            root_obs.score is not None
            and leaf_obs.score is not None
            and root_obs.fidelity == leaf_obs.fidelity
        ):
            net_delta = _improvement(leaf_obs.score, root_obs.score)

        # Build concise one-line summary string.
        parts: list[str] = []
        for idx, step in enumerate(steps):
            score_txt = f"{step.score:.4g}" if step.score is not None else step.outcome
            if idx == 0:
                parts.append(f"{step.candidate_id}({score_txt})")
            else:
                if step.delta_from_parent is not None:
                    sign = "+" if step.delta_from_parent >= 0.0 else ""
                    edge = f"{step.operator}:{sign}{step.delta_from_parent:.4g}"
                else:
                    edge = f"{step.operator}:{step.outcome}"
                parts.append(f"-[{edge}]-> {step.candidate_id}({score_txt})")
        summary = _excerpt(" ".join(parts), 320) or " ".join(parts)[:320]

        traj = LineageTrajectory(
            root_id=chain[0],
            leaf_id=chain[-1],
            metric=metric,
            direction=direction,
            steps=tuple(steps),
            net_delta=net_delta,
            improvements=improvements,
            regressions=regressions,
            summary=summary,
        )
        fidelity_val = leaf_obs.fidelity if leaf_obs.fidelity is not None else -1.0
        trajectories.append((traj, leaf_obs.score, fidelity_val))

    if not trajectories:
        return []

    selected: list[LineageTrajectory] = []
    chosen_leaves: set[str] = set()

    # 1) Best-scoring trajectory (shows what sequence of mutations worked).
    scored_trajs = [item for item in trajectories if item[1] is not None]
    if scored_trajs:
        best_item = min(
            scored_trajs,
            key=lambda item: (
                -item[2],
                item[1] if minimize else -item[1],  # type: ignore[operator]
                -len(item[0].steps),
                item[0].leaf_id,
            ),
        )
        selected.append(best_item[0])
        chosen_leaves.add(best_item[0].leaf_id)

    # 2) Highest-signal trajectory with a regression/failure (shows what broke and why).
    if len(selected) < max_trajectories:
        regressed = [
            item
            for item in trajectories
            if item[0].leaf_id not in chosen_leaves and item[0].regressions > 0
        ]
        if regressed:
            regressed.sort(
                key=lambda item: (
                    0 if item[0].improvements > 0 else 1,
                    -item[0].regressions,
                    -len(item[0].steps),
                    item[0].leaf_id,
                )
            )
            selected.append(regressed[0][0])
            chosen_leaves.add(regressed[0][0].leaf_id)

    # 3) Remaining trajectories ranked by depth, signal activity, and score.
    remaining = [item for item in trajectories if item[0].leaf_id not in chosen_leaves]
    remaining.sort(
        key=lambda item: (
            -item[2],
            -(item[0].improvements + item[0].regressions),
            -len(item[0].steps),
            ((item[1] if minimize else -item[1]) if item[1] is not None else math.inf),
            item[0].leaf_id,
        )
    )
    for item in remaining:
        if len(selected) >= max_trajectories:
            break
        selected.append(item[0])

    return selected


__all__ = [
    "AdaptiveExplorationState",
    "AdaptiveExplorer",
    "ContrastivePair",
    "ContrastiveRelation",
    "DEFAULT_BASE_EXPLORATION",
    "DEFAULT_MAX_EXPLORATION",
    "DEFAULT_MAX_NOVELTY_THRESHOLD",
    "DEFAULT_MIN_EXPLORATION",
    "DEFAULT_MIN_NOVELTY_THRESHOLD",
    "DEFAULT_STAGNATION_SCALE",
    "DEFAULT_WINDOW_SIZE",
    "ExplorationRegime",
    "LineageStep",
    "LineageTrajectory",
    "StepOutcome",
    "build_contrastive_pairs",
    "build_lineage_trajectories",
]
