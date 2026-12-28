"""Pull worker for remote runner profiles of a shared campaign service.

The worker connects out to the service; the service never connects to it. Each
loop claims one attempt, exports the campaign's pinned commit from the worker's
own clone (verified against the campaign tree and manifest digest, cached per
campaign), and then either evaluates the stored candidate or, for a proposal
claim, runs the arm's LLM operator locally with this machine's own provider
credentials and evaluates what it produced. It heartbeats throughout and reports
with the attempt-scoped token issued at claim time.

Provider keys stay on the worker. The service sends model and operator names,
never endpoints or key names, and the worker never sends its environment. Trial
commands run with a minimal environment, so an evaluation cannot print a key
into the logs it reports.

A worker that dies stops heartbeating. The service requeues the trial under the
same trial ID once the lease expires, and rejects any late report from the
expired attempt, so results are neither lost nor counted twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import signal
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
from pydantic import TypeAdapter

from research_swarm.service.config import (
    validate_campaign_id,
    validate_identifier,
    validate_worker_labels,
)
from research_swarm.service.staging import _remove_tree, export_git_revision, git_commit_tree
from research_swarm.swarm.backends.local import LocalBackend
from research_swarm.swarm.endpoints import controller_url
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.operators.config import SearchOptions
from research_swarm.swarm.operators.coordination import retrieve
from research_swarm.swarm.operators.providers import Generate, UsageTotals, build_provider
from research_swarm.swarm.worker import WorkerLoop

_LOGGER = logging.getLogger(__name__)
_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
# Time allowed for exporting and verifying a workspace before the trial clock starts.
WORKSPACE_STARTUP_SECONDS = 600.0
_MAX_BACKOFF_SECONDS = 30.0
# Never forwarded to a trial command, even when the runner allowlists the name.
_CREDENTIAL_NAME_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|SESSION)$|^(OP|AWS|GH|GITHUB)_",
    re.IGNORECASE,
)
# Endpoint settings are worker-local. A claim cannot redirect this worker's keys.
_SERVICE_ENDPOINT_FIELDS = ("host", "base_url", "api_key_env", "agent_command", "binary")

ProviderFactory = Callable[..., Generate]


class WorkerRejected(RuntimeError):
    """The service refused this worker's enrollment, labels or runner."""


@dataclass(frozen=True)
class WorkerSettings:
    service: str
    project_id: str
    runner_id: str
    worker_id: str
    repo: Path
    cache_dir: Path
    token: str | None = None
    labels: tuple[str, ...] = ()
    poll_seconds: float = 2.0
    # Worker-local provider endpoints, e.g. {"openai": "http://127.0.0.1:8080/v1"}.
    provider_base_urls: Mapping[str, str] = field(default_factory=dict)
    provider_factory: ProviderFactory = build_provider
    transport: httpx.BaseTransport | None = None

    def __post_init__(self) -> None:
        controller_url(self.service)
        validate_identifier(self.project_id, "project_id")
        validate_identifier(self.runner_id, "runner_id")
        validate_identifier(self.worker_id, "worker_id")
        validate_worker_labels(self.labels)
        if not 0 < self.poll_seconds < math.inf:
            raise ValueError("Worker poll interval must be positive and finite")
        if not self.repo.is_dir():
            raise ValueError(f"Worker repository {self.repo} is not a directory")


@dataclass(frozen=True)
class RemoteClaim:
    project_id: str
    campaign_id: str
    kind: str
    attempt: Attempt
    token: str
    lease_seconds: float
    execution: dict[str, Any]
    revision: str
    tree: str
    manifest_digest: str
    file_count: int
    total_bytes: int
    proposal: dict[str, Any] | None

    @classmethod
    def parse(cls, data: dict[str, Any], settings: WorkerSettings) -> RemoteClaim:
        attempt = TypeAdapter(Attempt).validate_python(data["attempt"])
        campaign_id = validate_campaign_id(str(data["campaign_id"]))
        workspace = data["workspace"]
        kind = str(data["kind"])
        proposal = data.get("proposal")
        lease = float(data["lease_seconds"])
        revision, tree = str(workspace["revision"]), str(workspace["tree"])
        digest = str(workspace["manifest_digest"])
        file_count, total_bytes = int(workspace["file_count"]), int(workspace["total_bytes"])
        if (
            data["project_id"] != settings.project_id
            or data["runner_id"] != settings.runner_id
            or attempt.worker_id != settings.worker_id
            or attempt.trial.campaign_id != campaign_id
        ):
            raise ValueError("Service returned an attempt for another worker or campaign")
        if kind not in ("evaluate", "propose") or (kind == "propose") != isinstance(proposal, dict):
            raise ValueError("Service returned an unknown claim kind")
        if not (_SHA_RE.fullmatch(revision) and _SHA_RE.fullmatch(tree)):
            raise ValueError("Service returned an invalid pinned revision")
        if not _DIGEST_RE.fullmatch(digest) or not 1.0 < lease < math.inf:
            raise ValueError("Service returned an invalid workspace digest or lease")
        if file_count < 1 or total_bytes < 0:
            raise ValueError("Service returned invalid workspace totals")
        token = str(data["token"])
        if not token.isascii() or any(c.isspace() for c in token):
            raise ValueError("Service returned an invalid attempt token")
        return cls(
            project_id=settings.project_id,
            campaign_id=campaign_id,
            kind=kind,
            attempt=attempt,
            token=token,
            lease_seconds=lease,
            execution=dict(data["execution"]),
            revision=revision,
            tree=tree,
            manifest_digest=digest,
            file_count=file_count,
            total_bytes=total_bytes,
            proposal=proposal if isinstance(proposal, dict) else None,
        )

    @property
    def heartbeat_seconds(self) -> float:
        return max(0.2, min(self.lease_seconds / 4.0, 15.0))

    def route(self, action: str) -> str:
        return (
            f"/v1/projects/{self.project_id}/campaigns/{self.campaign_id}"
            f"/attempts/{self.attempt.attempt_id}/{action}"
        )


class ServiceSession:
    """HTTP calls to the service; transport errors propagate to the caller's policy."""

    def __init__(self, http: httpx.Client, settings: WorkerSettings) -> None:
        self.http = http
        self.settings = settings

    def claim(self) -> RemoteClaim | None:
        headers = {"Authorization": "Bearer " + self.settings.token} if self.settings.token else {}
        response = self.http.post(
            f"/v1/projects/{self.settings.project_id}/workers/claim",
            headers=headers,
            json={
                "worker_id": self.settings.worker_id,
                "runner_id": self.settings.runner_id,
                "labels": list(self.settings.labels),
            },
        )
        if response.status_code in (401, 403, 404, 422):
            detail = response.json().get("detail") if response.content else None
            raise WorkerRejected(f"Service refused worker claim ({response.status_code}): {detail}")
        data = response.raise_for_status().json()
        return None if data is None else RemoteClaim.parse(data, self.settings)

    def post(self, claim: RemoteClaim, action: str, **kwargs: Any) -> httpx.Response:
        return self.http.post(
            claim.route(action), headers={"Authorization": "Bearer " + claim.token}, **kwargs
        )


@dataclass
class ClaimOutcome:
    """What a proposal claim produced, reported alongside the observation."""

    candidate: Candidate | None = None
    usage: UsageTotals = field(default_factory=UsageTotals)

    def payload(self) -> dict[str, Any]:
        candidate = None
        if self.candidate is not None:
            candidate = {
                "parents": list(self.candidate.parents),
                "family": self.candidate.family,
                "params": self.candidate.params,
                "text": self.candidate.text,
                "diff": self.candidate.diff,
                "source_revision": self.candidate.source_revision,
            }
        return {
            "candidate": candidate,
            "proposer_usage": {
                "requests": self.usage.requests,
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
            },
        }


class ClaimedAttemptQueue:
    """WorkerQueue for one pre-claimed remote attempt, tolerant of brief network loss."""

    def __init__(self, session: ServiceSession, claim: RemoteClaim, outcome: ClaimOutcome) -> None:
        self.session = session
        self.remote = claim
        self.outcome = outcome
        self._handed_out = False
        self._last_ack = time.monotonic()

    def requeue_expired(self, campaign_id: str, before: float) -> int:
        # The service coordinator owns lease expiry for remote campaigns.
        return 0

    def claim(
        self,
        campaign_id: str,
        worker_id: str,
        *,
        reserve_cost: float | Callable[[Trial], float] = 0.0,
    ) -> Attempt | None:
        attempt = self.remote.attempt
        if self._handed_out or campaign_id != attempt.trial.campaign_id:
            return None
        if worker_id != attempt.worker_id:
            raise ValueError("Claimed attempt belongs to another worker")
        self._handed_out = True
        return attempt

    def workload_started(self, attempt_id: str) -> None:
        with contextlib.suppress(httpx.HTTPError):
            self.session.post(self.remote, "started")

    def heartbeat(self, attempt_id: str, *, cost: float = 0.0) -> bool:
        try:
            response = self.session.post(self.remote, "heartbeat")
        except httpx.TransportError:
            return self._within_lease()
        if response.status_code in (401, 410):
            return False
        if response.status_code >= 500:
            return self._within_lease()
        alive = response.raise_for_status().json() is True
        if alive:
            self._last_ack = time.monotonic()
        return alive

    def _within_lease(self) -> bool:
        # Keep running through a short outage, but stop before the service could have
        # requeued this trial for another worker.
        margin = self.remote.heartbeat_seconds
        return time.monotonic() - self._last_ack < self.remote.lease_seconds - margin

    def report(self, result: Result) -> bool:
        observation = asdict(result)
        del observation["attempt"], observation["cost"]
        payload = {"observation": observation, **self.outcome.payload()}
        deadline = time.monotonic() + min(self.remote.lease_seconds, 30.0)
        delay = 0.25
        while True:
            try:
                response = self.session.post(self.remote, "report", json=payload)
            except httpx.TransportError:
                response = None
            if response is not None and response.status_code < 500:
                if response.status_code in (401, 410):
                    _LOGGER.warning("Attempt expired before its report; the trial was requeued")
                    return False
                if response.status_code == 422 and payload["candidate"] is not None:
                    # Fail the attempt now rather than leaving it to expire; a retry
                    # proposes again from the same ticket.
                    detail = response.text[:512]
                    _LOGGER.warning("Service rejected the proposal: %s", detail)
                    observation = {
                        **observation,
                        "status": "failed",
                        "metrics": {},
                        "failure_class": None,
                        "error": f"service rejected the worker's proposal: {detail}",
                    }
                    payload = {**payload, "observation": observation, "candidate": None}
                    continue
                if response.status_code in (409, 422):
                    _LOGGER.warning("Service rejected the report: %s", response.text[:512])
                    return False
                # A replay of a delivered observation returns false, never a second result.
                return bool(response.raise_for_status().json())
            if time.monotonic() >= deadline:
                _LOGGER.warning("Report undelivered; the lease will expire and requeue the trial")
                return False
            time.sleep(delay)
            delay = min(delay * 2, 5.0)


def _workspace_root(settings: WorkerSettings, claim: RemoteClaim) -> Path:
    return (
        settings.cache_dir
        / settings.worker_id
        / claim.project_id
        / claim.campaign_id
        / claim.manifest_digest
    )


def prepare_workspace(settings: WorkerSettings, claim: RemoteClaim) -> Path:
    """Return this campaign's verified writable workspace, exporting it at most once.

    The pinned commit is read from the worker's own clone. Its tree must equal the
    campaign's, and the exported files must match the service's manifest digest.
    """
    root = _workspace_root(settings, claim)
    workspace = root / "workspace"
    ready = root / "ready"
    if ready.is_file() and workspace.is_dir() and not workspace.is_symlink():
        return workspace
    try:
        tree = git_commit_tree(settings.repo, claim.revision)
    except ValueError as error:
        raise ValueError(
            f"{error}; fetch it with: git -C {settings.repo} fetch origin {claim.revision}"
        ) from error
    if tree != claim.tree:
        raise ValueError(
            f"Commit {claim.revision} in {settings.repo} has tree {tree}, "
            f"but the campaign pins tree {claim.tree}; refusing to run"
        )
    _remove_tree(root)
    root.mkdir(mode=0o700, parents=True)
    staged = root / ".export"
    digest = export_git_revision(
        settings.repo,
        staged,
        claim.revision,
        max_files=claim.file_count,
        max_bytes=claim.total_bytes,
    )
    if digest != claim.manifest_digest:
        _remove_tree(root)
        raise ValueError(
            f"Exported commit {claim.revision} does not match the campaign snapshot "
            "(check .gitattributes export rules); refusing to run"
        )
    staged.rename(workspace)
    for name in ("home", "tmp"):
        (root / name).mkdir(mode=0o700, exist_ok=True)
    ready.write_text(claim.manifest_digest + "\n", encoding="ascii")
    return workspace


def trial_environment(root: Path, allowlist: list[str]) -> dict[str, str]:
    """A minimal trial environment. Credential-like names are never forwarded."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    for name in ("PYTHONPATH", "VIRTUAL_ENV"):
        if name in os.environ:
            env[name] = os.environ[name]
    for name in allowlist:
        if _CREDENTIAL_NAME_RE.search(name):
            _LOGGER.warning("Not forwarding credential-like variable %s to trials", name)
        elif name in os.environ and not name.startswith("SWARM_"):
            env[name] = os.environ[name]
    return env


def local_spec(claim: RemoteClaim, workspace: Path) -> CampaignSpec:
    """Rebuild the worker-side campaign subset the local backend and operators need."""
    execution = claim.execution
    command = tuple(str(part) for part in execution["command"])
    if not command or not command[0]:
        raise ValueError("Service returned an empty runner command")
    metric_regex = execution.get("metric_regex")
    proposal = claim.proposal or {}
    return CampaignSpec(
        campaign_id=claim.campaign_id,
        project_id=claim.project_id,
        metric=str(execution["metric"]),
        direction=execution["direction"],
        command=command,
        max_trials=1,
        max_workers=1,
        task_dir=str(workspace),
        resource=execution.get("resource", "cpu"),
        apply_diff=execution.get("apply_diff") is True,
        metric_regex=None if metric_regex is None else str(metric_regex),
        trial_timeout_seconds=float(execution["trial_timeout_seconds"]),
        proposal_timeout_seconds=float(proposal.get("proposal_timeout_seconds", 10.0)),
        seed=int(proposal.get("seed", 0)),
    )


def _candidate(data: Mapping[str, Any]) -> Candidate:
    payload = dict(data)
    payload["parents"] = tuple(payload.get("parents", ()))
    return Candidate(**payload)


def _archive(claim: RemoteClaim, entries: list[dict[str, Any]]) -> list[Result]:
    results = []
    for entry in entries:
        trial = Trial(
            trial_id=str(entry["trial_id"]),
            campaign_id=claim.campaign_id,
            candidate=_candidate(entry["candidate"]),
            seed=int(entry["seed"]),
            fidelity=float(entry["fidelity"]),
        )
        attempt = Attempt(
            attempt_id=str(entry["attempt_id"]),
            trial=trial,
            worker_id="",
            number=int(entry["number"]),
            started_at=0.0,
        )
        results.append(
            Result(
                attempt=attempt,
                status=entry["status"],
                metrics={str(k): float(v) for k, v in entry["metrics"].items()},
                error=entry.get("error"),
                logs=tuple(str(item) for item in entry.get("logs", ())),
                feedback=dict(entry.get("feedback") or {}),
                failure_class=entry.get("failure_class"),
            )
        )
    return results


async def propose_locally(
    settings: WorkerSettings, claim: RemoteClaim, spec: CampaignSpec, outcome: ClaimOutcome
) -> Candidate | None:
    """Run the ticket's arm with this worker's own provider. Records usage on outcome."""
    context = claim.proposal
    assert context is not None
    raw = dict(context["search"])
    raw.pop("repo_dir", None)
    raw["revision"] = raw.get("revision") or claim.revision
    options = SearchOptions.model_validate(raw)
    arm = next((item for item in options.llm_arms() if item.name == context["arm"]), None)
    if arm is None:
        raise ValueError(f"Search settings have no arm {context['arm']!r}")
    provider = options.provider_settings(arm, Path(spec.task_dir))
    for name in _SERVICE_ENDPOINT_FIELDS:
        provider[name] = None
    provider["extra_args"] = ()
    provider["base_url"] = settings.provider_base_urls.get(str(provider["provider"]))
    generate = settings.provider_factory(**provider)
    # Local usage matches the service's charge, which prices this arm's tokens itself.
    options.price_provider(arm, generate)
    operator = options.build_llm_arm(arm, generate, Path(spec.task_dir))
    try:
        if context.get("program"):
            operator.set_research_program(str(context["program"]))
        archive = _archive(claim, list(context["archive"]))
        for result in archive:
            operator.tell(result)
        parents = [_candidate(item) for item in context["parents"]]
        policy = options.arm_policy(arm)
        if policy.blind:
            owners = {r.attempt.trial.candidate.candidate_id: arm.name for r in archive}
            history = retrieve(
                spec, archive, arm=arm.name, owners=owners, policy=policy, excluded=set()
            )
            operator.set_context_history(history, parents)
        proposals = await operator.propose(spec, parents, 1)
    finally:
        outcome.usage = operator.usage()
    if not proposals:
        return None
    produced = proposals[0]
    return replace(
        produced,
        candidate_id=claim.attempt.trial.candidate.candidate_id,
        operator=claim.attempt.trial.candidate.operator,
        seed=None,
        fidelity=None,
    )


class ClaimBackend:
    """Prepare the pinned workspace inside the attempt, propose if asked, then evaluate."""

    def __init__(
        self,
        settings: WorkerSettings,
        claim: RemoteClaim,
        outcome: ClaimOutcome,
        evaluate: Callable[[Path], LocalBackend],
        propose: Callable[[CampaignSpec], Awaitable[Candidate | None]] | None,
    ) -> None:
        self.settings = settings
        self.claim = claim
        self.outcome = outcome
        self.evaluate = evaluate
        self.propose = propose
        proposal_seconds = 0.0
        if claim.proposal is not None:
            proposal_seconds = float(claim.proposal.get("proposal_timeout_seconds", 10.0))
        self.startup_timeout_seconds = WORKSPACE_STARTUP_SECONDS + proposal_seconds

    def free_slots(self, spec: CampaignSpec) -> int:
        return 1

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        try:
            workspace = await asyncio.to_thread(prepare_workspace, self.settings, self.claim)
        except (OSError, ValueError) as error:
            return Result(
                attempt=attempt,
                status="failed",
                error=f"remote worker could not prepare the workspace: {error}",
                failure_class="backend_setup",
            )
        spec = replace(spec, task_dir=str(workspace))
        backend = self.evaluate(workspace.parent)
        if self.propose is None:
            return await backend.execute(spec, attempt)
        try:
            candidate = await self.propose(spec)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - providers raise many error types
            return Result(
                attempt=attempt,
                status="failed",
                error=f"worker proposal failed: {type(error).__name__}: {error}"[:2048],
            )
        if candidate is None:
            return Result(
                attempt=attempt, status="failed", error="worker proposal produced no candidate"
            )
        self.outcome.candidate = candidate
        trial = replace(attempt.trial, candidate=candidate)
        result = await backend.execute(spec, replace(attempt, trial=trial))
        return replace(result, attempt=attempt)


async def execute_claim(
    settings: WorkerSettings, session: ServiceSession, claim: RemoteClaim
) -> bool:
    """Run one claimed attempt to its report. False means no fresh result was accepted."""
    outcome = ClaimOutcome()
    queue = ClaimedAttemptQueue(session, claim, outcome)
    try:
        spec = local_spec(claim, _workspace_root(settings, claim) / "workspace")
    except (KeyError, TypeError, ValueError) as error:
        return await asyncio.to_thread(
            queue.report,
            Result(
                attempt=claim.attempt,
                status="failed",
                error=f"remote worker could not configure the runner: {error}",
                failure_class="backend_setup",
            ),
        )
    allowlist = [str(name) for name in claim.execution.get("env_allowlist", [])]

    def evaluate(root: Path) -> LocalBackend:
        return LocalBackend(
            1, apply_diff=spec.apply_diff, base_env=trial_environment(root, allowlist)
        )

    propose = None
    if claim.kind == "propose":

        async def propose(local: CampaignSpec) -> Candidate | None:
            return await propose_locally(settings, claim, local, outcome)

    backend = ClaimBackend(settings, claim, outcome, evaluate, propose)
    loop = WorkerLoop(
        queue,
        backend,
        settings.worker_id,
        heartbeat_seconds=claim.heartbeat_seconds,
        lost_after_seconds=claim.lease_seconds,
    )
    return await loop.run_once(spec)


async def run_service_worker(
    settings: WorkerSettings,
    *,
    once: bool = False,
    stop: asyncio.Event | None = None,
) -> int:
    """Claim and run attempts until stopped. Returns the number of attempts executed."""
    stop = stop if stop is not None else asyncio.Event()
    settings.cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ran = 0
    backoff = settings.poll_seconds
    with httpx.Client(
        base_url=controller_url(settings.service),
        trust_env=False,
        timeout=10.0,
        transport=settings.transport,
    ) as http:
        session = ServiceSession(http, settings)
        while not stop.is_set():
            try:
                claim = await asyncio.to_thread(session.claim)
            except (httpx.TransportError, httpx.HTTPStatusError) as error:
                _LOGGER.warning("Service unavailable (%s); retrying in %.1fs", error, backoff)
                if once:
                    raise
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF_SECONDS)
                continue
            backoff = settings.poll_seconds
            if claim is None:
                if once:
                    return ran
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=settings.poll_seconds)
                continue
            task = asyncio.create_task(execute_claim(settings, session, claim))
            stopper = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
                if not task.done():
                    # Shutdown: the worker loop reports this attempt as cancelled.
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            finally:
                stopper.cancel()
            ran += 1
            if once:
                return ran
    return ran


async def run_service_worker_until_signal(settings: WorkerSettings, *, once: bool) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        return await run_service_worker(settings, once=once, stop=stop)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
