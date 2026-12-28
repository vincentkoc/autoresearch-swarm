"""Attempt-scoped HTTP writes for configured campaign workers."""

from __future__ import annotations

import hashlib
import hmac
import math
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator

from research_swarm.swarm.backends.local import MAX_FEEDBACK_BYTES, _validate_feedback_dict
from research_swarm.swarm.files import CampaignFiles
from research_swarm.swarm.interfaces import (
    Attempt,
    CampaignSpec,
    Candidate,
    FailureClass,
    Outcome,
    Result,
)
from research_swarm.swarm.operators.config import arm_token_prices
from research_swarm.swarm.remote_proposals import ProposalStore
from research_swarm.swarm.resources import CostMeter, _price
from research_swarm.swarm.worker import HEARTBEAT_SECONDS, LOST_AFTER_SECONDS

MAX_ARTIFACT_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class WorkerGrant:
    campaign_id: str
    worker_id: str | None = None
    token: str = ""
    # Attempts this grant holds are requeued after this long without a heartbeat.
    # It defaults to the resident worker's own loss timeout so the two cannot drift.
    lost_after_seconds: float = LOST_AFTER_SECONDS

    def __post_init__(self) -> None:
        if not HEARTBEAT_SECONDS < self.lost_after_seconds < math.inf:
            raise ValueError(
                f"worker lost_after_seconds must exceed the {HEARTBEAT_SECONDS:g}s heartbeat"
            )


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    status: Outcome
    metrics: dict[str, FiniteFloat] = Field(default_factory=dict)
    error: str | None = None
    logs: tuple[str, ...] = ()
    input_tokens: int = Field(default=0, ge=0, strict=True)
    output_tokens: int = Field(default=0, ge=0, strict=True)
    peak_vram_mib: float | None = Field(default=None, ge=0)
    failure_class: FailureClass | None = None
    elapsed_seconds: FiniteFloat | None = Field(default=None, ge=0)
    feedback: dict[str, Any] = Field(default_factory=dict)

    @field_validator("feedback")
    @classmethod
    def _check_feedback(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _validate_feedback_dict(value, max_bytes=MAX_FEEDBACK_BYTES)


def _grant_allows(grant: WorkerGrant, campaign_id: str, worker_id: str) -> bool:
    if campaign_id != grant.campaign_id or not worker_id or not worker_id.strip():
        return False
    return grant.worker_id in (None, "*") or worker_id == grant.worker_id


def _attempt_token(grant: WorkerGrant, worker_id: str, attempt_id: str) -> str:
    message = f"{grant.campaign_id}\0{worker_id}\0{attempt_id}".encode()
    return hmac.digest(grant.token.encode(), message, "sha256").hex()


class AttemptLedger:
    """Attempt-scoped worker operations over one campaign database.

    Shared by the standalone worker routes and shared service mode so both apply
    the same claim fencing, cost metering, report validation and upload limits.
    """

    def __init__(self, database: Path) -> None:
        self.files = CampaignFiles(database)
        self.store = self.files.store
        self.meter = CostMeter()
        self._specs: dict[str, CampaignSpec] = {}

    def proposal_store(self) -> ProposalStore:
        if not isinstance(self.store, ProposalStore):
            raise HTTPException(501, "This campaign store cannot record remote proposals")
        return self.store

    def spec(self, campaign_id: str) -> CampaignSpec:
        spec = self._specs.get(campaign_id)
        if spec is None:
            spec = self._specs[campaign_id] = self.store.campaign_spec(campaign_id)
        return spec

    def claim(self, campaign_id: str, worker_id: str) -> Attempt | None:
        spec = self.spec(campaign_id)
        return self.store.claim(
            campaign_id, worker_id, reserve_cost=lambda trial: self.meter.estimate(spec, trial)
        )

    def current(
        self, campaign_id: str, worker_id: str, attempt_id: str
    ) -> tuple[Attempt, Result | None]:
        with self.store.worker_attempt(campaign_id, worker_id, attempt_id) as state:
            if state is None:
                raise HTTPException(410, "Attempt is no longer assigned to this worker")
            return state

    def _charge(
        self, campaign_id: str, attempt: Attempt, input_tokens: int = 0, output_tokens: int = 0
    ) -> float:
        elapsed = max(0.0, time.time() - attempt.started_at)
        return self.meter.charge(
            self.spec(campaign_id), attempt, elapsed, input_tokens, output_tokens
        )

    def started(self, campaign_id: str, worker_id: str, attempt_id: str) -> None:
        self.current(campaign_id, worker_id, attempt_id)
        self.store.workload_started(attempt_id)

    def heartbeat(self, campaign_id: str, worker_id: str, attempt_id: str) -> bool:
        attempt, _ = self.current(campaign_id, worker_id, attempt_id)
        # The remote worker's lease interval is not negotiated by this protocol.
        return self.store.heartbeat(attempt_id, cost=self._charge(campaign_id, attempt), force=True)

    def _observed(self, campaign_id: str, attempt: Attempt, body: Observation) -> Result:
        if body.status == "ok" and self.spec(campaign_id).metric not in body.metrics:
            raise HTTPException(422, "Successful result requires the campaign metric")
        if body.status == "ok" and body.failure_class is not None:
            raise HTTPException(422, "Successful result cannot have a failure class")
        return Result(attempt=attempt, **body.model_dump())

    @staticmethod
    def _expired(previous: Result | None) -> HTTPException:
        if (
            previous is not None
            and previous.status == "lost"
            and previous.error == "Heartbeat expired"
        ):
            return HTTPException(410, "Attempt expired")
        return HTTPException(409, "Terminal observation differs")

    def report_remote(
        self,
        campaign_id: str,
        worker_id: str,
        attempt_id: str,
        body: Observation,
        *,
        candidate: Candidate | None = None,
        proposer_usage: tuple[int, int, int] = (0, 0, 0),
    ) -> bool:
        """Record a pull worker's observation with any proposal it produced.

        True records a new result. A replay of the stored observation returns False.
        """
        attempt, previous = self.current(campaign_id, worker_id, attempt_id)
        result = self._observed(campaign_id, attempt, body)
        if previous is None:
            spec = self.spec(campaign_id)
            requests, input_tokens, output_tokens = proposer_usage
            # The worker reports only token counts; the service prices them, at the
            # arm's model rates when its entry sets any, so cost never comes from a worker.
            prices = (
                arm_token_prices(spec, attempt.trial.candidate.operator)
                if input_tokens or output_tokens
                else None
            )
            charge = (
                _price(spec, 0.0, input_tokens, output_tokens)
                if prices is None
                else (prices[0] * input_tokens + prices[1] * output_tokens) / 1_000_000
            )
            usage = (requests, input_tokens, output_tokens, charge)
            cost = self._charge(campaign_id, attempt, body.input_tokens, body.output_tokens)
            stored = self.proposal_store().report_remote(
                replace(result, cost=cost), candidate=candidate, proposer_usage=usage
            )
            if stored is not None:
                return True
            _, previous = self.current(campaign_id, worker_id, attempt_id)

        def fields(item: Result) -> dict[str, Any]:
            data = asdict(item)
            del data["attempt"], data["cost"]
            return data

        if (
            previous is not None
            and fields(previous) == fields(result)
            and (
                candidate is None
                or previous.attempt.trial.candidate == replace(candidate, seed=None, fidelity=None)
            )
        ):
            return False
        raise self._expired(previous)

    def report(self, campaign_id: str, worker_id: str, attempt_id: str, body: Observation) -> bool:
        attempt, previous = self.current(campaign_id, worker_id, attempt_id)
        result = self._observed(campaign_id, attempt, body)
        if previous is None:
            cost = self._charge(campaign_id, attempt, body.input_tokens, body.output_tokens)
            if self.store.report(replace(result, cost=cost)):
                return True
            _, previous = self.current(campaign_id, worker_id, attempt_id)
        if previous is not None and replace(previous, cost=0.0) == result:
            return False
        raise self._expired(previous)

    async def artifact(
        self,
        campaign_id: str,
        worker_id: str,
        attempt_id: str,
        request: Request,
        content_sha256: str,
    ) -> dict[str, Any]:
        if self.current(campaign_id, worker_id, attempt_id)[1] is not None:
            raise HTTPException(409, "Attempt is no longer running")
        with NamedTemporaryFile() as staged:
            digest = hashlib.sha256()
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_ARTIFACT_BYTES:
                    raise HTTPException(413, "Artifact exceeds upload limit")
                digest.update(chunk)
                staged.write(chunk)
            if digest.hexdigest() != content_sha256:
                raise HTTPException(422, "Content digest differs")
            staged.flush()
            # A claim can expire while the client is streaming. Fence the final publication.
            with self.store.worker_attempt(campaign_id, worker_id, attempt_id, write=True) as state:
                if state is None or state[1] is not None:
                    raise HTTPException(409, "Attempt is no longer running")
                return self.files.put(Path(staged.name)).model_dump(mode="json")


def worker_router(database: Path, grant: WorkerGrant | Sequence[WorkerGrant]) -> APIRouter:
    grants = (grant,) if isinstance(grant, WorkerGrant) else tuple(grant)
    if not grants:
        raise ValueError("Configure at least one worker grant")
    seen_tokens: set[str] = set()
    for item in grants:
        if (
            not item.campaign_id
            or (item.worker_id is not None and not item.worker_id.strip())
            or not item.token
            or not item.token.isascii()
            or any(c.isspace() for c in item.token)
        ):
            raise ValueError("Configure a worker identity and an ASCII bearer without whitespace")
        if item.token in seen_tokens:
            raise ValueError("Worker bearer tokens must be distinct")
        seen_tokens.add(item.token)
    ledger = AttemptLedger(database)
    store = ledger.store
    for item in grants:
        ledger.spec(item.campaign_id)
    router = APIRouter(prefix="/v1/worker")

    def bearer(request: Request) -> str:
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not presented:
            raise HTTPException(
                401, "Worker bearer required", headers={"WWW-Authenticate": "Bearer"}
            )
        return presented

    def authorize_grant(request: Request, response: Response) -> None:
        presented = bearer(request).encode()
        matched: WorkerGrant | None = None
        for item in grants:
            if hmac.compare_digest(presented, item.token.encode()):
                matched = item
        if matched is None:
            raise HTTPException(
                401, "Worker bearer required", headers={"WWW-Authenticate": "Bearer"}
            )
        request.state.worker_grant = matched
        response.headers["Cache-Control"] = "no-store"

    def authorize_attempt(request: Request, response: Response) -> None:
        attempt_id = request.path_params.get("attempt_id")
        presented = bearer(request).encode()
        owner = store.attempt_owner(attempt_id) if isinstance(attempt_id, str) else None
        if owner is None or not isinstance(attempt_id, str):
            raise HTTPException(
                401, "Worker bearer required", headers={"WWW-Authenticate": "Bearer"}
            )
        campaign_id, worker_id = owner
        matched: WorkerGrant | None = None
        for item in grants:
            if _grant_allows(item, campaign_id, worker_id):
                expected = _attempt_token(item, worker_id, attempt_id).encode()
                if hmac.compare_digest(presented, expected):
                    matched = item
        if matched is None:
            raise HTTPException(
                401, "Worker bearer required", headers={"WWW-Authenticate": "Bearer"}
            )
        request.state.worker_auth = (matched, worker_id)
        response.headers["Cache-Control"] = "no-store"

    grant_secured = [Depends(authorize_grant)]
    attempt_secured = [Depends(authorize_attempt)]

    def grant_for(request: Request) -> WorkerGrant:
        grant_item: WorkerGrant = request.state.worker_grant
        return grant_item

    def attempt_auth_for(request: Request) -> tuple[str, str]:
        grant_item, worker_id = request.state.worker_auth
        return grant_item.campaign_id, worker_id

    @router.post("/requeue", dependencies=grant_secured)
    def requeue(request: Request) -> int:
        grant_item = grant_for(request)
        return store.requeue_expired(
            grant_item.campaign_id, time.time() - grant_item.lost_after_seconds
        )

    @router.post("/claim", dependencies=grant_secured)
    def claim(campaign_id: str, worker_id: str, request: Request) -> dict[str, Any] | None:
        grant_item = grant_for(request)
        if not _grant_allows(grant_item, campaign_id, worker_id):
            raise HTTPException(403, "Worker grant does not cover this campaign and identity")
        attempt = ledger.claim(grant_item.campaign_id, worker_id)
        if attempt is None:
            return None
        return {
            "attempt": asdict(attempt),
            "token": _attempt_token(grant_item, worker_id, attempt.attempt_id),
            "attempt_telemetry": True,
            "execution_timing": True,
        }

    @router.post("/{attempt_id}/started", dependencies=attempt_secured)
    def started(attempt_id: str, request: Request) -> None:
        ledger.started(*attempt_auth_for(request), attempt_id)

    @router.post("/{attempt_id}/heartbeat", dependencies=attempt_secured)
    def heartbeat(attempt_id: str, request: Request) -> bool:
        return ledger.heartbeat(*attempt_auth_for(request), attempt_id)

    @router.post("/{attempt_id}/report", dependencies=attempt_secured)
    def report(attempt_id: str, body: Observation, request: Request) -> bool:
        return ledger.report(*attempt_auth_for(request), attempt_id, body)

    @router.put("/{attempt_id}/artifact", dependencies=attempt_secured)
    async def artifact(
        attempt_id: str,
        request: Request,
        content_sha256: Annotated[str, Header(pattern="^[0-9a-f]{64}$")],
    ) -> dict[str, Any]:
        campaign_id, worker_id = attempt_auth_for(request)
        return await ledger.artifact(campaign_id, worker_id, attempt_id, request, content_sha256)

    return router
