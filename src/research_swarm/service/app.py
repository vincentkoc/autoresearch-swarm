"""Opt-in multi-project FastAPI service app with strict per-project isolation."""

from __future__ import annotations

import hashlib
import math
import os
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    StrictInt,
    field_validator,
)
from starlette.concurrency import run_in_threadpool

from research_swarm.api import campaign_ui
from research_swarm.api.campaign import CandidateSubmission, submit_candidate
from research_swarm.service.artifacts import (
    build_campaign_result,
    list_campaign_artifacts,
    open_campaign_artifact,
    stream_artifact,
)
from research_swarm.service.config import (
    DEFAULT_MAX_HOURS,
    REMOTE_EXECUTION_OPTION,
    ProjectProfile,
    ServiceConfig,
    TokenVerifier,
    resolve_campaign_cap,
    validate_campaign_id,
    validate_identifier,
)
from research_swarm.service.published import inspect_upload
from research_swarm.service.registry import (
    PUBLISHED,
    RegistryConflict,
    RegistryNotFound,
    ServiceRegistry,
    public_campaign_view,
)
from research_swarm.service.remote import (
    DISPATCH_BACKEND,
    DISPATCH_WORKER,
    REMOTE_PROPOSER,
    load_attempt_key,
)
from research_swarm.service.staging import stage_campaign_workspace
from research_swarm.service.supervisor import CampaignSupervisor
from research_swarm.service.worker_routes import service_worker_router
from research_swarm.swarm.canonical import canonical_bytes
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Direction
from research_swarm.swarm.private_files import private_state_directory
from research_swarm.swarm.records import MetricDefinition
from research_swarm.swarm.report import CampaignReader, capture
from research_swarm.swarm.report.evidence import trial_evidence
from research_swarm.swarm.report.view import render_report_html
from research_swarm.swarm.spec import validate_seed
from research_swarm.swarm.store import SearchWorkLimit
from research_swarm.swarm.store_backend import open_store


class CandidateInput(BaseModel):
    """Client-supplied starting candidate (no host paths or executable commands)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    candidate_id: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    parents: tuple[str, ...] = ()
    operator: str = "seed"
    family: str = "default"
    text: str | None = None
    diff: str | None = None
    source_revision: str | None = None
    seed: StrictInt | None = None
    fidelity: FiniteFloat | None = None

    @field_validator("candidate_id")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("candidate_id must not be blank")
        return value


class CampaignExtensionRequest(BaseModel):
    """Absolute replacement ceilings. Omitted and null fields do not remove a cap."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    max_trials: int | None = Field(default=None, ge=1, le=100_000)
    max_hours: float | None = Field(default=None, gt=0)
    unlimited_trials: bool = False
    unlimited_hours: bool = False

    def changes(self) -> dict[str, int | float | None]:
        result: dict[str, int | float | None] = {}
        for key, value, unlimited in (
            ("max_trials", self.max_trials, self.unlimited_trials),
            ("max_hours", self.max_hours, self.unlimited_hours),
        ):
            if unlimited and value is not None:
                raise ValueError(f"Cannot set and remove {key} together")
            if unlimited or value is not None:
                result[key] = value
        return result


class CampaignCreateRequest(BaseModel):
    """Client request to create a campaign inside a server-registered project.

    Arbitrary commands, task directories, backend/worker/proposer imports and raw
    options are intentionally rejected (extra='forbid').
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    campaign_id: str
    runner_id: str | None = None
    revision: str | None = None
    metric: str | None = None
    direction: Direction | None = None
    candidates: tuple[CandidateInput, ...] = ()
    search_space: dict[str, list[Any]] = Field(default_factory=dict)
    wait_for_candidates: StrictBool = False
    seed: StrictInt = 0
    fidelity: FiniteFloat = Field(default=1.0, gt=0)
    max_trials: StrictInt | None = Field(default=None, ge=1)
    max_workers: StrictInt | None = Field(default=None, ge=1)
    max_attempts: StrictInt | None = Field(default=None, ge=1)
    max_hours: FiniteFloat | None = Field(default=None, gt=0)
    # Keep the legacy idempotency digest when neither opt-in is requested.
    unlimited_trials: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    unlimited_hours: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    max_cost: FiniteFloat | None = Field(default=None, ge=0)
    trial_timeout_seconds: FiniteFloat | None = Field(default=None, gt=0)
    top_k: StrictInt = Field(default=1, ge=1, le=100)
    min_replicates: StrictInt = Field(default=1, ge=1, le=100)
    min_delta: FiniteFloat = Field(default=0.0, ge=0)
    target: FiniteFloat | None = None
    start: StrictBool = False
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("campaign_id")
    @classmethod
    def _valid_campaign_id(cls, value: str) -> str:
        return validate_campaign_id(value)

    @field_validator("runner_id")
    @classmethod
    def _valid_runner_id(cls, value: str | None) -> str | None:
        return None if value is None else validate_identifier(value, "runner_id")

    @field_validator("idempotency_key")
    @classmethod
    def _valid_idempotency_key(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(ord(c) < 32 for c in value)):
            raise ValueError("Invalid idempotency_key")
        return value


def _build_campaign_spec(
    project: ProjectProfile,
    body: CampaignCreateRequest,
    *,
    config: ServiceConfig,
    workspace_dir: Path,
    resolved_revision: str,
) -> tuple[CampaignSpec, str]:
    runner = config.resolve_runner(project, body.runner_id)
    metric = body.metric if body.metric is not None else project.default_metric
    direction = body.direction if body.direction is not None else project.default_direction
    if not metric or not metric.strip():
        raise ValueError("metric is required")
    if project.allowed_metrics is not None and metric not in project.allowed_metrics:
        raise ValueError(f"Metric {metric!r} is not allowed for project {project.project_id!r}")
    if direction is None:
        raise ValueError("direction ('maximize' or 'minimize') is required")

    validate_seed(body.seed)
    if not math.isfinite(body.fidelity) or body.fidelity <= 0:
        raise ValueError("fidelity must be positive and finite")

    max_trials = resolve_campaign_cap(
        "trials",
        body.max_trials,
        unlimited=body.unlimited_trials,
        default=runner.max_trials,
        limit=project.max_trials_limit,
    )
    max_workers = (
        body.max_workers
        if body.max_workers is not None
        else min(runner.max_workers, project.max_workers_limit)
    )
    max_attempts = (
        body.max_attempts
        if body.max_attempts is not None
        else min(runner.max_attempts, project.max_attempts_limit)
    )
    max_hours = resolve_campaign_cap(
        "hours",
        body.max_hours,
        unlimited=body.unlimited_hours,
        # A null runner default defers to project policy, not an implicit opt-in.
        default=runner.max_hours or project.max_hours_limit or DEFAULT_MAX_HOURS,
        limit=project.max_hours_limit,
    )
    max_cost = body.max_cost if body.max_cost is not None else runner.max_cost
    trial_timeout = (
        body.trial_timeout_seconds
        if body.trial_timeout_seconds is not None
        else min(runner.trial_timeout_seconds, project.max_trial_timeout_seconds)
    )

    if max_workers > project.max_workers_limit:
        raise ValueError(
            f"max_workers {max_workers} exceeds project limit {project.max_workers_limit}"
        )
    if max_attempts > project.max_attempts_limit:
        raise ValueError(
            f"max_attempts {max_attempts} exceeds project limit {project.max_attempts_limit}"
        )
    if project.max_cost_limit is not None:
        if max_cost is None:
            max_cost = project.max_cost_limit
        elif max_cost > project.max_cost_limit:
            raise ValueError(f"max_cost {max_cost} exceeds project limit {project.max_cost_limit}")
    if trial_timeout > project.max_trial_timeout_seconds:
        raise ValueError(
            f"trial_timeout_seconds {trial_timeout} exceeds project limit "
            f"{project.max_trial_timeout_seconds}"
        )

    if any(not values for values in body.search_space.values()):
        raise ValueError("Search space dimensions require at least one value")

    if not (
        body.candidates
        or body.search_space
        or runner.proposer
        or runner.search
        or body.wait_for_candidates
    ):
        raise ValueError(
            "Supply candidates, search_space, wait_for_candidates, "
            "or select a runner with a proposer"
        )

    candidates: list[Candidate] = []
    seen_candidates: dict[str, Candidate] = {}
    for item in body.candidates:
        validate_seed(item.seed)
        if item.fidelity is not None and (not math.isfinite(item.fidelity) or item.fidelity <= 0):
            raise ValueError("Candidate fidelity must be positive and finite")
        cand = Candidate(
            candidate_id=item.candidate_id,
            params=dict(item.params),
            parents=item.parents,
            operator=item.operator,
            family=item.family,
            text=item.text,
            diff=item.diff,
            source_revision=item.source_revision or resolved_revision,
            seed=item.seed,
            fidelity=item.fidelity,
        )
        normalized = Candidate(
            candidate_id=cand.candidate_id,
            params=cand.params,
            parents=cand.parents,
            operator=cand.operator,
            family=cand.family,
            text=cand.text,
            diff=cand.diff,
            source_revision=cand.source_revision,
        )
        if seen_candidates.setdefault(cand.candidate_id, normalized) != normalized:
            raise ValueError(f"Conflicting candidate {cand.candidate_id!r}")
        if body.search_space and cand.candidate_id.startswith("grid-"):
            raise ValueError("grid- ids are reserved when search_space is configured")
        candidates.append(cand)

    options = dict(runner.options)
    search_cfg = dict(runner.search)
    if search_cfg:
        if resolved_revision and "revision" not in search_cfg:
            search_cfg["revision"] = resolved_revision
        raw_opt_search = options.get("search")
        if raw_opt_search is None:
            options["search"] = dict(search_cfg)
        elif isinstance(raw_opt_search, dict):
            merged_search = {**search_cfg, **raw_opt_search}
            if resolved_revision and "revision" not in merged_search:
                merged_search["revision"] = resolved_revision
            options["search"] = merged_search
        else:
            raise ValueError("runner options.search must be a mapping")
    proposer = (
        "research_swarm.swarm.operators.config:from_spec"
        if search_cfg and runner.proposer is None
        else runner.proposer
    )
    backend, worker = runner.backend, runner.worker
    if runner.execution == "remote":
        # The coordinator keeps search and selection but never runs a trial or calls a
        # model: LLM arms issue tickets that enrolled workers fulfil and evaluate.
        backend, worker = DISPATCH_BACKEND, DISPATCH_WORKER
        if search_cfg:
            proposer = REMOTE_PROPOSER
        options[REMOTE_EXECUTION_OPTION] = {
            "lease_seconds": config.worker_lease_seconds,
            "revision": resolved_revision,
        }

    spec = CampaignSpec(
        campaign_id=body.campaign_id,
        project_id=project.project_id,
        metric=metric,
        direction=direction,
        command=runner.command,
        task_dir=str(workspace_dir),
        resource=runner.resource,
        backend=backend,
        worker=worker,
        proposer=proposer,
        selection_policy=runner.selection_policy,
        panel_policy=runner.panel_policy,
        evaluation_mode=runner.evaluation_mode,
        apply_diff=runner.apply_diff,
        metric_regex=runner.metric_regex,
        options=options,
        search=search_cfg,
        verify=dict(runner.verify),
        candidates=tuple(candidates),
        search_space={key: list(values) for key, values in body.search_space.items()},
        wait_for_candidates=body.wait_for_candidates or proposer == "queue",
        poll_interval_seconds=runner.poll_interval_seconds,
        seed=body.seed,
        fidelity=body.fidelity,
        max_trials=max_trials,
        max_workers=max_workers,
        max_attempts=max_attempts,
        max_hours=max_hours,
        max_cost=max_cost,
        trial_timeout_seconds=trial_timeout,
        proposal_timeout_seconds=runner.proposal_timeout_seconds,
        price_per_hour=runner.price_per_hour,
        price_per_million_input_tokens=runner.price_per_million_input_tokens,
        price_per_million_output_tokens=runner.price_per_million_output_tokens,
        estimated_input_tokens=runner.estimated_input_tokens,
        estimated_output_tokens=runner.estimated_output_tokens,
        top_k=body.top_k,
        min_replicates=body.min_replicates,
        min_delta=body.min_delta,
        target=body.target,
    )
    return spec, runner.runner_id


def service_app(
    config: ServiceConfig,
    *,
    supervisor: CampaignSupervisor | None = None,
    manage_supervisor: bool = True,
) -> FastAPI:
    """Create the opt-in multi-project shared campaign HTTP API.

    Does not expose global campaign reads, raw tokens, host paths, or arbitrary
    command/import/filesystem privileges.
    """
    verifier = TokenVerifier.from_config(config)
    registry = (
        supervisor.registry if supervisor is not None else ServiceRegistry(config.registry_db)
    )
    owned_supervisor = (
        supervisor if supervisor is not None else CampaignSupervisor(config, registry)
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        with private_state_directory(config.state_dir):
            if manage_supervisor:
                owned_supervisor.start()
            try:
                yield
            finally:
                if manage_supervisor:
                    await owned_supervisor.stop()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.service_config = config
    app.state.service_registry = registry
    app.state.service_supervisor = owned_supervisor
    create_lock = threading.Lock()
    attempt_key = load_attempt_key(config.state_dir)

    def _extract_bearer(authorization: str | None) -> str:
        scheme, _, presented = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not presented:
            raise HTTPException(
                401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"}
            )
        return presented

    def authorize_admin(
        response: Response,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        if not config.require_auth:
            response.headers["Cache-Control"] = "no-store"
            return
        presented = _extract_bearer(authorization)
        is_admin, authenticated_project = verifier.authenticate_scope(presented)
        if not is_admin and authenticated_project is None:
            raise HTTPException(
                401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"}
            )
        if not is_admin:
            raise HTTPException(403, "Admin bearer token required")
        response.headers["Cache-Control"] = "no-store"

    def authorize_project(
        request: Request,
        project_id: str,
        response: Response,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        if config.require_auth:
            presented = _extract_bearer(authorization)
            is_admin, authenticated_project = verifier.authenticate_scope(presented)
            if not is_admin and authenticated_project is None:
                raise HTTPException(
                    401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"}
                )
            if not is_admin and authenticated_project != project_id:
                raise HTTPException(403, "Bearer token does not authorize this project")
        project = config.projects.get(project_id)
        if project is None:
            raise HTTPException(404, f"Unknown project {project_id!r}")
        request.state.project = project
        response.headers["Cache-Control"] = "no-store"

    admin_protected = [Depends(authorize_admin)]
    protected = [Depends(authorize_project)]

    def project_for(request: Request) -> ProjectProfile:
        project: ProjectProfile = request.state.project
        return project

    @app.exception_handler(RegistryNotFound)
    async def not_found_handler(_request: Request, error: RegistryNotFound) -> JSONResponse:
        return JSONResponse(
            {"detail": str(error)}, status_code=404, headers={"Cache-Control": "no-store"}
        )

    @app.exception_handler(RegistryConflict)
    async def conflict_handler(_request: Request, error: RegistryConflict) -> JSONResponse:
        return JSONResponse(
            {"detail": str(error)}, status_code=409, headers={"Cache-Control": "no-store"}
        )

    @app.exception_handler(SearchWorkLimit)
    async def work_limit_handler(_request: Request, error: SearchWorkLimit) -> JSONResponse:
        return JSONResponse(
            {"detail": str(error)}, status_code=409, headers={"Cache-Control": "no-store"}
        )

    @app.exception_handler(ValueError)
    async def value_error_handler(_request: Request, error: ValueError) -> JSONResponse:
        message = str(error)
        if message.startswith(("Unknown campaign ", "Unknown candidate ", "Unknown trial ")):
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
        return {"status": "alive", "mode": "service"}

    @app.get("/", response_class=HTMLResponse)
    def home() -> HTMLResponse:
        return HTMLResponse(
            campaign_ui.service_html(open_access=not config.require_auth),
            headers={
                "Content-Security-Policy": campaign_ui.service_shell_csp(),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/v1/projects", dependencies=admin_protected)
    def list_projects() -> dict[str, Any]:
        return {"projects": [config.projects[pid].public_view() for pid in sorted(config.projects)]}

    @app.get("/v1/projects/{project_id}", dependencies=protected)
    def project_info(request: Request) -> dict[str, Any]:
        return project_for(request).public_view()

    @app.post("/v1/projects/{project_id}/campaigns", dependencies=protected)
    def create_campaign(
        request: Request,
        body: CampaignCreateRequest,
        response: Response,
        idempotency_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        project = project_for(request)
        idempotency_key = idempotency_header or body.idempotency_key
        if (
            idempotency_header
            and body.idempotency_key
            and idempotency_header != body.idempotency_key
        ):
            raise ValueError("Conflicting Idempotency-Key header and body value")
        if idempotency_key is not None and (
            not idempotency_key.strip()
            or len(idempotency_key) > 128
            or any(ord(c) < 32 for c in idempotency_key)
        ):
            raise ValueError("Invalid Idempotency-Key")

        requested = body.model_dump(mode="json", exclude={"idempotency_key"})
        requested["runner_id"] = (
            body.runner_id or project.default_runner or project.allowed_runners[0]
        )
        request_digest = hashlib.sha256(canonical_bytes(requested)).hexdigest()

        with create_lock:
            existing = registry.lookup_existing(
                project.project_id,
                body.campaign_id,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
            )
            if existing is not None:
                response.status_code = 200
                view = public_campaign_view(existing)
                view["created"] = False
                view["idempotent_replay"] = True
                return view

            runner = config.resolve_runner(project, body.runner_id)
            # Validate scalar limits/fields before touching workspace staging.
            _build_campaign_spec(
                project,
                body,
                config=config,
                workspace_dir=config.state_dir / "pending",
                resolved_revision=body.revision or "pending",
            )
            staged_dir, workspace_dir, provenance = stage_campaign_workspace(
                config.state_dir,
                project,
                runner,
                body.campaign_id,
                body.revision,
            )
            spec, runner_id = _build_campaign_spec(
                project,
                body,
                config=config,
                workspace_dir=workspace_dir,
                resolved_revision=str(provenance["resolved_revision"]),
            )
            campaign_db = (
                config.state_dir
                / "campaigns"
                / project.project_id
                / body.campaign_id
                / "swarm.sqlite"
            )
            with private_state_directory(campaign_db.parent):
                store = open_store(campaign_db)
                store.create_campaign(spec)

            from dataclasses import asdict

            record, created = registry.create(
                project_id=project.project_id,
                campaign_id=body.campaign_id,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
                runner_id=runner_id,
                start=body.start,
                campaign_db=campaign_db,
                staged_dir=staged_dir,
                workspace_dir=workspace_dir,
                provenance=provenance,
                spec_dict=asdict(spec),
                requested=requested,
            )
        if created and body.start:
            owned_supervisor.notify()
        response.status_code = 201 if created else 200
        view = public_campaign_view(record)
        view["created"] = created
        view["idempotent_replay"] = not created
        return view

    @app.get("/v1/projects/{project_id}/campaigns", dependencies=protected)
    def list_campaigns(
        request: Request,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
        order: Literal["id", "newest"] = "id",
    ) -> dict[str, Any]:
        return registry.list_project(
            project_for(request).project_id, cursor=cursor, limit=limit, order=order
        )

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}", dependencies=protected)
    def get_campaign(campaign_id: str, request: Request) -> dict[str, Any]:
        project = project_for(request)
        validate_campaign_id(campaign_id)
        return public_campaign_view(registry.get(project.project_id, campaign_id))

    @app.post("/v1/projects/{project_id}/campaigns/{campaign_id}/start", dependencies=protected)
    async def start_campaign(campaign_id: str, request: Request) -> dict[str, Any]:
        project = project_for(request)
        validate_campaign_id(campaign_id)
        record = registry.request_start(project.project_id, campaign_id)
        owned_supervisor.notify()
        return public_campaign_view(record)

    @app.post("/v1/projects/{project_id}/campaigns/{campaign_id}/extend", dependencies=protected)
    def extend_campaign(
        campaign_id: str, request: Request, body: CampaignExtensionRequest
    ) -> dict[str, Any]:
        project = project_for(request)
        validate_campaign_id(campaign_id)
        record = registry.request_extension(
            project.project_id,
            campaign_id,
            changes=body.changes(),
            max_trials_limit=project.max_trials_limit,
            max_hours_limit=project.max_hours_limit,
        )
        return public_campaign_view(record)

    @app.post("/v1/projects/{project_id}/campaigns/{campaign_id}/resume", dependencies=protected)
    async def resume_campaign(campaign_id: str, request: Request) -> dict[str, Any]:
        project = project_for(request)
        validate_campaign_id(campaign_id)
        record = registry.request_resume(project.project_id, campaign_id)
        owned_supervisor.notify()
        return public_campaign_view(record)

    @app.post("/v1/projects/{project_id}/campaigns/{campaign_id}/pause", dependencies=protected)
    async def pause_campaign(campaign_id: str, request: Request) -> dict[str, Any]:
        project = project_for(request)
        validate_campaign_id(campaign_id)
        registry.request_pause(project.project_id, campaign_id)
        owned_supervisor.notify()
        await owned_supervisor.wait_stopped(project.project_id, campaign_id)
        return public_campaign_view(registry.get(project.project_id, campaign_id))

    @app.post("/v1/projects/{project_id}/campaigns/{campaign_id}/cancel", dependencies=protected)
    async def cancel_campaign(campaign_id: str, request: Request) -> dict[str, Any]:
        project = project_for(request)
        validate_campaign_id(campaign_id)
        registry.request_cancel(project.project_id, campaign_id)
        owned_supervisor.notify()
        await owned_supervisor.wait_stopped(project.project_id, campaign_id)
        return public_campaign_view(registry.get(project.project_id, campaign_id))

    def _install_published(
        project: ProjectProfile, campaign_id: str, upload: Path, host_label: str, digest: str
    ) -> dict[str, Any]:
        inspected = inspect_upload(upload, campaign_id)
        stored = upload.parent / "swarm.sqlite"
        record, created = registry.publish(
            project_id=project.project_id,
            campaign_id=campaign_id,
            campaign_db=stored,
            provenance={
                "source": PUBLISHED,
                "host_label": host_label,
                "uploaded_at": time.time(),
                "revision": inspected.revision,
                "sha256": digest,
                "size_bytes": upload.stat().st_size,
                "campaign_state": inspected.campaign_state,
            },
            spec_dict=inspected.spec,
            summary={"trials": inspected.trials, "campaign_state": inspected.campaign_state},
            selected_trial_id=inspected.selected_trial_id,
            install=lambda: os.replace(upload, stored),
        )
        view = public_campaign_view(record)
        view["created"] = created
        return view

    @app.put("/v1/projects/{project_id}/published/{campaign_id}", dependencies=protected)
    async def publish_campaign(
        campaign_id: str,
        request: Request,
        response: Response,
        host_label: Annotated[str, Query(min_length=1, max_length=64)] = "unlabelled",
    ) -> dict[str, Any]:
        """Accept a read-only campaign database copied from a machine running it locally."""
        project = project_for(request)
        validate_campaign_id(campaign_id)
        validate_identifier(host_label, "host_label")
        if not project.allow_published:
            raise HTTPException(403, "Publishing is not enabled for this project")
        limit = project.max_published_bytes
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, f"Published database exceeds {limit} bytes")
        target = config.state_dir / "published" / project.project_id / campaign_id
        with private_state_directory(target):
            descriptor, name = tempfile.mkstemp(prefix=".upload-", suffix=".sqlite", dir=target)
        upload = Path(name)
        try:
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(descriptor, "wb") as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, f"Published database exceeds {limit} bytes")
                    digest.update(chunk)
                    stream.write(chunk)
            if size == 0:
                raise ValueError("Invalid published campaign: empty upload")
            view = await run_in_threadpool(
                _install_published, project, campaign_id, upload, host_label, digest.hexdigest()
            )
        finally:
            upload.unlink(missing_ok=True)
        response.status_code = 201 if view["created"] else 200
        return view

    def _campaign_db(project: ProjectProfile, campaign_id: str) -> tuple[dict[str, Any], Path]:
        validate_campaign_id(campaign_id)
        record = registry.get(project.project_id, campaign_id)
        return record, Path(record["campaign_db"])

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}/snapshot", dependencies=protected)
    def campaign_snapshot(campaign_id: str, request: Request) -> dict[str, Any]:
        _, db_path = _campaign_db(project_for(request), campaign_id)
        return CampaignReader(db_path).snapshot(campaign_id)

    @app.get(
        "/v1/projects/{project_id}/campaigns/{campaign_id}/report",
        dependencies=protected,
        response_class=HTMLResponse,
    )
    def campaign_report(
        campaign_id: str,
        request: Request,
        tab: Annotated[str | None, Query(max_length=32)] = None,
        cohort: Annotated[str | None, Query(max_length=256)] = None,
        focus: Annotated[str | None, Query(max_length=200)] = None,
        embed: bool = True,
    ) -> HTMLResponse:
        if tab is not None and tab not in {"overview", "trials", "lineage", "brain"}:
            raise ValueError(f"Unknown report tab {tab!r}")
        _, db_path = _campaign_db(project_for(request), campaign_id)
        reader = CampaignReader(db_path)
        try:
            result = capture(
                reader.database,
                campaign_id,
                focus_candidate=focus or None,
                comparison_digest=cohort,
            )
        except ValueError as error:
            if str(error) == "Comparison digest does not match a campaign cohort":
                raise ValueError("Unknown campaign comparison cohort") from error
            raise
        if cohort is None and len(result["observed_cohorts"]) > 1:
            raise ValueError("Select a cohort from the campaign snapshot")
        selected_cohort = result["comparison_digest"] if cohort is None else cohort
        if not any(
            item["comparison_digest"] == selected_cohort for item in result["observed_cohorts"]
        ):
            raise ValueError("Unknown campaign comparison cohort")
        metric = MetricDefinition.model_validate(result["research"]["objective"]["primary_metric"])
        return HTMLResponse(
            render_report_html(
                [result],
                comparison_digest=selected_cohort,
                metric=metric,
                title=campaign_id,
                embedded=embed,
                initial_tab=tab or "overview",
            ),
            headers={
                "Content-Security-Policy": campaign_ui.report_csp(),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}/budget", dependencies=protected)
    def campaign_budget(campaign_id: str, request: Request) -> dict[str, Any]:
        _, db_path = _campaign_db(project_for(request), campaign_id)
        return CampaignReader(db_path).budget(campaign_id)

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}/trials", dependencies=protected)
    def campaign_trials(
        campaign_id: str,
        request: Request,
        cursor: str | None = None,
        limit: Annotated[int | None, Query(ge=1, le=100)] = None,
        q: Annotated[str, Query(max_length=200)] = "",
        status: Annotated[str, Query(max_length=32)] = "",
        fidelity: float | None = None,
    ) -> dict[str, Any]:
        _, db_path = _campaign_db(project_for(request), campaign_id)
        return CampaignReader(db_path).trials(campaign_id, cursor, limit, q, status, fidelity)

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}/candidate", dependencies=protected)
    def campaign_candidate(
        campaign_id: str,
        request: Request,
        identifier: Annotated[str, Query(min_length=1)],
    ) -> dict[str, Any]:
        _, db_path = _campaign_db(project_for(request), campaign_id)
        return CampaignReader(db_path).candidate(campaign_id, identifier)

    @app.get(
        "/v1/projects/{project_id}/campaigns/{campaign_id}/trials/{trial_id}/evidence",
        dependencies=protected,
    )
    def campaign_trial_evidence(
        campaign_id: str,
        trial_id: str,
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        cursor: Annotated[str | None, Query(max_length=2048)] = None,
    ) -> dict[str, Any]:
        _, db_path = _campaign_db(project_for(request), campaign_id)
        return trial_evidence(db_path, campaign_id, trial_id, limit=limit, cursor=cursor)

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}/events", dependencies=protected)
    def campaign_events(
        campaign_id: str,
        request: Request,
        after: int = 0,
        campaign_after: int = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
    ) -> dict[str, Any]:
        project = project_for(request)
        _, db_path = _campaign_db(project, campaign_id)
        return {
            "project_id": project.project_id,
            "campaign_id": campaign_id,
            "lifecycle": registry.events(project.project_id, campaign_id, after=after, limit=limit),
            "campaign": CampaignReader(db_path).events(
                after=campaign_after, limit=limit, campaign_id=campaign_id
            ),
        }

    @app.post(
        "/v1/projects/{project_id}/campaigns/{campaign_id}/candidates", dependencies=protected
    )
    def campaign_submit_candidate(
        campaign_id: str, body: CandidateSubmission, request: Request
    ) -> dict[str, Any]:
        record, db_path = _campaign_db(project_for(request), campaign_id)
        if record["desired_state"] == PUBLISHED:
            raise RegistryConflict("Published campaigns are read-only; submit where they run")
        if record["desired_state"] == "cancelled":
            raise RegistryConflict("Cannot submit candidates to a cancelled campaign")
        return submit_candidate(db_path, campaign_id, body)

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}/result", dependencies=protected)
    def campaign_result(campaign_id: str, request: Request) -> dict[str, Any]:
        record, db_path = _campaign_db(project_for(request), campaign_id)
        return build_campaign_result(record, db_path)

    @app.get("/v1/projects/{project_id}/campaigns/{campaign_id}/artifacts", dependencies=protected)
    def campaign_artifacts(campaign_id: str, request: Request) -> dict[str, Any]:
        project = project_for(request)
        _, db_path = _campaign_db(project, campaign_id)
        return {
            "project_id": project.project_id,
            "campaign_id": campaign_id,
            "items": list_campaign_artifacts(db_path),
        }

    @app.get(
        "/v1/projects/{project_id}/campaigns/{campaign_id}/artifacts/{artifact_id}",
        dependencies=protected,
    )
    def download_artifact(
        campaign_id: str, artifact_id: str, request: Request
    ) -> StreamingResponse:
        _, db_path = _campaign_db(project_for(request), campaign_id)
        try:
            ref, content_path = open_campaign_artifact(db_path, artifact_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, f"Unknown artifact {artifact_id!r}") from exc
        return StreamingResponse(
            stream_artifact(content_path, ref.size_bytes),
            media_type=ref.media_type,
            headers={
                "Cache-Control": "no-store",
                "Content-Length": str(ref.size_bytes),
                "X-Artifact-ID": ref.id,
                "X-Artifact-SHA256": ref.digest,
            },
        )

    app.include_router(service_worker_router(config, registry, verifier, attempt_key))
    return app
