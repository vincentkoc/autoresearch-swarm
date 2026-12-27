"""Bounded coordinator state and policy-filtered provenance retrieval.

Fingerprints detect structural overlap, not semantic independence or secrecy.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import candidate_key
from research_swarm.swarm.operators.novelty import Fingerprint, NoveltyFilter


class ContextPolicy(BaseModel):
    """Campaign defaults; model/operator overrides merge only explicitly set fields."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    blind: bool = True
    own_history: bool = False
    shared_history: bool = False
    coordination: bool = True
    retrieval_k: int = Field(default=5, ge=0, le=32)
    retrieval_scan: int = Field(default=256, ge=1, le=4096)
    retrieval_chars: int = Field(default=8000, ge=256, le=65536)
    reservation_seconds: float = Field(default=60.0, gt=0, le=3600, allow_inf_nan=False)
    reservation_capacity: int = Field(default=1024, ge=1, le=65536)
    similarity_threshold: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)

    def overlay(self, override: ContextPolicy | None) -> ContextPolicy:
        return ContextPolicy.model_validate(
            {
                **self.model_dump(),
                **(override.model_dump(exclude_unset=True) if override is not None else {}),
            }
        )


LeaseOwner = str | tuple[str, int, float]


@dataclass(frozen=True)
class Reservation:
    owner: LeaseOwner
    key: str
    fingerprint: Fingerprint
    expires: float


class ReservationBook:
    """Process-local atomic lease admission. No waits, retries or peer hints.

    The durable queue remains the authority for accepted work. Leases are not
    checkpointed: restart rebuilds pending work through restore_trials.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._leases: dict[str, Reservation] = {}
        self._fingerprinter = NoveltyFilter()

    def _expire(self, now: float) -> None:
        self._leases = {k: v for k, v in self._leases.items() if v.expires > now}

    def reserve(
        self, candidate: Candidate, policy: ContextPolicy, *, owner: LeaseOwner | None = None
    ) -> bool:
        key = candidate_key(candidate)
        fp = self._fingerprinter.fingerprint(candidate)
        with self._lock:
            now = self.clock()
            self._expire(now)
            if key in self._leases or len(self._leases) >= policy.reservation_capacity:
                return False
            for lease in self._leases.values():
                threshold = policy.similarity_threshold
                if threshold is not None:
                    union = fp | lease.fingerprint
                    similarity = len(fp & lease.fingerprint) / len(union) if union else 1.0
                    if similarity >= threshold:
                        return False
            self._leases[key] = Reservation(
                candidate.candidate_id if owner is None else owner,
                key,
                fp,
                now + policy.reservation_seconds,
            )
            return True

    def release(self, candidate: Candidate, *, owner: LeaseOwner | None = None) -> None:
        with self._lock:
            key = candidate_key(candidate)
            lease = self._leases.get(key)
            expected = candidate.candidate_id if owner is None else owner
            if lease is not None and lease.owner == expected:
                del self._leases[key]

    def __len__(self) -> int:
        with self._lock:
            self._expire(self.clock())
            return len(self._leases)


def retrieve(
    spec: CampaignSpec,
    archive: Sequence[Result],
    *,
    arm: str,
    owners: Mapping[str, str],
    policy: ContextPolicy,
    excluded: set[str],
) -> list[dict[str, Any]]:
    """Rank local lineage citations, not scientific impact. Filter before scoring.

    Only caller-supplied search observations are accepted. Feedback, other
    metrics, errors, logs and rationale are deliberately absent. The bounded
    latest window and tie break are deterministic for an ordered archive.
    """
    if not (policy.own_history or policy.shared_history) or not policy.retrieval_k:
        return []
    eligible: dict[str, Result] = {}
    for result in archive[-policy.retrieval_scan :]:
        trial = result.attempt.trial
        candidate = trial.candidate
        score = result.metrics.get(spec.metric)
        if (
            trial.campaign_id != spec.campaign_id
            or result.status != "ok"
            or candidate_key(candidate) in excluded
            or score is None
            or not math.isfinite(score)
        ):
            continue
        if not policy.shared_history and owners.get(candidate.candidate_id) != arm:
            continue
        eligible[candidate.candidate_id] = result
    citations: Counter[str] = Counter()
    for result in eligible.values():
        citations.update(set(result.attempt.trial.candidate.parents) & eligible.keys())
    ranked = sorted(eligible, key=lambda cid: (-citations[cid], cid))
    output: list[dict[str, Any]] = []
    remaining = policy.retrieval_chars
    for cid in ranked:
        result = eligible[cid]
        candidate = result.attempt.trial.candidate
        row = {
            "source_candidate_id": cid,
            "lineage_citations": citations[cid],
            "parents": [p for p in candidate.parents if p in eligible],
            "metric": spec.metric,
            "score": result.metrics[spec.metric],
            "params": candidate.params,
            "text": candidate.text,
            "diff": candidate.diff,
        }
        size = len(json.dumps(row, sort_keys=True))
        if size > remaining:
            continue
        output.append(row)
        remaining -= size
        if len(output) == policy.retrieval_k:
            break
    return output
