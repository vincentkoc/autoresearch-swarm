"""Local continuation keeps queue history and the original campaign contract."""

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import yaml

from research_swarm.swarm.cli_status import campaign_status, render_status
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import SwarmLoop
from research_swarm.swarm.report import read_meter
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.verifier import VerificationResult
from research_swarm.swarm.worker import WorkerLoop
from tests.benchmarks.test_panels import measure, study
from tests.swarm.test_cli_ux import _cli, _write_param_campaign
from tests.swarm.test_loop import Backend, campaign
from tests.swarm.test_store import spec, trial


def test_trial_cap_is_required_but_nullable(tmp_path: Path) -> None:
    path = _write_param_campaign(tmp_path)
    data = yaml.safe_load(path.read_text())
    del data["max_trials"]
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="max_trials"):
        load_spec(path)
    for invalid in (False, 0, -1, 2.5, "null"):
        path.write_text(yaml.safe_dump({**data, "max_trials": invalid}))
        with pytest.raises(ValueError):
            load_spec(path)
    path.write_text(yaml.safe_dump({**data, "max_trials": None}))
    assert load_spec(path).max_trials is None


def test_cli_extends_existing_queue_without_replaying_trials(tmp_path: Path) -> None:
    path = _write_param_campaign(tmp_path)
    db = tmp_path / "queue.sqlite"
    args = ["run", str(path), "--db", str(db)]
    code, out, err = _cli([*args, "--trials", "1"])
    assert code == 0, err
    assert json.loads(out)["reason"] == "trial_limit"
    first = SQLiteStore(db).results("param-demo")
    assert len(first) == 1
    code, out, err = _cli([*args, "--trials", "2"])
    assert code != 0 and "different spec" in out + err
    code, out, err = _cli([*args, "--trials", "2", "--extend"])
    assert code == 0 and json.loads(out)["trials"] == 2, err
    data = yaml.safe_load(path.read_text())
    path.write_text(yaml.safe_dump({**data, "max_trials": None}))
    code, out, err = _cli(["swarm", *args, "--extend"])
    assert code == 0, err
    assert json.loads(out)["reason"] == "exhausted"
    results = SQLiteStore(db).results("param-demo")
    assert results[:1] == first and len(results) == len(data["candidates"])
    assert "/uncapped]" in err and "/uncapped trials" in render_status(campaign_status(db))
    assert read_meter(db, "param-demo")["max_trials"] is None


def test_extension_only_raises_saved_limits_and_keeps_creation_clock(tmp_path: Path) -> None:
    db = tmp_path / "queue.sqlite"
    queue = SQLiteStore(db)
    initial = spec(max_trials=1, max_hours=0.0)
    queue.create_campaign(initial)
    created = queue.deadline("test")
    assert created is not None
    assert queue.submit(trial(1)) and queue.claim("test", "worker") is None
    with pytest.raises(ValueError, match="Trial budget"):
        queue.submit(trial(2))
    larger = replace(initial, max_trials=2, max_hours=1.0)
    for changed in (
        replace(larger, max_cost=1.0),
        replace(larger, command=("other",)),
        replace(larger, max_workers=3),
        replace(larger, options={"new": True}),
    ):
        with pytest.raises(ValueError, match="different spec"):
            queue.create_campaign(changed, allow_budget_extension=True)
        assert queue.campaign_spec("test") == initial
    queue.create_campaign(larger, allow_budget_extension=True)
    assert queue.deadline("test") == created + 3600
    assert queue.submit(trial(2)) and queue.claim("test", "worker") is not None
    for smaller in (replace(larger, max_trials=1, max_hours=2), replace(larger, max_hours=0.5)):
        with pytest.raises(ValueError, match="decrease"):
            queue.create_campaign(smaller, allow_budget_extension=True)
    uncapped = replace(larger, max_trials=None, max_hours=None)
    queue.create_campaign(uncapped, allow_budget_extension=True)
    SQLiteStore(db).create_campaign(uncapped, allow_budget_extension=True)
    assert queue.deadline("test") is None and queue.submit(trial(3))
    with pytest.raises(ValueError, match="decrease"):
        queue.create_campaign(larger, allow_budget_extension=True)
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM swarm_events WHERE kind='budget_extended'"
        ).fetchone() == (2,)


def test_competing_extensions_never_reduce_the_budget(tmp_path: Path) -> None:
    db = tmp_path / "queue.sqlite"
    queue = SQLiteStore(db)
    queue.create_campaign(spec(max_trials=1))

    def extend(limit: int) -> None:
        try:
            SQLiteStore(db).create_campaign(spec(max_trials=limit), allow_budget_extension=True)
        except ValueError as error:
            assert "decrease" in str(error)

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(extend, (2, 3)))
    assert queue.campaign_spec("test").max_trials == 3


def test_extensions_preserve_exact_legacy_study_binding(tmp_path: Path) -> None:
    db = tmp_path / "queue.sqlite"
    queue = SQLiteStore(db)
    original = spec()
    queue.create_campaign(original)
    session = study(tmp_path / "panels", measure)
    raw = json.dumps(asdict(original), indent=2)
    binding = session.bind_campaign("test", hashlib.sha256(raw.encode()).hexdigest(), None, "new")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE swarm_campaigns SET spec=?, panel_binding=?", (raw, binding))
    for cap in (25, None):
        larger = replace(original, max_trials=cap)
        assert (
            queue.register_panel_campaign(larger, session, allow_budget_extension=True) == binding
        )
        assert SQLiteStore(db).register_panel_campaign(larger, session) == binding


async def test_uncapped_requests_fit_slots_and_preserve_exhaustion(tmp_path: Path) -> None:
    config = campaign(max_trials=None)
    queue = SQLiteStore(tmp_path / "queue.sqlite")
    backend = Backend()
    calls: list[int] = []

    class Finite:
        async def ask(
            self, spec: CampaignSpec, archive: Sequence[Result], k: int
        ) -> Sequence[Candidate]:
            queued, running = queue.queue_depth(spec.campaign_id)
            assert 0 < k <= spec.max_workers - queued - running
            calls.append(k)
            if len(archive) >= 6:
                return []
            return [Candidate(candidate_id=f"{len(calls)}-{n}") for n in range(k)]

        def tell(self, result: Result) -> None:
            pass

    def reopen() -> SwarmLoop:
        return SwarmLoop(
            config, queue, backend, WorkerLoop(queue, backend, "cpu"), proposer=Finite()
        )

    summary = await reopen().run()
    assert summary.trials == 6 and summary.reason == "exhausted"
    count = len(calls)
    assert await reopen().run(allow_budget_extension=True) == summary and len(calls) == count
    assert await reopen().run(retry_exhausted=True) == summary and len(calls) == count + 1


@pytest.mark.parametrize("static_rejection", [False, True])
async def test_uncapped_rejections_cannot_spin(tmp_path: Path, static_rejection: bool) -> None:
    config = campaign(
        max_trials=None, max_workers=1, max_attempts=1, full_fidelity_work=8, max_search_work=4
    )
    queue = SQLiteStore(tmp_path / "queue.sqlite")
    backend = Backend()

    class Inadmissible:
        calls = 0

        async def ask(
            self, spec: CampaignSpec, archive: Sequence[Result], k: int
        ) -> Sequence[Candidate]:
            self.calls += 1
            assert self.calls <= 2
            return [Candidate(candidate_id=str(self.calls), fidelity=1.0)]

        def tell(self, result: Result) -> None:
            pytest.fail("Inadmissible proposal ran")

        def verify_candidate(self, candidate: Candidate) -> VerificationResult:
            return VerificationResult(False, "rejected")

    proposer = Inadmissible()
    summary = await SwarmLoop(
        config,
        queue,
        backend,
        WorkerLoop(queue, backend, "cpu"),
        proposer=proposer,
        verifier=proposer if static_rejection else None,
    ).run()
    assert summary.reason == "exhausted" and not summary.trials and proposer.calls == 2


@pytest.mark.parametrize("reason", ["time_limit", "cost_limit"])
async def test_uncapped_other_limits_still_stop_dispatch(tmp_path: Path, reason: str) -> None:
    config = campaign(
        max_trials=None,
        max_hours=0.0 if reason == "time_limit" else None,
        max_cost=1.0 if reason == "cost_limit" else None,
        candidates=(Candidate(candidate_id="unused"),),
    )
    queue = SQLiteStore(tmp_path / "queue.sqlite")
    queue.create_campaign(config)
    if reason == "cost_limit":
        queue.record_proposer_usage(
            config.campaign_id, requests=1, input_tokens=1, output_tokens=1, cost=1.0
        )
    backend = Backend()
    summary = await SwarmLoop(config, queue, backend, WorkerLoop(queue, backend, "cpu")).run()
    assert summary.reason == reason and summary.trials == summary.attempts == 0
