"""Campaign persistence ports, validated tuning and explicit backend registration."""

from __future__ import annotations

import re
from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any, Protocol, runtime_checkable
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Result, Store, Trial


class StoreOptions(BaseModel):
    """Per-store tuning; zero retries/intervals disable the corresponding delay."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, strict=True)

    busy_timeout_ms: int = Field(default=30_000, ge=0, le=2_147_483_647)
    wal_autocheckpoint: int = Field(default=1000, ge=0, le=2_147_483_647)
    cache_size_kib: int = Field(default=16_384, ge=0, le=2_147_483_647)
    temp_store_memory: bool = True
    batched_heartbeats: bool = True
    heartbeat_min_interval_seconds: float = Field(default=2.0, ge=0)
    cadenced_checkpoints: bool = True
    checkpoint_every_n_results: int = Field(default=5, ge=1)
    checkpoint_min_interval_seconds: float = Field(default=5.0, ge=0)
    write_retry_attempts: int = Field(default=5, ge=0, le=100)


@dataclass(frozen=True)
class HeartbeatUpdate:
    """Cumulative cost and an optional opaque, process-local progress marker."""

    attempt_id: str
    cost: float = 0.0
    progress: str | None = None
    force: bool = False


@runtime_checkable
class CampaignStoreBackend(Store, Protocol):
    """The existing queue API plus persistence capabilities used by local consumers.

    Admission, claim/budget reservation and terminal report must each be atomic.
    Results are append ordered, terminal attempts are fenced, and checkpoints
    identify an exact durable result prefix. No SQLite connection or path is required.
    The existing names are submit, claim, report and select (not new CRUD aliases).
    """

    def register_project(self, project_id: str, snapshot: dict[str, Any]) -> None: ...
    def heartbeat(
        self,
        attempt_id: str,
        *,
        cost: float = 0.0,
        progress: str | None = None,
        force: bool = False,
    ) -> bool: ...
    def batch_heartbeat(self, updates: Iterable[HeartbeatUpdate]) -> dict[str, bool]: ...
    def campaign_spec(self, campaign_id: str) -> CampaignSpec: ...
    def attempt_owner(self, attempt_id: str) -> tuple[str, str] | None: ...
    def worker_attempt(
        self, campaign_id: str, worker_id: str, attempt_id: str, *, write: bool = False
    ) -> AbstractContextManager[tuple[Attempt, Result | None] | None]: ...
    def workload_started(self, attempt_id: str) -> None: ...
    def submit_proposals(
        self, campaign: str, proposed: int, trials: Iterable[Trial], *, timed_out: bool
    ) -> list[tuple[str, bool]]: ...
    def trial_fidelities(self, campaign_id: str) -> dict[str, float]: ...
    def exhausted_after(self, campaign_id: str) -> int | None: ...
    def mark_exhausted(self, campaign_id: str, observations: int) -> None: ...
    def search_checkpoint(self, campaign_id: str) -> dict[str, Any] | None: ...
    def record_search_checkpoint(self, campaign_id: str, state: dict[str, Any]) -> None: ...
    def record_verifier_rejection(
        self, campaign_id: str, stage: str, evidence: dict[str, Any]
    ) -> None: ...
    def audit_rejections(self, campaign_id: str) -> list[dict[str, Any]]: ...
    def record_proposer_usage(
        self,
        campaign_id: str,
        *,
        requests: int,
        input_tokens: int,
        output_tokens: int,
        cost: float = 0.0,
        models: dict[str, dict[str, Any]] | None = None,
    ) -> None: ...
    def proposer_usage(self, campaign_id: str) -> dict[str, int | float]: ...
    def proposer_models(self, campaign_id: str) -> dict[str, dict[str, Any]]: ...
    def spent_cost(self, campaign_id: str) -> float: ...
    def register_panel_campaign(
        self, spec: CampaignSpec, policy: object | None, *, allow_budget_extension: bool = False
    ) -> str | None: ...
    def record_panel_outcome(
        self, campaign_id: str, binding: str, outcome: object, *, comparison: str | None = None
    ) -> None: ...
    def has_panel_checkpoint(self, campaign_id: str, key: str) -> bool: ...
    def record_panel_checkpoint(self, campaign_id: str, binding: str, key: str) -> None: ...


class StoreFactory(Protocol):
    def __call__(self, target: str | Path, *, options: StoreOptions) -> CampaignStoreBackend: ...


def _scheme(target: str | Path) -> str:
    if isinstance(target, Path) or re.match(r"^[A-Za-z]:[\\/]", target):
        return "sqlite"
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", target)
    return match[1].lower() if match else "sqlite"


def sqlite_path(target: str | Path) -> Path | None:
    """Resolve local targets; SQLite URLs use three slashes for a relative path."""
    if _scheme(target) != "sqlite":
        return None
    if isinstance(target, Path) or not target.lower().startswith("sqlite:"):
        path = str(target)
    else:
        parsed = urlsplit(target)
        if parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("SQLite targets must be local paths, without authority/query/fragment")
        path = parsed.path
        if target[7:].startswith("//"):
            path = path[1:]
        path = unquote(path)
    if not path or path == ":memory:":
        raise ValueError("SQLiteStore requires a durable file path, not an in-memory target")
    return Path(path)


def _sqlite_factory(target: str | Path, *, options: StoreOptions) -> CampaignStoreBackend:
    from research_swarm.swarm.store import SQLiteStore

    path = sqlite_path(target)
    assert path is not None
    return SQLiteStore(path, options=options)


class StoreRegistry:
    """Explicit, process-local factories; plugins are never imported from a target URL."""

    def __init__(self) -> None:
        self._factories: dict[str, StoreFactory] = {"sqlite": _sqlite_factory}
        self._lock = RLock()

    def register(self, scheme: str, factory: StoreFactory, *, replace: bool = False) -> None:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*", scheme):
            raise ValueError("Backend scheme must be a URI scheme name, without ://")
        if not callable(factory):
            raise TypeError("Store backend factory must be callable")
        scheme = scheme.lower()
        with self._lock:
            if scheme in self._factories and not replace:
                raise ValueError(f"Store backend {scheme!r} is already registered")
            self._factories[scheme] = factory

    def open(
        self, target: str | Path, *, options: StoreOptions | None = None
    ) -> CampaignStoreBackend:
        scheme = _scheme(target)
        with self._lock:
            factory = self._factories.get(scheme)
        if factory is None:
            # Never echo a URL: it may contain credentials.
            raise ValueError(
                f"No store backend registered for {scheme!r}. Install its shim and call "
                f"register_store_backend({scheme!r}, factory) before open_store()."
            )
        return factory(target, options=options if options is not None else StoreOptions())


_registry = StoreRegistry()


def register_store_backend(scheme: str, factory: StoreFactory, *, replace: bool = False) -> None:
    _registry.register(scheme, factory, replace=replace)


def open_store(target: str | Path, *, options: StoreOptions | None = None) -> CampaignStoreBackend:
    return _registry.open(target, options=options)
