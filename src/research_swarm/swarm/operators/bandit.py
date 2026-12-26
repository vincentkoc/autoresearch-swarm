"""Cost-aware operator allocation for the campaign proposer's ask/tell interface."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from research_swarm.swarm.interfaces import Candidate

DEFAULT_EXPLORATION = 1.0
_ProposalOutcome = Sequence[Candidate] | KeyboardInterrupt | SystemExit
ProposalJob = asyncio.Task[_ProposalOutcome]


def start_proposal(request: Callable[[], Awaitable[Sequence[Candidate]]]) -> ProposalJob:
    async def run() -> _ProposalOutcome:
        try:
            return await request()
        except TimeoutError:
            return ()
        except (KeyboardInterrupt, SystemExit) as exc:
            # asyncio stops the loop if these escape a child task before its caller resumes.
            return exc

    return asyncio.create_task(run())


def proposal_result(job: ProposalJob) -> Sequence[Candidate]:
    outcome = job.result()
    if isinstance(outcome, (KeyboardInterrupt, SystemExit)):
        raise outcome
    return outcome


@dataclass
class _ArmTotals:
    pulls: int = 0
    empty_pulls: int = 0
    gain: float = 0.0
    loss: float = 0.0
    regressions: int = 0

    @property
    def net_gain(self) -> float:
        return self.gain - self.loss


@dataclass
class _MeasuredArm(_ArmTotals):
    cost: float = 0.0

    @property
    def rate(self) -> float:
        return self.net_gain / self.cost if self.cost else 0.0


def _allocate(
    arms: Mapping[str, _ArmTotals], rates: Mapping[str, float], exploration: float
) -> str:
    if not rates:
        raise ValueError("no eligible operators")
    pos_scale = max((r for r in rates.values() if r > 0.0), default=0.0)
    neg_scale = max((-r for r in rates.values() if r < 0.0), default=0.0)
    all_scale = max(pos_scale, neg_scale) or 1.0
    total = sum(arm.pulls for arm in arms.values())

    def normalize(rate: float) -> float:
        if rate > 0.0:
            return rate / pos_scale
        if rate < 0.0:
            return rate / all_scale
        return 0.0

    def priority(name: str) -> float:
        arm = arms[name]
        if arm.pulls:
            return normalize(rates[name]) + exploration * math.sqrt(math.log1p(total) / arm.pulls)
        if not arm.empty_pulls:
            return math.inf
        return normalize(rates[name]) + exploration * math.sqrt(math.log1p(total) / arm.empty_pulls)

    chosen = max(rates, key=priority)
    arms[chosen].pulls += 1
    return chosen


def _cancel_pull(arm: _ArmTotals, count: int) -> None:
    if count < 0:
        raise ValueError("expected nonnegative cancel count")
    released = min(arm.pulls, count)
    arm.pulls -= released
    if released:
        arm.empty_pulls += released


class OperatorBandit:
    """Allocate portfolio slots against the measured cost supplied by the search policy."""

    def __init__(self, names: Iterable[str], exploration: float = DEFAULT_EXPLORATION) -> None:
        self.arms = {name: _MeasuredArm() for name in names}
        if not self.arms or not math.isfinite(exploration) or exploration < 0:
            raise ValueError("expected operators and finite nonnegative exploration")
        self.exploration = exploration

    def choose(self, eligible: Iterable[str]) -> str:
        rates = {name: self.arms[name].rate for name in eligible}
        return _allocate(self.arms, rates, self.exploration)

    def cancel_pull(self, name: str, count: int = 1) -> None:
        _cancel_pull(self.arms[name], count)

    def observe(self, name: str, gain: float, cost: float) -> None:
        if not math.isfinite(gain) or not math.isfinite(cost) or cost < 0:
            raise ValueError("expected finite gain and finite nonnegative measured cost")
        arm = self.arms[name]
        if gain >= 0.0:
            arm.gain += gain
        else:
            arm.loss += -gain
            arm.regressions += 1
        arm.cost += cost
