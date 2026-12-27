"""Authenticated HTTP API and local stdio MCP tools for one campaign database."""

from __future__ import annotations

import hmac
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import HTMLResponse, JSONResponse
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictInt, field_validator

from research_swarm.api.campaign_ui import campaign_shell
from research_swarm.api.worker import WorkerGrant, worker_router
from research_swarm.swarm.interfaces import Candidate
from research_swarm.swarm.loop import _trial
from research_swarm.swarm.names import AmbiguousCandidateAlias
from research_swarm.swarm.records import MetricDefinition
from research_swarm.swarm.report import CampaignReader, capture
from research_swarm.swarm.report.view import render_report_html
from research_swarm.swarm.spec import validate_seed
from research_swarm.swarm.store import SearchWorkLimit
from research_swarm.swarm.store_backend import open_store


class CandidateSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    candidate_id: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    parents: tuple[str, ...] = ()
    operator: str = "agent"
    family: str = "default"
    text: str | None = None
    diff: str | None = None
    source_revision: str | None = None
    seed: StrictInt | None = None
    fidelity: FiniteFloat | None = None

    @field_validator("candidate_id")
    @classmethod
    def _nonblank_candidate_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("candidate_id must not be blank")
        return value


def submit_candidate(
    database: str | Path,
    campaign_id: str,
    submission: CandidateSubmission | Mapping[str, Any],
) -> dict[str, Any]:
    parsed = (
        submission
        if isinstance(submission, CandidateSubmission)
        else CandidateSubmission.model_validate(submission)
    )
    validate_seed(parsed.seed)
    if parsed.fidelity is not None and (not math.isfinite(parsed.fidelity) or parsed.fidelity <= 0):
        raise ValueError("Fidelity must be positive and finite")
    store = open_store(database)
    spec = store.campaign_spec(campaign_id)
    candidate = Candidate(
        candidate_id=parsed.candidate_id,
        params=dict(parsed.params),
        parents=parsed.parents,
        operator=parsed.operator,
        family=parsed.family,
        text=parsed.text,
        diff=parsed.diff,
        source_revision=parsed.source_revision,
        seed=parsed.seed,
        fidelity=parsed.fidelity,
    )
    trial = _trial(spec, candidate)
    accepted = store.submit(trial)
    return {
        "campaign_id": campaign_id,
        "trial_id": trial.trial_id,
        "candidate_id": candidate.candidate_id,
        "accepted": accepted,
    }


def campaign_app(
    reader: CampaignReader,
    token: str,
    *,
    worker: WorkerGrant | None = None,
    workers: Sequence[WorkerGrant] = (),
) -> FastAPI:
    if not token or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("Choose a nonempty ASCII bearer token without whitespace")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def authorize(
        response: Response, authorization: Annotated[str | None, Header()] = None
    ) -> None:
        presented = (authorization or "").partition(" ")
        if presented[0].lower() != "bearer" or not hmac.compare_digest(
            presented[2].encode(), token.encode()
        ):
            raise HTTPException(
                401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"}
            )

        response.headers["Cache-Control"] = "no-store"

    protected = [Depends(authorize)]

    @app.exception_handler(SearchWorkLimit)
    async def search_work_limit(request: Any, error: SearchWorkLimit) -> JSONResponse:
        return JSONResponse(
            {"detail": str(error)}, status_code=409, headers={"Cache-Control": "no-store"}
        )

    @app.exception_handler(ValueError)
    async def invalid_request(request: Any, error: ValueError) -> JSONResponse:
        message = str(error)
        if isinstance(error, AmbiguousCandidateAlias):
            return JSONResponse(
                {"detail": message, "choices": error.choices},
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        if message.startswith(("Unknown campaign ", "Unknown candidate ")):
            status = 404
        elif message == "Trial budget exhausted" or message.startswith("Conflicting "):
            status = 409
        else:
            status = 400
        return JSONResponse(
            {"detail": message}, status_code=status, headers={"Cache-Control": "no-store"}
        )

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/", response_class=HTMLResponse)
    def home() -> HTMLResponse:
        return HTMLResponse(campaign_shell(), headers={"Cache-Control": "no-store"})

    @app.get("/v1/campaigns", dependencies=protected)
    def campaigns(
        cursor: str | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 100
    ) -> dict[str, Any]:
        return reader.campaigns(cursor, limit)

    @app.get("/v1/campaigns/{campaign_id:path}/snapshot", dependencies=protected)
    def snapshot(campaign_id: str) -> dict[str, Any]:
        return reader.snapshot(campaign_id)

    @app.get(
        "/v1/campaigns/{campaign_id:path}/view", dependencies=protected, response_class=HTMLResponse
    )
    def view(
        campaign_id: str,
        comparison_digest: str | None = None,
        embed: bool = False,
        focus_candidate: Annotated[str | None, Query(max_length=200)] = None,
    ) -> HTMLResponse:
        result = capture(reader.database, campaign_id, focus_candidate=focus_candidate)
        if comparison_digest is None and len(result["observed_cohorts"]) > 1:
            raise ValueError("Select a comparison_digest from the campaign snapshot")
        cohort = result["comparison_digest"] if comparison_digest is None else comparison_digest
        if not any(item["comparison_digest"] == cohort for item in result["observed_cohorts"]):
            raise ValueError("Unknown campaign comparison cohort")
        metric = MetricDefinition.model_validate(result["research"]["objective"]["primary_metric"])
        return HTMLResponse(
            render_report_html(
                [result],
                comparison_digest=cohort,
                metric=metric,
                title=campaign_id,
                embedded=embed,
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/v1/campaigns/{campaign_id:path}/budget", dependencies=protected)
    def budget(campaign_id: str) -> dict[str, Any]:
        return reader.budget(campaign_id)

    @app.get("/v1/campaigns/{campaign_id:path}/trials", dependencies=protected)
    def trials(
        campaign_id: str,
        cursor: str | None = None,
        limit: Annotated[int | None, Query(ge=1, le=100)] = None,
        q: Annotated[str, Query(max_length=200)] = "",
        status: Annotated[str, Query(max_length=32)] = "",
        fidelity: float | None = None,
    ) -> dict[str, Any]:
        return reader.trials(campaign_id, cursor, limit, q, status, fidelity)

    @app.get("/v1/campaigns/{campaign_id:path}/candidate", dependencies=protected)
    def candidate(
        campaign_id: str, identifier: Annotated[str, Query(min_length=1)]
    ) -> dict[str, Any]:
        return reader.candidate(campaign_id, identifier)

    @app.post("/v1/campaigns/{campaign_id:path}/candidates", dependencies=protected)
    def candidates(campaign_id: str, body: CandidateSubmission) -> dict[str, Any]:
        return submit_candidate(reader.database, campaign_id, body)

    @app.get("/v1/events", dependencies=protected)
    def events(after: int = 0, limit: int = 100, campaign_id: str | None = None) -> dict[str, Any]:
        return reader.events(after, limit, campaign_id)

    grants: list[WorkerGrant] = []
    if worker is not None:
        grants.append(worker)
    grants.extend(workers)
    if grants:
        if any(grant.token == token for grant in grants):
            raise ValueError("Read and worker bearers must be distinct")
        app.include_router(worker_router(reader.database, grants))
    return app


def campaign_tools(reader: CampaignReader) -> MCPServer:
    server = MCPServer("research-campaign")
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    server.tool(name="research_campaigns", annotations=read)(reader.campaigns)
    server.tool(name="research_campaign_snapshot", annotations=read)(reader.snapshot)
    server.tool(name="research_budget", annotations=read)(reader.budget)
    server.tool(name="research_events", annotations=read)(reader.events)
    server.tool(name="research_trials", annotations=read)(reader.trials)

    def research_submit_candidate(
        campaign_id: str,
        candidate_id: str,
        params: dict[str, Any] | None = None,
        parents: list[str] | None = None,
        operator: str = "agent",
        family: str = "default",
        text: str | None = None,
        diff: str | None = None,
        source_revision: str | None = None,
        seed: int | None = None,
        fidelity: float | None = None,
    ) -> dict[str, Any]:
        submission = CandidateSubmission(
            candidate_id=candidate_id,
            params={} if params is None else params,
            parents=() if parents is None else tuple(parents),
            operator=operator,
            family=family,
            text=text,
            diff=diff,
            source_revision=source_revision,
            seed=seed,
            fidelity=fidelity,
        )
        return submit_candidate(reader.database, campaign_id, submission)

    server.tool(name="research_submit_candidate", annotations=write)(research_submit_candidate)
    return server
