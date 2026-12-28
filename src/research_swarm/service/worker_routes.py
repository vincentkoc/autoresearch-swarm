"""Pull-worker HTTP routes for remote runner profiles in shared service mode.

Enrolled workers connect out to the service. A project worker bearer claims one
queued trial from a running campaign of a remote runner. The claim returns an
attempt token, signed with a private service key and bound to
``(project, campaign, worker, attempt)``, which authorizes only that attempt's
start, heartbeat, report and artifact upload. It is issued even when
``require_auth`` is off, so one worker cannot report another worker's attempt.

A claim is one of two kinds. ``evaluate`` runs a stored candidate (seeds,
submitted candidates, replicates, retries). ``propose`` hands over a proposal
ticket's bounded context; the worker runs the arm's operator with its own
provider credentials, evaluates the result and reports candidate, observation
and proposer usage together. The service never receives or stores model keys,
and serves no workspace: workers export the pinned commit from their own clone.
"""

from __future__ import annotations

import hmac
import json
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from research_swarm.api.worker import AttemptLedger, Observation
from research_swarm.service.config import (
    REMOTE_EXECUTION_OPTION,
    ProjectProfile,
    ServiceConfig,
    TokenVerifier,
    WorkerEnrollment,
    validate_campaign_id,
    validate_identifier,
    validate_worker_labels,
)
from research_swarm.service.proposals import (
    ProposalRejected,
    ProposedCandidate,
    ProposerUsage,
    materialize,
    proposal_context,
)
from research_swarm.service.registry import RegistryNotFound, ServiceRegistry
from research_swarm.service.remote import attempt_token, remote_lease_seconds
from research_swarm.service.staging import git_commit_tree
from research_swarm.swarm.interfaces import CampaignSpec, Candidate
from research_swarm.swarm.remote_proposals import is_proposal_ticket


class WorkerClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str
    runner_id: str
    labels: tuple[str, ...] = Field(default=())

    @field_validator("worker_id")
    @classmethod
    def _valid_worker_id(cls, value: str) -> str:
        return validate_identifier(value, "worker_id")

    @field_validator("runner_id")
    @classmethod
    def _valid_runner_id(cls, value: str) -> str:
        return validate_identifier(value, "runner_id")

    @field_validator("labels", mode="before")
    @classmethod
    def _valid_labels(cls, value: Any) -> tuple[str, ...]:
        return validate_worker_labels(value)


class RemoteReport(BaseModel):
    """A pull worker's terminal report. candidate is required for a proposal claim."""

    model_config = ConfigDict(extra="forbid")

    observation: Observation
    candidate: ProposedCandidate | None = None
    proposer_usage: ProposerUsage = Field(default_factory=ProposerUsage)


def _execution_view(spec: CampaignSpec, env_allowlist: tuple[str, ...]) -> dict[str, Any]:
    """The worker-side subset of a campaign: no search state, host paths or secrets."""
    backend = spec.options.get("backend", {})
    return {
        "command": list(spec.command),
        "resource": spec.resource,
        "metric": spec.metric,
        "direction": spec.direction,
        "metric_regex": spec.metric_regex,
        "apply_diff": spec.apply_diff
        or (isinstance(backend, dict) and backend.get("apply_diff") is True),
        "trial_timeout_seconds": spec.trial_timeout_seconds,
        "env_allowlist": list(env_allowlist),
    }


def service_worker_router(
    config: ServiceConfig,
    registry: ServiceRegistry,
    verifier: TokenVerifier,
    attempt_key: bytes,
) -> APIRouter:
    router = APIRouter()
    ledgers: dict[Path, AttemptLedger] = {}
    ledgers_lock = threading.Lock()
    trees: dict[tuple[str, str], str] = {}

    def commit_tree(project: ProjectProfile, commit: str) -> str:
        key = (project.project_id, commit)
        if key not in trees:
            trees[key] = git_commit_tree(project.workspace, commit)
        return trees[key]

    def ledger_for(record: dict[str, Any]) -> AttemptLedger:
        path = Path(record["campaign_db"])
        with ledgers_lock:
            ledger = ledgers.get(path)
            if ledger is None:
                ledger = ledgers[path] = AttemptLedger(path)
            return ledger

    def unauthorized() -> HTTPException:
        return HTTPException(401, "Worker bearer required", headers={"WWW-Authenticate": "Bearer"})

    def presented_bearer(authorization: str | None) -> str | None:
        scheme, _, presented = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not presented:
            return None
        return presented

    def project_or_404(project_id: str) -> ProjectProfile:
        project = config.projects.get(project_id)
        if project is None:
            raise HTTPException(404, f"Unknown project {project_id!r}")
        return project

    def authorize_enrollment(
        request: Request,
        project_id: str,
        response: Response,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        response.headers["Cache-Control"] = "no-store"
        presented = presented_bearer(authorization)
        enrollment: WorkerEnrollment | None = None
        if presented is not None and project_id in config.projects:
            enrollment = verifier.authenticate_worker(project_id, presented)
        if config.require_auth and enrollment is None:
            raise unauthorized()
        request.state.project = project_or_404(project_id)
        request.state.enrollment = enrollment

    def authorize_attempt(
        request: Request,
        project_id: str,
        campaign_id: str,
        attempt_id: str,
        response: Response,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        response.headers["Cache-Control"] = "no-store"
        presented = presented_bearer(authorization)
        if presented is None or project_id not in config.projects:
            raise unauthorized()
        try:
            validate_campaign_id(campaign_id)
            record = registry.get(project_id, campaign_id)
        except (ValueError, RegistryNotFound) as error:
            raise unauthorized() from error
        runner = config.runners.get(str(record["runner_id"]))
        if runner is None or runner.execution != "remote":
            raise unauthorized()
        ledger = ledger_for(record)
        owner = ledger.store.attempt_owner(attempt_id)
        if owner is None or owner[0] != campaign_id:
            raise unauthorized()
        worker_id = owner[1]
        expected = attempt_token(attempt_key, project_id, campaign_id, worker_id, attempt_id)
        if not hmac.compare_digest(presented.encode(), expected.encode()):
            raise unauthorized()
        request.state.attempt = (record, ledger, worker_id)

    enrolled = [Depends(authorize_enrollment)]
    attempt_scoped = [Depends(authorize_attempt)]

    def attempt_for(request: Request) -> tuple[dict[str, Any], AttemptLedger, str]:
        state: tuple[dict[str, Any], AttemptLedger, str] = request.state.attempt
        return state

    @router.post("/v1/projects/{project_id}/workers/claim", dependencies=enrolled)
    def claim(project_id: str, body: WorkerClaim, request: Request) -> dict[str, Any] | None:
        project: ProjectProfile = request.state.project
        enrollment: WorkerEnrollment | None = request.state.enrollment
        if enrollment is not None:
            if enrollment.worker_id not in ("*", body.worker_id):
                raise HTTPException(403, "Worker bearer does not cover this worker_id")
            if enrollment.labels is not None and not set(body.labels) <= set(enrollment.labels):
                raise HTTPException(403, "Worker labels exceed this enrollment")
        runner = config.runners.get(body.runner_id)
        if (
            runner is None
            or body.runner_id not in project.allowed_runners
            or runner.execution != "remote"
        ):
            raise HTTPException(404, f"Unknown remote runner {body.runner_id!r} for this project")
        missing = sorted(set(runner.worker_labels) - set(body.labels))
        if missing:
            raise HTTPException(403, f"Worker lacks required labels: {', '.join(missing)}")
        for record in registry.dispatchable(project.project_id, body.runner_id):
            campaign_id = str(record["campaign_id"])
            ledger = ledger_for(record)
            spec = ledger.spec(campaign_id)
            if REMOTE_EXECUTION_OPTION not in spec.options:
                continue
            attempt = ledger.claim(campaign_id, body.worker_id)
            if attempt is None:
                continue
            provenance = json.loads(record["provenance_json"])
            revision = str(provenance["resolved_revision"])
            proposal = None
            try:
                tree = commit_tree(project, revision)
                if is_proposal_ticket(attempt.trial.candidate):
                    proposal = proposal_context(
                        spec,
                        ledger.proposal_store(),
                        attempt.trial.candidate,
                        Path(record["staged_dir"]),
                    )
            except (OSError, ValueError) as error:
                # Fail the attempt visibly instead of leaving it to expire.
                ledger.report_remote(
                    campaign_id,
                    body.worker_id,
                    attempt.attempt_id,
                    Observation(
                        status="failed",
                        error=f"service could not prepare the claim: {error}",
                        failure_class="remote_dispatch",
                    ),
                )
                continue
            return {
                "project_id": project.project_id,
                "campaign_id": campaign_id,
                "runner_id": body.runner_id,
                "kind": "evaluate" if proposal is None else "propose",
                "attempt": asdict(attempt),
                "token": attempt_token(
                    attempt_key,
                    project.project_id,
                    campaign_id,
                    body.worker_id,
                    attempt.attempt_id,
                ),
                "lease_seconds": remote_lease_seconds(spec),
                "execution": _execution_view(spec, runner.env_allowlist),
                "workspace": {
                    "revision": revision,
                    "tree": tree,
                    "manifest_digest": provenance["manifest_digest"],
                    "file_count": provenance["file_count"],
                    "total_bytes": provenance["total_bytes"],
                },
                "proposal": proposal,
            }
        return None

    prefix = "/v1/projects/{project_id}/campaigns/{campaign_id}/attempts/{attempt_id}"

    @router.post(prefix + "/started", dependencies=attempt_scoped)
    def started(project_id: str, campaign_id: str, attempt_id: str, request: Request) -> None:
        _, ledger, worker_id = attempt_for(request)
        ledger.started(campaign_id, worker_id, attempt_id)

    @router.post(prefix + "/heartbeat", dependencies=attempt_scoped)
    def heartbeat(project_id: str, campaign_id: str, attempt_id: str, request: Request) -> bool:
        _, ledger, worker_id = attempt_for(request)
        record = registry.get(project_id, campaign_id)
        if record["desired_state"] != "running":
            # Paused or cancelled: stop the worker. The unreported attempt expires and
            # is requeued under the same trial ID if the campaign resumes.
            ledger.current(campaign_id, worker_id, attempt_id)
            return False
        return ledger.heartbeat(campaign_id, worker_id, attempt_id)

    @router.post(prefix + "/report", dependencies=attempt_scoped)
    def report(
        project_id: str, campaign_id: str, attempt_id: str, body: RemoteReport, request: Request
    ) -> bool:
        record, ledger, worker_id = attempt_for(request)
        attempt, previous = ledger.current(campaign_id, worker_id, attempt_id)
        ticket = attempt.trial.candidate
        candidate = None
        if body.candidate is not None and previous is None:
            provenance = json.loads(record["provenance_json"])
            try:
                candidate = materialize(
                    ledger.spec(campaign_id),
                    ledger.proposal_store(),
                    ticket,
                    body.candidate,
                    Path(record["staged_dir"]),
                    str(provenance["resolved_revision"]),
                )
            except ProposalRejected as error:
                raise HTTPException(422, str(error)) from error
        elif body.candidate is not None:
            # A replay after delivery: compare the reported recipe with the stored one.
            proposed = body.candidate
            candidate = Candidate(
                candidate_id=ticket.candidate_id,
                operator=ticket.operator,
                parents=proposed.parents,
                family=proposed.family,
                params=proposed.params,
                text=proposed.text,
                diff=proposed.diff,
                source_revision=proposed.source_revision,
            )
        elif body.observation.status == "ok" and is_proposal_ticket(ticket):
            raise HTTPException(422, "A successful proposal report requires its candidate")
        usage = body.proposer_usage
        try:
            return ledger.report_remote(
                campaign_id,
                worker_id,
                attempt_id,
                body.observation,
                candidate=candidate,
                proposer_usage=(usage.requests, usage.input_tokens, usage.output_tokens),
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @router.put(prefix + "/artifact", dependencies=attempt_scoped)
    async def artifact(
        project_id: str,
        campaign_id: str,
        attempt_id: str,
        request: Request,
        content_sha256: Annotated[str, Header(pattern="^[0-9a-f]{64}$")],
    ) -> dict[str, Any]:
        _, ledger, worker_id = attempt_for(request)
        return await ledger.artifact(campaign_id, worker_id, attempt_id, request, content_sha256)

    return router
