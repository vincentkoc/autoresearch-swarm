"""Records and ports shared by the swarm scheduler, workers and search plugins."""

from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

Direction = Literal["minimize", "maximize"]
ConstraintOp = Literal["<=", "<", ">=", ">", "=="]
Resource = Literal["cpu", "gpu", "llm"]
Outcome = Literal["ok", "failed", "lost"]
FailureClass = Literal[
    "backend_setup",
    "command_exit",
    "timeout",
    "invalid_output",
    "remote_dispatch",
    "cancelled",
    "heartbeat_expired",
]

_CONSTRAINT_OPS = frozenset({"<=", "<", ">=", ">", "=="})


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


@dataclass(frozen=True)
class MetricConstraint:
    """Hard or advisory metric constraint evaluated on candidate observations."""

    metric: str
    op: ConstraintOp
    threshold: float
    required: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.metric, str) or not self.metric.strip():
            raise ValueError("MetricConstraint metric must be a non-empty string")
        if self.op not in _CONSTRAINT_OPS:
            raise ValueError(f"Unsupported MetricConstraint op: {self.op!r}")
        object.__setattr__(self, "threshold", _finite_number(self.threshold, "threshold"))
        if not isinstance(self.required, bool):
            raise ValueError("MetricConstraint required must be a boolean")


@dataclass(frozen=True)
class ReferenceBaseline:
    """Named reference baseline score and optional auxiliary metrics."""

    name: str
    score: float
    metrics: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("ReferenceBaseline name must be a non-empty string")
        object.__setattr__(self, "score", _finite_number(self.score, "score"))
        if not isinstance(self.metrics, dict):
            raise ValueError("ReferenceBaseline metrics must be a mapping")
        normalized: dict[str, float] = {}
        for key, raw in self.metrics.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("ReferenceBaseline metric names must be non-empty strings")
            normalized[key] = _finite_number(raw, f"metrics[{key!r}]")
        object.__setattr__(self, "metrics", normalized)


def _coerce_constraint(item: Any) -> MetricConstraint:
    return item if isinstance(item, MetricConstraint) else MetricConstraint(**item)


def _coerce_baseline(item: Any) -> ReferenceBaseline:
    return item if isinstance(item, ReferenceBaseline) else ReferenceBaseline(**item)


@dataclass(frozen=True, kw_only=True)
class Candidate:
    """An operator's JSON-serializable input to a trial, with explicit lineage."""

    candidate_id: str
    params: dict[str, Any] = field(default_factory=dict)
    parents: tuple[str, ...] = ()
    operator: str = "seed"
    family: str = "default"
    text: str | None = None
    diff: str | None = None
    source_revision: str | None = None
    # Per-proposal dispatch hints allow the same candidate to run other seeds or rungs.
    seed: int | None = None
    fidelity: float | None = None


@dataclass(frozen=True, kw_only=True)
class CampaignSpec:
    """One immutable campaign definition. Commands are argv, relative to task_dir."""

    campaign_id: str
    metric: str
    direction: Direction
    command: tuple[str, ...]
    max_trials: int | None
    max_workers: int
    project_id: str = "local"
    task_dir: str = "."
    resource: Resource = "cpu"
    candidates: tuple[Candidate, ...] = ()
    search_space: dict[str, list[Any]] = field(default_factory=dict)
    search: dict[str, Any] = field(default_factory=dict)
    verify: dict[str, Any] = field(default_factory=dict)
    proposer: str | None = None
    wait_for_candidates: bool = False
    poll_interval_seconds: float = 0.5
    selection_policy: str | None = None
    panel_policy: str | None = None
    evaluation_mode: Literal["auto", "direct", "smoke", "calibrated"] = "auto"
    confirm_policy: Literal["end", "every"] = "end"
    backend: str | None = None
    worker: str | None = None
    apply_diff: bool = False
    metric_regex: str | None = None
    options: dict[str, Any] = field(default_factory=dict)
    seed: int = 0
    fidelity: float = 1.0
    top_k: int = 1
    min_replicates: int = 1
    min_delta: float = 0.0
    constraints: tuple[MetricConstraint, ...] = ()
    reference_baselines: tuple[ReferenceBaseline, ...] = ()
    baseline_floor: str | None = None
    confirmation_replicates: int = 1
    min_improvement_margin: float = 0.0
    require_confirmation_for_parents: bool = False
    target: float | None = None
    max_attempts: int = 2
    trial_timeout_seconds: float = 300.0
    proposal_timeout_seconds: float = 10.0
    full_fidelity_work: int | None = None
    max_search_work: int | None = None
    max_cost: float | None = None
    max_hours: float | None = None
    price_per_hour: float | None = None
    price_per_million_input_tokens: float | None = None
    price_per_million_output_tokens: float | None = None
    estimated_input_tokens: int = 0
    estimated_output_tokens: int = 0
    search_panel: str | None = None
    selection_panel: str | None = None
    confirmation_panel: str | None = None

    def __post_init__(self) -> None:
        if self.metric_regex is not None:
            if not self.metric_regex:
                raise ValueError("metric_regex must be a non-empty regular expression")
            try:
                re.compile(self.metric_regex, re.MULTILINE)
            except re.error as exc:
                raise ValueError(f"Invalid metric_regex {self.metric_regex!r}: {exc}") from exc
        if (
            isinstance(self.poll_interval_seconds, bool)
            or not math.isfinite(self.poll_interval_seconds)
            or self.poll_interval_seconds <= 0
        ):
            raise ValueError("poll_interval_seconds must be finite and positive")
        if type(self.confirmation_replicates) is not int or self.confirmation_replicates < 1:
            raise ValueError("confirmation_replicates must be a positive integer")
        margin = _finite_number(self.min_improvement_margin, "min_improvement_margin")
        if margin < 0:
            raise ValueError("min_improvement_margin must be non-negative")
        object.__setattr__(self, "min_improvement_margin", margin)
        if not isinstance(self.require_confirmation_for_parents, bool):
            raise ValueError("require_confirmation_for_parents must be a boolean")
        if self.constraints:
            object.__setattr__(
                self,
                "constraints",
                tuple(_coerce_constraint(item) for item in self.constraints),
            )
        if self.reference_baselines:
            baselines = tuple(_coerce_baseline(item) for item in self.reference_baselines)
            seen_names: set[str] = set()
            for baseline in baselines:
                if baseline.name in seen_names:
                    raise ValueError(f"Duplicate reference baseline: {baseline.name!r}")
                seen_names.add(baseline.name)
            object.__setattr__(self, "reference_baselines", baselines)
        if self.baseline_floor is not None:
            if not isinstance(self.baseline_floor, str) or not self.baseline_floor.strip():
                raise ValueError("baseline_floor must be a non-empty baseline name")
            baseline_names = {b.name for b in self.reference_baselines}
            if self.baseline_floor not in baseline_names:
                raise ValueError(
                    f"Unknown baseline_floor {self.baseline_floor!r}; "
                    "declare it in reference_baselines"
                )
        if self.full_fidelity_work is None and self.max_search_work is None:
            return
        if any(
            type(n) is not int or n <= 0 for n in (self.full_fidelity_work, self.max_search_work)
        ):
            raise ValueError(
                "full_fidelity_work and max_search_work must both be positive integers"
            )
        if self.max_attempts != 1:
            raise ValueError("A search-work budget requires max_attempts=1")


@dataclass(frozen=True, kw_only=True)
class Trial:
    """Re-execution preserves this identity, seed, fidelity and candidate."""

    trial_id: str
    campaign_id: str
    candidate: Candidate
    seed: int
    fidelity: float


@dataclass(frozen=True, kw_only=True)
class Attempt:
    """A single worker claim of a trial. Timestamps are UTC epoch seconds."""

    attempt_id: str
    trial: Trial
    worker_id: str
    number: int
    started_at: float


@dataclass(frozen=True, kw_only=True)
class Result:
    """An attempt observation. Failed and lost attempts remain in the archive."""

    attempt: Attempt
    status: Outcome
    metrics: dict[str, float] = field(default_factory=dict)
    error: str | None = None
    logs: tuple[str, ...] = ()
    cost: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    peak_vram_mib: float | None = None
    failure_class: FailureClass | None = None
    feedback: dict[str, Any] = field(default_factory=dict)
    # Worker-measured backend execution wall time; absent on historical/expired results.
    elapsed_seconds: float | None = None


class Proposer(Protocol):
    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        """Return at most k candidates. An empty batch ends an idle search."""
        ...

    def tell(self, result: Result) -> None:
        """Observe a completed attempt, including failure."""
        ...


class Operator(Protocol):
    async def propose(
        self, spec: CampaignSpec, parents: Sequence[Candidate], k: int
    ) -> Sequence[Candidate]: ...


class Backend(Protocol):
    def free_slots(self, spec: CampaignSpec) -> int: ...

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        """Run command with SWARM_TRIAL, SWARM_METRICS and SWARM_FEEDBACK pointing to JSON files."""
        ...


class Worker(Protocol):
    async def run_once(
        self,
        spec: CampaignSpec,
        *,
        before_execute: Callable[[Attempt], Awaitable[None]] | None = None,
    ) -> bool:
        """Claim, heartbeat, call before_execute for this dispatch, then execute and report."""
        ...


class Evaluator(Protocol):
    def evaluate(
        self, spec: CampaignSpec, attempt: Attempt, metrics_path: Path
    ) -> dict[str, float]:
        """Read measurements produced by the task's evaluation stage."""
        ...


class Meter(Protocol):
    def estimate(self, spec: CampaignSpec, trial: Trial) -> float:
        """Cost to reserve when dispatching this trial, in campaign currency."""
        ...

    def charge(
        self,
        spec: CampaignSpec,
        attempt: Attempt,
        wall_seconds: float,
        input_tokens: int,
        output_tokens: int,
    ) -> float: ...


class WorkerQueue(Protocol):
    def claim(
        self,
        campaign_id: str,
        worker_id: str,
        *,
        reserve_cost: float | Callable[[Trial], float] = 0.0,
    ) -> Attempt | None:
        """Reserve budget and claim one queued trial in the same transaction."""
        ...

    def heartbeat(self, attempt_id: str, *, cost: float = 0.0) -> bool:
        """Refresh a live attempt with its measured cumulative cost so far."""
        ...

    def report(self, result: Result) -> bool:
        """Finish once. Failed or lost work requeues while attempts remain."""
        ...

    def requeue_expired(self, campaign_id: str, before: float) -> int:
        """Record active attempts last seen before this UTC timestamp as lost."""
        ...


class Store(WorkerQueue, Protocol):
    def create_campaign(
        self, spec: CampaignSpec, *, allow_budget_extension: bool = False
    ) -> None: ...

    def deadline(self, campaign_id: str) -> float | None:
        """Return the UTC timestamp at which the campaign stops admitting attempts."""
        ...

    def submit(self, trial: Trial) -> bool:
        """Insert once by trial id. A replay returns False."""
        ...

    def trials(self, campaign_id: str) -> Sequence[Trial]: ...

    def results(self, campaign_id: str, *, after: int = 0) -> Sequence[Result]:
        """Append-ordered observations. Skip the first 'after' observations."""
        ...

    def outstanding(self, campaign_id: str) -> int:
        """Count queued and running trials, including retries."""
        ...

    def queue_depth(self, campaign_id: str) -> tuple[int, int]:
        """Return queued and running trial counts from the same snapshot."""
        ...

    def select(
        self, campaign_id: str, trial_id: str, *, score: float | None = None, replicates: int = 1
    ) -> None:
        """Persist the selected successful trial."""
        ...

    def incumbent(self, campaign_id: str) -> tuple[str, float | None, int] | None:
        """Return the selected trial id, policy score and replicate count."""
        ...
