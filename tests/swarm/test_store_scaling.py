"""Synthetic SQLite contention and persistence-boundary regressions."""

from __future__ import annotations

import asyncio
import math
import random
import sqlite3
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from typing import Any

import pytest

from research_swarm.swarm import db as database_module
from research_swarm.swarm import store as store_module
from research_swarm.swarm import store_backend
from research_swarm.swarm.command import run_spec
from research_swarm.swarm.db import SCHEMA_VERSION, connection, retry_busy
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import SwarmLoop
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.store_backend import (
    CampaignStoreBackend,
    HeartbeatUpdate,
    StoreOptions,
    StoreRegistry,
    open_store,
    register_store_backend,
)
from research_swarm.swarm.worker import WorkerLoop
from tests.swarm.test_store import spec, trial


@pytest.mark.parametrize("target_kind", ["path", "string", "url"])
def test_default_factory_and_protocol(tmp_path: Path, target_kind: str) -> None:
    path = tmp_path / "queue.sqlite"
    target = path if target_kind == "path" else str(path)
    if target_kind == "url":
        target = "sqlite:///" + str(path)
    store = open_store(target)
    assert isinstance(store, SQLiteStore)
    assert isinstance(store, CampaignStoreBackend)
    assert store.path == path
    store.create_campaign(spec())
    assert store.campaign_spec("test") == spec()
    with connection(path, read_only=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 1


def test_relative_and_literal_sqlite_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert isinstance(open_store("sqlite:///relative.sqlite"), SQLiteStore)
    assert (tmp_path / "relative.sqlite").is_file()
    assert isinstance(open_store(Path("literal:filename")), SQLiteStore)
    for target in ("sqlite:///:memory:", "sqlite:///%3Amemory%3A", ":memory:", Path(":memory:")):
        with pytest.raises(ValueError, match="durable file"):
            open_store(target)
    with pytest.raises(ValueError, match="without authority"):
        open_store("sqlite://remote/queue")


def test_registry_registration_and_safe_unknown_scheme(tmp_path: Path) -> None:
    registry = StoreRegistry()
    calls: list[tuple[str | Path, StoreOptions]] = []

    def factory(target: str | Path, *, options: StoreOptions) -> CampaignStoreBackend:
        calls.append((target, options))
        return SQLiteStore(tmp_path / "shim.sqlite", options=options)

    registry.register("postgres", factory)
    options = StoreOptions(busy_timeout_ms=123)
    opened = registry.open("postgres://example/campaign", options=options)
    assert isinstance(opened, CampaignStoreBackend)
    assert calls == [("postgres://example/campaign", options)]
    with pytest.raises(ValueError, match="already registered"):
        registry.register("postgres", factory)
    with pytest.raises(ValueError, match="URI scheme"):
        registry.register("bad://", factory)
    with pytest.raises(ValueError, match="register_store_backend") as caught:
        registry.open("postgresql://user:private-value@example/db")
    assert "private-value" not in str(caught.value)


class SyntheticBackend:
    def free_slots(self, spec: CampaignSpec) -> int:
        return spec.max_workers

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        return Result(attempt=attempt, status="ok", metrics={"loss": 1.0})


def backend_factory(spec: CampaignSpec) -> SyntheticBackend:
    return SyntheticBackend()


def test_registered_factory_is_used_by_campaign_and_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research_swarm.api.campaign import submit_candidate

    monkeypatch.setattr(store_backend, "_registry", StoreRegistry())
    calls: list[str | Path] = []

    def factory(target: str | Path, *, options: StoreOptions) -> CampaignStoreBackend:
        calls.append(target)
        return SQLiteStore(tmp_path / "shim.sqlite", options=options)

    register_store_backend("synthetic", factory)
    campaign = spec(
        max_trials=3,
        candidates=(Candidate(candidate_id="one"), Candidate(candidate_id="two")),
        backend="tests.swarm.test_store_scaling:backend_factory",
    )
    target = "synthetic://campaign"
    summary, code = run_spec(campaign, target)
    assert code == 0 and summary["attempts"] == 2
    assert submit_candidate(target, "test", {"candidate_id": "three"})["accepted"]
    summary, code = run_spec(campaign, target)
    assert code == 0 and summary["attempts"] == 3
    assert calls == [target, target, target]


@pytest.mark.parametrize(
    "values",
    [
        {"busy_timeout_ms": -1},
        {"write_retry_attempts": -1},
        {"cache_size_kib": True},
        {"checkpoint_every_n_results": 0},
        {"heartbeat_min_interval_seconds": math.inf},
        {"checkpoint_min_interval_seconds": math.nan},
        {"batched_heartbeats": 1},
    ],
)
def test_options_reject_invalid_tuning(values: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        StoreOptions(**values)


def test_options_apply_per_connection_and_can_be_disabled(tmp_path: Path) -> None:
    path = tmp_path / "pragmas.sqlite"
    options = StoreOptions(busy_timeout_ms=42, wal_autocheckpoint=7, cache_size_kib=256)
    with connection(path, schema="queue", options=options) as db:
        for pragma, expected in (
            ("busy_timeout", 42),
            ("wal_autocheckpoint", 7),
            ("cache_size", -256),
            ("temp_store", 2),
        ):
            assert db.execute(f"PRAGMA {pragma}").fetchone()[0] == expected
    disabled = StoreOptions(temp_store_memory=False, cache_size_kib=0, wal_autocheckpoint=0)
    with connection(path, options=disabled) as db:
        assert db.execute("PRAGMA temp_store").fetchone()[0] == 0
        assert db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
        assert db.execute("PRAGMA cache_size").fetchone()[0] != -16_384


def _claimed(tmp_path: Path, options: StoreOptions | None = None) -> tuple[SQLiteStore, Attempt]:
    store = SQLiteStore(tmp_path / "queue.sqlite", options=options)
    store.create_campaign(spec())
    store.submit(trial(0))
    attempt = store.claim("test", "worker")
    assert attempt is not None
    return store, attempt


def test_real_busy_lock_retries_before_report_and_commits_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, attempt = _claimed(tmp_path, StoreOptions(busy_timeout_ms=0, write_retry_attempts=5))
    result = Result(attempt=attempt, status="ok")
    busy, release = Event(), Event()
    delays: list[float] = []

    def backoff(delay: float) -> None:
        delays.append(delay)
        busy.set()
        assert release.wait(5)

    monkeypatch.setattr(database_module.time, "sleep", backoff)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with connection(store.path, write=True):
                future = pool.submit(store.report, result)
                assert busy.wait(5), "writer did not encounter the held SQLite lock"
                assert store.results("test") == []
        finally:
            release.set()
        assert future.result(timeout=5)
    assert len(delays) == 1 and 0.005 <= delays[0] <= 0.01
    assert store.results("test") == [result]
    assert not store.report(result)


def test_busy_exhaustion_and_transaction_body_are_not_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, attempt = _claimed(tmp_path, StoreOptions(busy_timeout_ms=0, write_retry_attempts=2))
    delays: list[float] = []
    monkeypatch.setattr(database_module.time, "sleep", delays.append)
    rng_state = random.getstate()
    with connection(store.path, write=True), pytest.raises(sqlite3.OperationalError) as caught:
        store.report(Result(attempt=attempt, status="ok"))
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert random.getstate() == rng_state
    assert len(delays) == 2 and store.results("test") == []
    entered = 0
    with (
        pytest.raises(sqlite3.OperationalError, match="body failure"),
        connection(store.path, write=True, options=store.options) as db,
    ):
        entered += 1
        db.execute("UPDATE swarm_attempts SET cost=99")
        raise sqlite3.OperationalError("body failure")
    with connection(store.path) as db:
        assert db.execute("SELECT cost FROM swarm_attempts").fetchone()[0] == 0
    assert entered == 1
    calls = 0

    def non_busy() -> None:
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("not a transient busy error")

    with pytest.raises(sqlite3.OperationalError, match="not a transient"):
        retry_busy(non_busy)
    assert calls == 1


def test_twenty_four_independent_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "stress.sqlite"
    options = StoreOptions(busy_timeout_ms=5, write_retry_attempts=30)
    store = SQLiteStore(path, options=options)
    store.create_campaign(spec(max_workers=24, max_trials=96, max_attempts=1))
    for n in range(96):
        store.submit(trial(n))
    barrier = Barrier(24)
    mutex = Lock()
    busy_count = 0
    original = database_module.retry_busy

    def counted(operation: Any, *, attempts: int = 5) -> Any:
        def observed() -> Any:
            nonlocal busy_count
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
                    with mutex:
                        busy_count += 1
                raise

        return original(observed, attempts=attempts)

    monkeypatch.setattr(database_module, "retry_busy", counted)

    def work(index: int) -> list[str]:
        local = SQLiteStore(path, options=options)
        barrier.wait(timeout=15)
        completed: list[str] = []
        while (attempt := local.claim("test", f"worker-{index}")) is not None:
            assert local.heartbeat(attempt.attempt_id)
            assert local.heartbeat(attempt.attempt_id)
            assert local.heartbeat(attempt.attempt_id, cost=0.25)
            assert local.report(Result(attempt=attempt, status="ok", metrics={"loss": 1.0}))
            completed.append(attempt.trial.trial_id)
        return completed

    with ThreadPoolExecutor(max_workers=24) as pool:
        completed = [item for batch in pool.map(work, range(24)) for item in batch]
    assert len(completed) == len(set(completed)) == 96
    assert len(store.results("test")) == 96 and store.queue_depth("test") == (0, 0)
    with connection(path, read_only=True) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert (
            db.execute("SELECT count(*) FROM swarm_events WHERE kind='finished'").fetchone()[0]
            == 96
        )
    print(
        f"24 threads, 96 terminal results, {busy_count} observed SQLITE_BUSY retries, 0 unhandled"
    )


@pytest.mark.parametrize("batched", [True, False])
def test_heartbeat_write_counts_cost_progress_force_and_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batched: bool
) -> None:
    now = 1000.0
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: now))
    store, attempt = _claimed(tmp_path, StoreOptions(batched_heartbeats=batched))
    writes: list[str] = []

    @contextmanager
    def traced(*args: Any, **kwargs: Any) -> Iterator[sqlite3.Connection]:
        with connection(*args, **kwargs) as db:
            db.set_trace_callback(
                lambda sql: (
                    writes.append(sql)
                    if sql.startswith("UPDATE swarm_attempts SET heartbeat_at")
                    else None
                )
            )
            yield db

    monkeypatch.setattr(store_module, "connection", traced)
    now = 1001.0
    assert store.heartbeat(attempt.attempt_id)
    now += 0.1
    assert store.heartbeat(attempt.attempt_id)
    assert len(writes) == (1 if batched else 2)
    now += 0.1
    assert store.heartbeat(attempt.attempt_id, cost=1)
    now += 0.1
    assert store.heartbeat(attempt.attempt_id, cost=1, force=True)
    now += 0.1
    assert store.heartbeat(attempt.attempt_id, cost=1, progress="step-1")
    now += 0.1
    assert store.heartbeat(attempt.attempt_id, cost=1, progress="step-1")
    assert len(writes) == (4 if batched else 6)
    now += 2.1
    assert store.heartbeat(attempt.attempt_id, cost=1, progress="step-1")
    assert len(writes) == (5 if batched else 7)
    with pytest.raises(ValueError, match="Cost"):
        store.heartbeat(attempt.attempt_id, cost=math.nan)
    other = SQLiteStore(store.path)
    assert other.requeue_expired("test", now + 1) == 1
    assert not store.heartbeat(attempt.attempt_id, cost=1, progress="step-1")


def test_batch_heartbeats_share_transaction_and_rollback_together(tmp_path: Path) -> None:
    store, first = _claimed(tmp_path)
    store.submit(trial(1))
    second = store.claim("test", "second")
    assert second
    updates = [HeartbeatUpdate(first.attempt_id, 1), HeartbeatUpdate(second.attempt_id, 2)]
    with connection(store.path, write=True) as db:
        db.execute(
            "CREATE TRIGGER reject_heartbeat BEFORE UPDATE ON swarm_attempts "
            "WHEN NEW.cost=2 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
        store.batch_heartbeat(updates)
    with connection(store.path, write=True) as db:
        assert list(db.execute("SELECT cost FROM swarm_attempts"))[0][0] == 0
        db.execute("DROP TRIGGER reject_heartbeat")
    assert store.batch_heartbeat(updates) == {first.attempt_id: True, second.attempt_id: True}
    assert store.batch_heartbeat([HeartbeatUpdate("absent")]) == {"absent": False}
    assert store.batch_heartbeat([]) == {}
    with pytest.raises(ValueError, match="distinct"):
        store.batch_heartbeat([updates[0], updates[0]])


async def test_tiny_worker_lease_is_not_debounced_past_renewal(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "lease.sqlite")
    campaign = spec(max_trials=1)
    store.create_campaign(campaign)
    store.submit(trial(0))
    started = asyncio.Event()

    class SlowBackend(SyntheticBackend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            started.set()
            await asyncio.sleep(0.4)
            return await super().execute(spec, attempt)

    worker = WorkerLoop(
        store, SlowBackend(), "worker", heartbeat_seconds=0.01, lost_after_seconds=0.15
    )
    other = SQLiteStore(store.path)
    task = asyncio.create_task(worker.run_once(campaign))
    try:
        await asyncio.wait_for(started.wait(), 5)
        while not task.done():
            assert other.requeue_expired("test", time.time() - 0.15) == 0
            await asyncio.sleep(0.01)
        assert await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [result.status for result in store.results("test")] == ["ok"]


class BurstProposer:
    def __init__(self) -> None:
        self.count = 0
        self.asks = 0

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        self.asks += 1
        return [Candidate(candidate_id=f"candidate-{i}") for i in range(k)]

    def tell(self, result: Result) -> None:
        self.count += 1

    def checkpoint_state(self) -> dict[str, Any]:
        return {"result_count": self.count, "asks": self.asks}

    def restore_state(self, state: dict[str, Any]) -> None:
        self.count, self.asks = state["result_count"], state["asks"]


class FailedBackend(SyntheticBackend):
    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        return Result(attempt=attempt, status="failed")


def _prefixes(path: Path) -> list[int]:
    with connection(path) as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT json_extract(payload,'$.result_count') FROM swarm_events "
                "WHERE kind='search_checkpoint' ORDER BY id"
            )
        ]


@pytest.mark.parametrize("cadenced", [True, False])
async def test_checkpoint_cadence_completion_and_resume(tmp_path: Path, cadenced: bool) -> None:
    options = StoreOptions(cadenced_checkpoints=cadenced, checkpoint_min_interval_seconds=3600)
    store = SQLiteStore(tmp_path / "memory.sqlite", options=options)
    campaign = spec(max_trials=12, max_workers=12, max_attempts=1)
    proposer, backend = BurstProposer(), FailedBackend()
    summary = await SwarmLoop(
        campaign, store, backend, WorkerLoop(store, backend, "worker"), proposer=proposer
    ).run()
    assert summary.attempts == 12
    assert store.search_checkpoint("test") == proposer.checkpoint_state()
    expected = [0, 5, 10, 12] if cadenced else list(range(13))
    assert _prefixes(store.path) == expected
    resumed = BurstProposer()
    reopened = SQLiteStore(store.path, options=options)
    await SwarmLoop(
        campaign, reopened, backend, WorkerLoop(reopened, backend, "resumed"), proposer=resumed
    ).run()
    assert resumed.checkpoint_state() == proposer.checkpoint_state()
    assert _prefixes(store.path) == expected


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_checkpoint_flush_on_callback_failure_replays_durable_tail(
    tmp_path: Path, error_type: type[BaseException]
) -> None:
    options = StoreOptions(checkpoint_every_n_results=100, checkpoint_min_interval_seconds=3600)
    store = SQLiteStore(tmp_path / "interrupted.sqlite", options=options)
    campaign = spec(max_trials=12, max_workers=12, max_attempts=1)
    proposer, backend = BurstProposer(), FailedBackend()

    def interrupted(result: Result, best: Any, observed: int, total: int) -> None:
        if observed == 3:
            raise error_type("pause")

    loop = SwarmLoop(
        campaign,
        store,
        backend,
        WorkerLoop(store, backend, "worker"),
        proposer=proposer,
        on_result=interrupted,
    )
    with pytest.raises(error_type, match="pause"):
        await loop.run()
    assert store.search_checkpoint("test") == {"result_count": 3, "asks": 1}
    resumed = BurstProposer()
    await SwarmLoop(
        campaign, store, backend, WorkerLoop(store, backend, "resumed"), proposer=resumed
    ).run()
    assert resumed.count == 12
    assert store.search_checkpoint("test") == resumed.checkpoint_state()


async def test_selection_and_explicit_flush_bypass_cadence(tmp_path: Path) -> None:
    options = StoreOptions(checkpoint_every_n_results=100, checkpoint_min_interval_seconds=3600)

    class SelectionStore(SQLiteStore):
        def select(
            self,
            campaign_id: str,
            trial_id: str,
            *,
            score: float | None = None,
            replicates: int = 1,
        ) -> None:
            checkpoint = self.search_checkpoint(campaign_id)
            assert checkpoint and checkpoint["result_count"] >= 1
            super().select(campaign_id, trial_id, score=score, replicates=replicates)

    store = SelectionStore(tmp_path / "selection.sqlite", options=options)
    campaign, proposer, backend = spec(max_trials=2), BurstProposer(), SyntheticBackend()
    loop = SwarmLoop(
        campaign, store, backend, WorkerLoop(store, backend, "worker"), proposer=proposer
    )
    await loop.run()
    assert 1 in _prefixes(store.path)
    proposer.asks += 1
    loop.flush_search_checkpoint()
    assert store.search_checkpoint("test") == proposer.checkpoint_state()


def test_checkpoint_interval_is_an_independent_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research_swarm.swarm import loop as loop_module

    now = 0.0
    monkeypatch.setattr(loop_module, "monotonic", lambda: now)
    store = SQLiteStore(tmp_path / "interval.sqlite")
    campaign, proposer, backend = spec(), BurstProposer(), SyntheticBackend()
    store.create_campaign(campaign)
    loop = SwarmLoop(
        campaign, store, backend, WorkerLoop(store, backend, "worker"), proposer=proposer
    )
    loop._checkpoint_search(proposer)
    assert store.search_checkpoint("test") is None
    now = 5.0
    loop._checkpoint_search(proposer)
    assert store.search_checkpoint("test") == proposer.checkpoint_state()


@pytest.mark.parametrize("stage", ["restore_state", "restore_trials", "tell"])
async def test_partial_plugin_state_never_replaces_valid_checkpoint(
    tmp_path: Path, stage: str
) -> None:
    store = SQLiteStore(tmp_path / "restore.sqlite")
    campaign = spec(max_trials=2, max_workers=1, max_attempts=1)
    store.create_campaign(campaign)
    store.submit(trial(20))
    first = store.claim("test", "worker")
    assert first and store.report(Result(attempt=first, status="failed"))
    saved = {"result_count": 1, "asks": 1}
    store.record_search_checkpoint("test", saved)

    class Broken(BurstProposer):
        def restore_state(self, state: dict[str, Any]) -> None:
            super().restore_state(state)
            if stage == "restore_state":
                self.count = 999
                raise ValueError("partial plugin update")

        def restore_trials(self, trials: Any) -> None:
            if stage == "restore_trials":
                self.count = 999
                raise ValueError("partial plugin update")

        def tell(self, result: Result) -> None:
            super().tell(result)
            if stage == "tell" and self.count == 2:
                self.count = 999
                raise ValueError("partial plugin update")

    backend = FailedBackend()
    with pytest.raises(ValueError, match="partial plugin update"):
        await SwarmLoop(
            campaign, store, backend, WorkerLoop(store, backend, "worker"), proposer=Broken()
        ).run()
    checkpoint = store.search_checkpoint("test")
    assert checkpoint and checkpoint["result_count"] == 1
    assert len(store.results("test")) == (2 if stage == "tell" else 1)


async def test_resumed_selection_has_a_durable_checkpoint(tmp_path: Path) -> None:
    class SelectionStore(SQLiteStore):
        def select(
            self,
            campaign_id: str,
            trial_id: str,
            *,
            score: float | None = None,
            replicates: int = 1,
        ) -> None:
            assert self.search_checkpoint(campaign_id) == {"result_count": 1, "asks": 0}
            super().select(campaign_id, trial_id, score=score, replicates=replicates)

    store, campaign = SelectionStore(tmp_path / "resumed.sqlite"), spec(max_trials=1)
    store.create_campaign(campaign)
    store.submit(trial(0))
    attempt = store.claim("test", "prior")
    assert attempt and store.report(Result(attempt=attempt, status="ok", metrics={"loss": 1.0}))
    backend = SyntheticBackend()
    await SwarmLoop(
        campaign, store, backend, WorkerLoop(store, backend, "worker"), proposer=BurstProposer()
    ).run()
