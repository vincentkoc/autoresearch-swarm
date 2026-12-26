"""Tests for persistent LLM proposer usage accounting and max_cost enforcement."""

from __future__ import annotations

import io
import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from research_swarm.swarm.cli_ux import campaign_status, render_status, watch_campaign
from research_swarm.swarm.db import SCHEMA_VERSION, connection, read_proposer_usage
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.loop import SwarmLoop
from research_swarm.swarm.operators.providers import UsageTotals
from research_swarm.swarm.report import CampaignReader, capture
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop


def _spec(**overrides: Any) -> CampaignSpec:
    defaults: dict[str, Any] = {
        "campaign_id": "usage-camp",
        "metric": "loss",
        "direction": "minimize",
        "evaluation_mode": "smoke",
        "command": ("echo", "ok"),
        "max_trials": 5,
        "max_workers": 1,
        "max_attempts": 1,
        "price_per_hour": 0.0,
        "price_per_million_input_tokens": 1000.0,
        "price_per_million_output_tokens": 2000.0,
    }
    defaults.update(overrides)
    return CampaignSpec(**defaults)


def _trial(index: int, *, campaign_id: str = "usage-camp") -> Trial:
    return Trial(
        trial_id=f"{campaign_id}-{index}",
        campaign_id=campaign_id,
        candidate=Candidate(candidate_id=f"cand-{index}", operator="llm-text-rewrite"),
        seed=0,
        fidelity=1.0,
    )


class _DummyBackend:
    def __init__(self, *, score_fn: Any = None, cost: float = 0.0) -> None:
        self._score_fn = score_fn or (lambda attempt: 1.0)
        self._cost = cost
        self.executed: list[str] = []

    def free_slots(self, spec: CampaignSpec) -> int:
        return spec.max_workers

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        self.executed.append(attempt.trial.candidate.candidate_id)
        return Result(
            attempt=attempt,
            status="ok",
            metrics={spec.metric: float(self._score_fn(attempt))},
            cost=self._cost,
        )


class _ScriptedProposer:
    """Proposer with explicit UsageTotals deltas per ask call."""

    def __init__(self, script: Sequence[tuple[list[Candidate], int, int]]) -> None:
        self._script = list(script)
        self.usage = UsageTotals()
        self.asks = 0

    def proposer_usage(self) -> dict[str, int]:
        return self.usage.to_dict()

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        self.asks += 1
        if not self._script:
            return ()
        candidates, in_tok, out_tok = self._script.pop(0)
        if in_tok or out_tok:
            self.usage.record(requests=1, input_tokens=in_tok, output_tokens=out_tok)
        return candidates[:k]

    def tell(self, result: Result) -> None:
        return


def test_six_table_schema_and_old_v1_v0_db_migration(tmp_path: Path) -> None:
    # 1. Fresh DB keeps the exact 6-table schema and has proposer_usage column.
    fresh = tmp_path / "fresh.sqlite"
    store = SQLiteStore(fresh)
    store.create_campaign(_spec())
    with connection(fresh, read_only=True) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert tables - {"sqlite_sequence"} == {
            "swarm_projects",
            "swarm_campaigns",
            "swarm_candidates",
            "swarm_trials",
            "swarm_attempts",
            "swarm_events",
        }
        cols = {row["name"] for row in db.execute("PRAGMA table_info(swarm_events)")}
        assert "proposer_usage" in cols

    # 2. Simulate an existing v1 database created before proposer_usage existed.
    v1_old = tmp_path / "v1_old.sqlite"
    SQLiteStore(v1_old).create_campaign(_spec())
    with sqlite3.connect(v1_old) as db:
        db.execute("ALTER TABLE swarm_events DROP COLUMN proposer_usage")
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        cols_before = {row[1] for row in db.execute("PRAGMA table_info(swarm_events)")}
        assert "proposer_usage" not in cols_before

    # Read-only inspection on pre-migration v1 DB returns zero usage without mutating it.
    with connection(v1_old, read_only=True) as db:
        assert read_proposer_usage(db, "usage-camp") == {
            "requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
        }
        cols_ro = {row["name"] for row in db.execute("PRAGMA table_info(swarm_events)")}
        assert "proposer_usage" not in cols_ro

    # Reopening via SQLiteStore migrates v1 DB in-place while preserving 6 tables.
    migrated = SQLiteStore(v1_old)
    migrated.record_proposer_usage(
        "usage-camp", requests=2, input_tokens=150, output_tokens=50, cost=0.25
    )
    assert migrated.proposer_usage("usage-camp") == {
        "requests": 2,
        "input_tokens": 150,
        "output_tokens": 50,
        "cost": 0.25,
    }
    with connection(v1_old, read_only=True) as db:
        tables_v1 = {
            row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        assert tables_v1 - {"sqlite_sequence"} == {
            "swarm_projects",
            "swarm_campaigns",
            "swarm_candidates",
            "swarm_trials",
            "swarm_attempts",
            "swarm_events",
        }

    # 3. Unversioned v0 DB without proposer_usage also migrates cleanly.
    v0_old = tmp_path / "v0_old.sqlite"
    SQLiteStore(v0_old).create_campaign(_spec())
    with sqlite3.connect(v0_old) as db:
        db.execute("PRAGMA user_version=0")
        db.execute("ALTER TABLE swarm_events DROP COLUMN proposer_usage")
    reopened_v0 = SQLiteStore(v0_old)
    reopened_v0.record_proposer_usage(
        "usage-camp", requests=1, input_tokens=10, output_tokens=5, cost=0.02
    )
    assert reopened_v0.proposer_usage("usage-camp")["requests"] == 1


def test_store_record_and_sum_proposer_usage_and_validation(tmp_path: Path) -> None:
    db_path = tmp_path / "queue.sqlite"
    store = SQLiteStore(db_path)
    store.create_campaign(_spec(campaign_id="camp-a"))
    store.create_campaign(_spec(campaign_id="camp-b"))

    assert store.proposer_usage("camp-a") == {
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost": 0.0,
    }

    store.record_proposer_usage("camp-a", requests=1, input_tokens=100, output_tokens=25, cost=0.1)
    store.record_proposer_usage("camp-a", requests=2, input_tokens=250, output_tokens=75, cost=0.2)
    store.record_proposer_usage("camp-b", requests=5, input_tokens=999, output_tokens=111, cost=1.5)

    # Exact Decimal summation avoids 0.1 + 0.2 == 0.30000000000000004 drift.
    assert store.proposer_usage("camp-a") == {
        "requests": 3,
        "input_tokens": 350,
        "output_tokens": 100,
        "cost": 0.3,
    }
    assert store.proposer_usage("camp-b") == {
        "requests": 5,
        "input_tokens": 999,
        "output_tokens": 111,
        "cost": 1.5,
    }

    # Zero-delta call writes no new event row.
    with connection(db_path, read_only=True) as db:
        before = db.execute("SELECT COUNT(*) FROM swarm_events").fetchone()[0]
    store.record_proposer_usage("camp-a", requests=0, input_tokens=0, output_tokens=0, cost=0.0)
    with connection(db_path, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM swarm_events").fetchone()[0] == before

    with pytest.raises(ValueError, match="Unknown campaign"):
        store.record_proposer_usage(
            "missing", requests=1, input_tokens=1, output_tokens=1, cost=0.0
        )
    with pytest.raises(ValueError, match="non-negative integer"):
        store.record_proposer_usage("camp-a", requests=-1, input_tokens=0, output_tokens=0)
    with pytest.raises(ValueError, match="non-negative integer"):
        store.record_proposer_usage("camp-a", requests=True, input_tokens=0, output_tokens=0)
    with pytest.raises(ValueError, match="Cost must be finite"):
        store.record_proposer_usage(
            "camp-a", requests=1, input_tokens=0, output_tokens=0, cost=-0.1
        )


def test_claim_enforces_max_cost_including_persisted_proposer_cost(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "budget.sqlite")
    store.create_campaign(_spec(max_cost=1.0))
    store.submit(_trial(1))
    store.submit(_trial(2))

    # First attempt spends 0.40.
    attempt1 = store.claim("usage-camp", "w1", reserve_cost=0.40)
    assert attempt1 is not None
    assert store.report(Result(attempt=attempt1, status="ok", metrics={"loss": 0.5}, cost=0.40))

    # Persisted proposer cost adds 0.35 -> total committed spend = 0.75, remaining = 0.25.
    store.record_proposer_usage(
        "usage-camp", requests=2, input_tokens=350, output_tokens=0, cost=0.35
    )
    assert store.spent_cost("usage-camp") == 0.75

    # Trial 2 needing reserve 0.30 is refused because 0.75 + 0.30 > 1.00.
    assert store.claim("usage-camp", "w1", reserve_cost=0.30) is None
    # Trial 2 needing exact remaining 0.25 is admitted.
    attempt2 = store.claim("usage-camp", "w1", reserve_cost=0.25)
    assert attempt2 is not None
    assert store.report(Result(attempt=attempt2, status="ok", metrics={"loss": 0.3}, cost=0.25))

    # Overspending via proposer blocks even zero-reserve claims.
    store.submit(_trial(3))
    store.record_proposer_usage(
        "usage-camp", requests=1, input_tokens=10, output_tokens=0, cost=0.01
    )
    assert store.claim("usage-camp", "w1", reserve_cost=0.0) is None


@pytest.mark.asyncio
async def test_swarm_loop_persists_deltas_and_preserves_totals_across_restart(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "resume.sqlite"
    spec = _spec(
        campaign_id="resume-camp",
        max_trials=3,
        price_per_million_input_tokens=1000.0,
        price_per_million_output_tokens=2000.0,
    )

    # Process 1: runs 2 LLM asks (200 in / 50 out, then 100 in / 25 out), then stops exhausted.
    store1 = SQLiteStore(db_path)
    backend1 = _DummyBackend()
    worker1 = WorkerLoop(store1, backend1, "w1")
    proposer1 = _ScriptedProposer(
        [
            ([Candidate(candidate_id="c1", operator="llm-text-rewrite")], 200, 50),
            ([Candidate(candidate_id="c2", operator="llm-text-rewrite")], 100, 25),
        ]
    )
    summary1 = await SwarmLoop(spec, store1, backend1, worker1, proposer=proposer1).run()
    assert summary1.reason == "exhausted"
    assert summary1.trials == 2
    assert summary1.proposer_usage == {"requests": 2, "input_tokens": 300, "output_tokens": 75}
    # Expected cost = (1000 * 300 + 2000 * 75) / 1_000_000 = 0.45
    assert store1.proposer_usage("resume-camp") == {
        "requests": 2,
        "input_tokens": 300,
        "output_tokens": 75,
        "cost": pytest.approx(0.45),
    }

    # Process 2 (simulated restart with fresh SQLiteStore and fresh proposer at 0 in-memory usage).
    store2 = SQLiteStore(db_path)
    backend2 = _DummyBackend()
    worker2 = WorkerLoop(store2, backend2, "w2")
    proposer2 = _ScriptedProposer(
        [
            ([Candidate(candidate_id="c3", operator="llm-text-rewrite")], 50, 25),
        ]
    )
    summary2 = await SwarmLoop(spec, store2, backend2, worker2, proposer=proposer2).run(
        retry_exhausted=True
    )
    assert summary2.reason == "trial_limit"
    assert summary2.trials == 3
    # Cumulative across Process 1 + Process 2!
    assert summary2.proposer_usage == {"requests": 3, "input_tokens": 350, "output_tokens": 100}
    # Expected cost = 0.45 + (1000 * 50 + 2000 * 25) / 1_000_000 = 0.45 + 0.10 = 0.55
    assert store2.proposer_usage("resume-camp") == {
        "requests": 3,
        "input_tokens": 350,
        "output_tokens": 100,
        "cost": pytest.approx(0.55),
    }

    # Process 3: completed campaign writes zero extra events and keeps cumulative usage.
    with connection(db_path, read_only=True) as db:
        events_before = db.execute("SELECT COUNT(*) FROM swarm_events").fetchone()[0]
    store3 = SQLiteStore(db_path)
    summary3 = await SwarmLoop(
        spec, store3, _DummyBackend(), WorkerLoop(store3, _DummyBackend(), "w3")
    ).run()
    assert summary3.reason == "trial_limit"
    assert summary3.proposer_usage == {"requests": 3, "input_tokens": 350, "output_tokens": 100}
    with connection(db_path, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM swarm_events").fetchone()[0] == events_before


@pytest.mark.asyncio
async def test_swarm_loop_stops_on_max_cost_from_proposer_spend(tmp_path: Path) -> None:
    # Case 1: Proposer hits exact max_cost on ask #1 -> trial 1 finishes, ask #2 is never made.
    db_exact = tmp_path / "exact.sqlite"
    spec_exact = _spec(
        campaign_id="exact-cap",
        max_trials=5,
        max_cost=0.10,
        price_per_hour=0.0,
        price_per_million_input_tokens=1000.0,
        price_per_million_output_tokens=0.0,
    )
    store = SQLiteStore(db_exact)
    backend = _DummyBackend()
    worker = WorkerLoop(store, backend, "w1")
    proposer = _ScriptedProposer(
        [
            ([Candidate(candidate_id="c1", operator="llm-text-rewrite")], 100, 0),  # $0.10
            ([Candidate(candidate_id="c2", operator="llm-text-rewrite")], 100, 0),  # must not run
        ]
    )
    summary = await SwarmLoop(spec_exact, store, backend, worker, proposer=proposer).run()
    assert summary.reason == "cost_limit"
    assert proposer.asks == 1
    assert summary.trials == 1
    assert summary.attempts == 1
    assert summary.proposer_usage == {"requests": 1, "input_tokens": 100, "output_tokens": 0}
    assert store.proposer_usage("exact-cap")["cost"] == pytest.approx(0.10)

    # Resuming an already-cost-exhausted campaign makes zero proposer calls.
    proposer_resume = _ScriptedProposer(
        [([Candidate(candidate_id="c3", operator="llm-text-rewrite")], 100, 0)]
    )
    resumed = await SwarmLoop(
        spec_exact, SQLiteStore(db_exact), backend, worker, proposer=proposer_resume
    ).run()
    assert resumed.reason == "cost_limit"
    assert proposer_resume.asks == 0
    assert resumed.proposer_usage == {"requests": 1, "input_tokens": 100, "output_tokens": 0}

    # Case 2: Proposer overshoots max_cost on ask #2 -> claim() blocks trial 2 and exits.
    db_over = tmp_path / "over.sqlite"
    spec_over = replace(spec_exact, campaign_id="over-cap")
    store_over = SQLiteStore(db_over)
    backend_over = _DummyBackend()
    worker_over = WorkerLoop(store_over, backend_over, "w1")
    proposer_over = _ScriptedProposer(
        [
            ([Candidate(candidate_id="c1", operator="llm-text-rewrite")], 60, 0),  # $0.06
            ([Candidate(candidate_id="c2", operator="llm-text-rewrite")], 50, 0),  # +$0.05 = $0.11
            ([Candidate(candidate_id="c3", operator="llm-text-rewrite")], 50, 0),  # must not run
        ]
    )
    summary_over = await SwarmLoop(
        spec_over, store_over, backend_over, worker_over, proposer=proposer_over
    ).run()
    assert summary_over.reason == "cost_limit"
    assert proposer_over.asks == 2
    assert backend_over.executed == ["c1"]
    assert summary_over.attempts == 1
    assert store_over.proposer_usage("over-cap")["cost"] == pytest.approx(0.11)


@pytest.mark.asyncio
async def test_swarm_loop_falls_back_to_in_memory_usage_for_fake_store() -> None:
    class _InMemoryStore:
        def __init__(self) -> None:
            self._trials: list[Trial] = []
            self._results: list[Result] = []
            self._incumbent: tuple[str, float | None, int] | None = None

        def create_campaign(self, spec: CampaignSpec) -> None:
            return

        def deadline(self, campaign_id: str) -> float | None:
            return None

        def submit(self, trial: Trial) -> bool:
            if any(t.trial_id == trial.trial_id for t in self._trials):
                return False
            self._trials.append(trial)
            return True

        def trials(self, campaign_id: str) -> list[Trial]:
            return list(self._trials)

        def results(self, campaign_id: str, *, after: int = 0) -> list[Result]:
            return self._results[after:]

        def outstanding(self, campaign_id: str) -> int:
            return sum(self.queue_depth(campaign_id))

        def queue_depth(self, campaign_id: str) -> tuple[int, int]:
            done = {r.attempt.trial.trial_id for r in self._results}
            return sum(1 for t in self._trials if t.trial_id not in done), 0

        def select(
            self,
            campaign_id: str,
            trial_id: str,
            *,
            score: float | None = None,
            replicates: int = 1,
        ) -> None:
            self._incumbent = (trial_id, score, replicates)

        def incumbent(self, campaign_id: str) -> tuple[str, float | None, int] | None:
            return self._incumbent

        def claim(
            self, campaign_id: str, worker_id: str, *, reserve_cost: Any = 0.0
        ) -> Attempt | None:
            done = {r.attempt.trial.trial_id for r in self._results}
            for t in self._trials:
                if t.trial_id not in done:
                    return Attempt(
                        attempt_id=f"att-{t.trial_id}",
                        trial=t,
                        worker_id=worker_id,
                        number=1,
                        started_at=0.0,
                    )
            return None

        def heartbeat(self, attempt_id: str, *, cost: float = 0.0) -> bool:
            return True

        def report(self, result: Result) -> bool:
            self._results.append(result)
            return True

        def requeue_expired(self, campaign_id: str, before: float) -> int:
            return 0

    spec = _spec(campaign_id="fake-store", max_trials=1)
    store = _InMemoryStore()
    backend = _DummyBackend()
    worker = WorkerLoop(store, backend, "w1")
    proposer = _ScriptedProposer([([Candidate(candidate_id="c1", operator="llm")], 42, 11)])
    summary = await SwarmLoop(spec, store, backend, worker, proposer=proposer).run()
    assert summary.proposer_usage == {"requests": 1, "input_tokens": 42, "output_tokens": 11}


def test_budget_capture_status_and_watch_surface_persisted_proposer_usage(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "report.sqlite"
    store = SQLiteStore(db_path)
    store.create_campaign(
        _spec(
            campaign_id="surfaced",
            max_cost=5.0,
            price_per_hour=36.0,
            price_per_million_input_tokens=1000.0,
            price_per_million_output_tokens=2000.0,
        )
    )
    t1, t2 = _trial(1, campaign_id="surfaced"), _trial(2, campaign_id="surfaced")
    store.submit(t1)
    store.submit(t2)
    a1 = store.claim("surfaced", "w1")
    assert a1 is not None
    store.report(Result(attempt=a1, status="ok", metrics={"loss": 1.0}, cost=0.20))
    store.select("surfaced", t1.trial_id, score=1.0)
    a2 = store.claim("surfaced", "w1")
    assert a2 is not None
    store.report(Result(attempt=a2, status="ok", metrics={"loss": 0.5}, cost=0.30))
    store.select("surfaced", t2.trial_id, score=0.5)

    reader = CampaignReader(db_path)
    # Zero proposer usage: no Proposer line in render_status, attempt costs unchanged.
    status_zero = campaign_status(db_path, "surfaced")
    assert status_zero["proposer_usage"] == {
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost": 0.0,
    }
    assert "Proposer:" not in render_status(status_zero)
    budget_zero = reader.budget("surfaced")
    assert budget_zero["measured_cost"] == pytest.approx(0.50)
    assert budget_zero["total_cost"] == pytest.approx(0.50)
    assert budget_zero["proposer_usage"] == status_zero["proposer_usage"]

    # Record persisted proposer usage -> reflected in budget, capture, status, render_status, watch.
    store.record_proposer_usage(
        "surfaced", requests=2, input_tokens=200, output_tokens=50, cost=0.30
    )
    store.record_proposer_usage(
        "surfaced", requests=1, input_tokens=100, output_tokens=25, cost=0.15
    )
    expected_usage = {
        "requests": 3,
        "input_tokens": 300,
        "output_tokens": 75,
        "cost": 0.45,
    }

    budget = reader.budget("surfaced")
    snapshot = capture(db_path, "surfaced")
    assert snapshot["meter"] == budget
    assert snapshot["proposer_usage"] == expected_usage
    assert budget["proposer_usage"] == expected_usage
    assert budget["measured_cost"] == pytest.approx(0.95)
    assert budget["total_cost"] == pytest.approx(0.95)
    assert budget["missing_prices"] == []
    # Cost efficiency KPI incorporates proposer cost: 0.95 * 0.01 / 0.50
    assert snapshot["kpis"]["cost_per_0_01_improvement"]["value"] == pytest.approx(
        0.95 * 0.01 / 0.5
    )

    status = campaign_status(db_path, "surfaced")
    assert status["proposer_usage"] == expected_usage
    rendered = render_status(status)
    assert "Proposer: 3 reqs, 300 in / 75 out tokens ($0.4500)" in rendered

    # Local watch renders the Proposer line.
    local_buf = io.StringIO()
    watch_data = watch_campaign(db_path, "surfaced", once=True, stream=local_buf)
    assert watch_data["proposer_usage"] == expected_usage
    assert "Proposer: 3 reqs, 300 in / 75 out tokens ($0.4500)" in local_buf.getvalue()

    # Remote client watch also surfaces proposer_usage from snapshot/meter.
    class _StubClient:
        def campaigns(self, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
            return reader.campaigns(cursor=cursor, limit=limit)

        def snapshot(self, campaign_id: str) -> dict[str, Any]:
            return reader.snapshot(campaign_id)

        def trials(self, campaign_id: str) -> dict[str, Any]:
            return reader.trials(campaign_id)

    remote_buf = io.StringIO()
    remote_data = watch_campaign(
        None,
        "surfaced",
        client=_StubClient(),
        once=True,
        stream=remote_buf,  # type: ignore[arg-type]
    )
    assert remote_data["proposer_usage"] == expected_usage
    assert "Proposer: 3 reqs, 300 in / 75 out tokens ($0.4500)" in remote_buf.getvalue()


def test_budget_marks_missing_token_prices_for_unpriced_proposer_tokens_and_old_db(
    tmp_path: Path,
) -> None:
    # Unpriced proposer tokens report missing_prices and total_cost=None.
    db_path = tmp_path / "unpriced.sqlite"
    store = SQLiteStore(db_path)
    store.create_campaign(
        _spec(
            campaign_id="unpriced",
            price_per_hour=36.0,
            price_per_million_input_tokens=None,
            price_per_million_output_tokens=None,
        )
    )
    store.record_proposer_usage("unpriced", requests=1, input_tokens=500, output_tokens=0, cost=0.0)
    budget = CampaignReader(db_path).budget("unpriced")
    assert budget["proposer_usage"] == {
        "requests": 1,
        "input_tokens": 500,
        "output_tokens": 0,
        "cost": 0.0,
    }
    assert budget["missing_prices"] == ["price_per_million_input_tokens"]
    assert budget["total_cost"] is None

    # Pre-migration v1 DB opened read-only via CampaignReader & campaign_status works cleanly.
    old_db = tmp_path / "legacy_v1.sqlite"
    SQLiteStore(old_db).create_campaign(_spec(campaign_id="legacy"))
    with sqlite3.connect(old_db) as db:
        db.execute("ALTER TABLE swarm_events DROP COLUMN proposer_usage")
    legacy_budget = CampaignReader(old_db).budget("legacy")
    assert legacy_budget["proposer_usage"] == {
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost": 0.0,
    }
    legacy_status = campaign_status(old_db, "legacy")
    assert legacy_status["proposer_usage"] == legacy_budget["proposer_usage"]
