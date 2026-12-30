"""Wire a YAML campaign to its execution and search plugins."""

from __future__ import annotations

import asyncio
import importlib
import inspect
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

from research_swarm.swarm.backends.local import from_spec as local_backend
from research_swarm.swarm.canonical import MAX_SAFE_INTEGER
from research_swarm.swarm.interfaces import Backend, CampaignSpec, Proposer, Result, Worker
from research_swarm.swarm.loop import QueueProposer, SwarmLoop, candidate_key
from research_swarm.swarm.population import Ranked
from research_swarm.swarm.report import _read
from research_swarm.swarm.spec import load_spec, validate_seed
from research_swarm.swarm.store_backend import StoreOptions, open_store, sqlite_path
from research_swarm.swarm.verifier import from_spec as verifier_from_spec
from research_swarm.swarm.worker import from_spec


def _factory(name: str) -> Callable[..., Any]:
    module, separator, attribute = name.partition(":")
    if not module or not separator or not attribute.isidentifier():
        raise ValueError(f"Expected a module:factory name, got {name!r}")
    try:
        implementation = getattr(importlib.import_module(module), attribute)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"Cannot load campaign factory {name!r}") from exc
    if not callable(implementation):
        raise ValueError(f"Campaign factory {name!r} must be callable")
    return cast(Callable[..., Any], implementation)


def campaign_backend(spec: CampaignSpec) -> Backend:
    if spec.backend:
        return cast(Backend, _factory(spec.backend)(spec))
    return local_backend(spec)


def _check_archived_seeds(database: Path, campaign_id: str) -> None:
    if not database.is_file():
        return
    with _read(database) as db:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='swarm_trials'"
        ).fetchone():
            row = db.execute(
                "SELECT seed FROM swarm_trials WHERE campaign_id=? "
                "AND (typeof(seed) != 'integer' OR seed NOT BETWEEN ? AND ?) LIMIT 1",
                (campaign_id, -MAX_SAFE_INTEGER, MAX_SAFE_INTEGER),
            ).fetchone()
            if row is not None:
                validate_seed(row[0])


def _incremental_archive_index(spec: CampaignSpec) -> bool:
    raw_opt_search = spec.options.get("search")
    if raw_opt_search is not None and not isinstance(raw_opt_search, dict):
        raise ValueError("options.search must be a mapping")
    merged = {**spec.search, **(raw_opt_search or {})}
    value = merged.get("incremental_archive_index", True)
    if not isinstance(value, bool):
        raise ValueError("search.incremental_archive_index must be a boolean")
    return value


async def run_spec_async(
    spec: CampaignSpec,
    database: str | Path,
    *,
    retry_exhausted: bool = False,
    allow_budget_extension: bool = False,
    on_result: Callable[[Result, Ranked | None, int, int | None], None] | None = None,
    store_options: StoreOptions | None = None,
) -> tuple[dict[str, Any], int]:
    if spec.proposer == "queue" and not spec.wait_for_candidates:
        spec = replace(spec, wait_for_candidates=True)
    local_path = sqlite_path(database)
    if local_path is not None:
        _check_archived_seeds(local_path, spec.campaign_id)
    backend = campaign_backend(spec)
    if local_path is not None:
        local_path.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(database, options=store_options)
    worker: Worker
    if spec.worker:
        worker = _factory(spec.worker)(spec, store, backend)
    else:
        worker = from_spec(spec, store, backend)
    proposer: Proposer | None
    if spec.proposer == "queue":
        proposer = QueueProposer()
    elif spec.proposer:
        proposer = _factory(spec.proposer)(spec)
    else:
        proposer = None
    verifier = verifier_from_spec(spec) if spec.verify else None
    loop = SwarmLoop(
        spec,
        store,
        backend,
        worker,
        proposer=proposer,
        selection=_factory(spec.selection_policy)(spec) if spec.selection_policy else None,
        panels=_factory(spec.panel_policy)(spec) if spec.panel_policy else None,
        verifier=verifier,
        on_result=on_result,
        options=store_options,
        incremental_index=_incremental_archive_index(spec),
    )

    try:
        summary = await loop.run(
            retry_exhausted=retry_exhausted, allow_budget_extension=allow_budget_extension
        )
    finally:
        close = getattr(backend, "close", None)
        if callable(close):
            closed = close()
            if inspect.isawaitable(closed):
                await closed

    report = asdict(summary)
    read_score = getattr(loop.panels, "confirmed_score", None)
    report["confirmed_score"] = (
        read_score(candidate_key(summary.selected.result.attempt.trial.candidate))
        if summary.selected and read_score is not None
        else None
    )
    return report, 0 if summary.selected and summary.reason != "dispatch_unavailable" else 3


def run_spec(
    spec: CampaignSpec,
    database: str | Path,
    *,
    retry_exhausted: bool = False,
    allow_budget_extension: bool = False,
    on_result: Callable[[Result, Ranked | None, int, int | None], None] | None = None,
    store_options: StoreOptions | None = None,
) -> tuple[dict[str, Any], int]:
    return asyncio.run(
        run_spec_async(
            spec,
            database,
            retry_exhausted=retry_exhausted,
            allow_budget_extension=allow_budget_extension,
            on_result=on_result,
            store_options=store_options,
        )
    )


def run_campaign(
    path: Path,
    database: str | Path,
    *,
    retry_exhausted: bool = False,
    allow_budget_extension: bool = False,
    on_result: Callable[[Result, Ranked | None, int, int | None], None] | None = None,
    store_options: StoreOptions | None = None,
) -> tuple[dict[str, Any], int]:
    return run_spec(
        load_spec(path),
        database,
        retry_exhausted=retry_exhausted,
        allow_budget_extension=allow_budget_extension,
        on_result=on_result,
        store_options=store_options,
    )
