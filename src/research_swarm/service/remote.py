"""Controller side of remote runner profiles: enrolled workers execute, the service decides.

A campaign whose runner declares ``execution: remote`` still runs its coordinator
child on the service host for search state, selection, budgets and leases. It
never executes trials and never calls a model: LLM arms of its search portfolio
issue proposal tickets that the claiming worker fulfils with its own credentials.
Enrolled pull workers claim queued trials over HTTP, and the coordinator requeues
attempts whose worker stopped heartbeating under the original trial ID, so the
store accepts one terminal result per trial.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import os
import platform
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from research_swarm.service.config import REMOTE_EXECUTION_OPTION
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Result, WorkerQueue
from research_swarm.swarm.operators.config import search_options
from research_swarm.swarm.operators.portfolio import SearchPortfolio
from research_swarm.swarm.private_files import read_private
from research_swarm.swarm.remote_proposals import ProposalTicketArm

DISPATCH_BACKEND = "research_swarm.service.remote:dispatch_backend"
DISPATCH_WORKER = "research_swarm.service.remote:dispatch_worker"
REMOTE_PROPOSER = "research_swarm.service.remote:remote_proposer"
ATTEMPT_KEY_NAME = "worker-attempt.key"
_REQUEUE_INTERVAL_SECONDS = 1.0


def remote_lease_seconds(spec: CampaignSpec) -> float:
    settings = spec.options.get(REMOTE_EXECUTION_OPTION)
    lease = settings.get("lease_seconds") if isinstance(settings, dict) else None
    if isinstance(lease, bool) or not isinstance(lease, (int, float)):
        raise ValueError("Remote campaign is missing its worker lease")
    if not 1.0 < float(lease) < math.inf:
        raise ValueError("Remote worker lease must be finite and above one second")
    return float(lease)


def is_remote(spec: CampaignSpec) -> bool:
    return spec.backend == DISPATCH_BACKEND and spec.worker == DISPATCH_WORKER


class RemoteDispatchBackend:
    """Report free slots for remote claims. Trials never execute in the coordinator."""

    def free_slots(self, spec: CampaignSpec) -> int:
        return spec.max_workers

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        raise RuntimeError("Remote campaigns execute trials on enrolled workers")


class RemoteDispatchWorker:
    """Requeue expired remote leases and wait while enrolled workers hold the claims."""

    def __init__(self, store: WorkerQueue, lease_seconds: float, poll_seconds: float) -> None:
        if not 1.0 < lease_seconds < math.inf or not 0 < poll_seconds < math.inf:
            raise ValueError("Remote dispatch requires a finite lease and poll interval")
        self.store = store
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self._last_requeue = -math.inf
        self.requeued = 0

    def retry_after(self, spec: CampaignSpec) -> float:
        # Queued work is never "unavailable": a worker may connect later. The campaign's
        # max_hours deadline bounds how long the coordinator waits.
        return self.poll_seconds

    def requeue_expired(self, spec: CampaignSpec) -> int:
        now = time.monotonic()
        if now - self._last_requeue < _REQUEUE_INTERVAL_SECONDS:
            return 0
        self._last_requeue = now
        count = self.store.requeue_expired(spec.campaign_id, time.time() - self.lease_seconds)
        self.requeued += count
        return count

    async def run_once(
        self,
        spec: CampaignSpec,
        *,
        before_execute: Callable[[Attempt], Awaitable[None]] | None = None,
    ) -> bool:
        """Never claims. Expire stale remote leases, then yield until the next poll."""
        await asyncio.to_thread(self.requeue_expired, spec)
        await asyncio.sleep(self.poll_seconds)
        return False


def dispatch_backend(spec: CampaignSpec) -> RemoteDispatchBackend:
    remote_lease_seconds(spec)
    return RemoteDispatchBackend()


def dispatch_worker(spec: CampaignSpec, store: Any, backend: Any) -> RemoteDispatchWorker:
    if not isinstance(backend, RemoteDispatchBackend):
        raise ValueError("Remote dispatch worker requires the remote dispatch backend")
    poll = min(max(spec.poll_interval_seconds, 0.05), 5.0)
    return RemoteDispatchWorker(store, remote_lease_seconds(spec), poll)


def _ticket_arm(name: str, operator: str) -> ProposalTicketArm:
    return ProposalTicketArm(name, pairs=operator == "llm-code-crossover")


def remote_proposer(spec: CampaignSpec) -> SearchPortfolio:
    """The runner's search portfolio with every LLM arm issuing proposal tickets."""
    options = search_options(spec)
    for arm in options.llm_arms():
        if arm.operator in {"llm-code-diff", "llm-code-crossover"} and not (
            options.path or options.paths
        ):
            raise ValueError(f"{arm.name} requires search.path or search.paths")
        if arm.operator == "llm-choice-rewrite" and not options.space:
            raise ValueError(f"{arm.name} requires a string-valued search space")
    return options.build(spec, deferred_llm=_ticket_arm)


def load_attempt_key(state_dir: Path) -> bytes:
    """Read or create the private service key that signs attempt-scoped worker tokens."""
    path = state_dir / ATTEMPT_KEY_NAME
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(secrets.token_hex(32).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
    raw = read_private(state_dir, ATTEMPT_KEY_NAME, limit=256).strip()
    if len(raw) < 32:
        raise ValueError("Worker attempt key is too short")
    return raw


def attempt_token(
    key: bytes, project_id: str, campaign_id: str, worker_id: str, attempt: str
) -> str:
    message = "\0".join(("service-attempt", project_id, campaign_id, worker_id, attempt))
    return hmac.digest(key, message.encode(), hashlib.sha256).hex()


def platform_label() -> str:
    """Capability label for this host, for example ``macos-arm64`` or ``linux-x86_64``."""
    system = platform.system().lower()
    system = {"darwin": "macos"}.get(system, system or "unknown")
    machine = platform.machine().lower()
    machine = {"aarch64": "arm64", "amd64": "x86_64", "x64": "x86_64"}.get(machine, machine)
    return f"{system}-{machine or 'unknown'}"
