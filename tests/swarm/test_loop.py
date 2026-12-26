import asyncio
import json
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.loop import RunSummary, SwarmLoop
from research_swarm.swarm.population import Population, Ranked
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop


@pytest.mark.asyncio
async def test_wall_time_drains_claimed_work_then_stops_proposing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr("research_swarm.swarm.loop.time", clock)
    monkeypatch.setattr("research_swarm.swarm.store.time", clock)

    class CrossDeadline(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            nonlocal now
            assert attempt.started_at == now
            now += 3600
            return Result(attempt=attempt, status="ok", metrics={"score": 2})

    spec = campaign(max_hours=1, max_workers=1, search_space={"x": [1, 2, 3]})
    store, backend = SQLiteStore(tmp_path / "queue"), CrossDeadline()
    summary = await SwarmLoop(spec, store, backend, WorkerLoop(store, backend, "worker")).run()
    assert summary.reason == "time_limit" and summary.trials == summary.attempts == 1
    assert summary.selected and summary.selected.score == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("max_trials", "target", "reason"),
    [(1, None, "trial_limit"), (2, 1.0, "target"), (2, None, "exhausted")],
)
async def test_completed_run_keeps_its_reason_after_the_deadline(
    tmp_path: Path, max_trials: int, target: float | None, reason: str
) -> None:
    spec = campaign(
        max_hours=1,
        max_trials=max_trials,
        target=target,
        candidates=(Candidate(candidate_id="first"),),
    )
    path = tmp_path / "queue"
    store, backend = SQLiteStore(path), Backend()
    worker = WorkerLoop(store, backend, "worker")
    first = await SwarmLoop(spec, store, backend, worker).run()
    assert first.reason == reason and first.attempts == 1
    with sqlite3.connect(path) as db:
        db.execute("UPDATE swarm_events SET at=at-7200 WHERE kind='created'")
    assert await SwarmLoop(spec, store, backend, worker).run() == first
    if reason == "exhausted":
        retry = await SwarmLoop(spec, store, backend, worker).run(retry_exhausted=True)
        assert retry.reason == "time_limit" and retry.attempts == 1


def campaign(**changes: object) -> CampaignSpec:
    return replace(
        CampaignSpec(
            campaign_id="refill",
            evaluation_mode="smoke",
            metric="score",
            direction="maximize",
            max_workers=2,
            max_trials=3,
            command=("test",),
        ),
        **changes,
    )


class Producer:
    def __init__(self) -> None:
        self.requests: list[int] = []
        self.observed: list[str] = []

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        self.requests.append(k)
        if len(self.requests) == 1:
            return [Candidate(candidate_id="slow"), Candidate(candidate_id="fast")]
        assert self.observed == ["fast"]
        return [Candidate(candidate_id="child", parents=("fast",), seed=17, fidelity=2)]

    def tell(self, result: Result) -> None:
        self.observed.append(result.attempt.trial.candidate.candidate_id)


class Backend:
    def __init__(self) -> None:
        self.child = asyncio.Event()

    def free_slots(self, spec: CampaignSpec) -> int:
        return spec.max_workers

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        name = attempt.trial.candidate.candidate_id
        if name == "slow":
            await asyncio.wait_for(self.child.wait(), 3)
        if name == "child":
            self.child.set()
        return Result(attempt=attempt, status="ok", metrics={"score": 1.0})


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [1, 2])
async def test_search_work_fills_residual_after_a_full_refit_and_survives_resume(
    tmp_path: Path, slots: int
) -> None:
    path = tmp_path / "queue.db"
    screen = Candidate(candidate_id="screen", fidelity=0.3)
    promotion = Candidate(
        candidate_id="promotion", operator="asha", parents=("screen",), fidelity=1
    )
    spec = campaign(
        max_workers=slots,
        max_trials=12,
        max_attempts=1,
        full_fidelity_work=8,
        max_search_work=23,
        candidates=(
            screen,
            promotion,
            Candidate(candidate_id="too-large"),
            Candidate(candidate_id="too-large"),
            Candidate(candidate_id="last-screen", fidelity=0.5),
        ),
    )
    store = SQLiteStore(path)
    store.create_campaign(spec)
    initial = Trial(
        trial_id="initial",
        campaign_id=spec.campaign_id,
        candidate=Candidate(candidate_id="initial"),
        seed=0,
        fidelity=1.0,
    )
    assert store.submit(initial)

    class ResumeStore(SQLiteStore):
        history_reads = 0

        def trials(self, campaign_id: str) -> list[Trial]:
            self.history_reads += 1
            return super().trials(campaign_id)

    async def resume() -> RunSummary:
        reopened = ResumeStore(path)
        backend = Backend()
        loop = SwarmLoop(spec, reopened, backend, WorkerLoop(reopened, backend, "cpu"))
        summary = await loop.run()
        assert reopened.history_reads <= 1
        assert reopened.trial_fidelities(spec.campaign_id) == {
            t.trial_id: t.fidelity for t in store.trials(spec.campaign_id)
        }
        return summary

    summary = await resume()
    assert summary.reason == "search_work_limit"
    assert summary.trials == summary.attempts == 4
    # 8 initial + ceil(8 * 0.3) + 8 for a fresh promotion fit + 4 = 23.
    assert [(t.candidate.candidate_id, t.fidelity) for t in store.trials(spec.campaign_id)] == [
        ("initial", 1.0),
        ("screen", 0.3),
        ("promotion", 1.0),
        ("last-screen", 0.5),
    ]
    with sqlite3.connect(path) as db:
        before = db.execute("SELECT count(*) FROM swarm_events").fetchone()
        assert await resume() == summary
        assert db.execute("SELECT count(*) FROM swarm_events").fetchone() == before


@pytest.mark.asyncio
async def test_repeated_unaffordable_offer_does_not_spin_or_claim_a_trial(tmp_path: Path) -> None:
    class FullOnly(Producer):
        async def ask(
            self, spec: CampaignSpec, archive: Sequence[Result], k: int
        ) -> list[Candidate]:
            self.requests.append(k)
            return [Candidate(candidate_id="unaffordable", fidelity=1e308)]

    spec = campaign(max_attempts=1, full_fidelity_work=8, max_search_work=4)
    store, backend, proposer = SQLiteStore(tmp_path / "queue"), Backend(), FullOnly()
    result = await SwarmLoop(
        spec, store, backend, WorkerLoop(store, backend, "cpu"), proposer=proposer
    ).run()
    assert result.reason == "exhausted" and result.trials == result.attempts == 0
    assert len(proposer.requests) == 2


@pytest.mark.asyncio
async def test_serial_greedy_keeps_incumbent_until_strict_improvement(tmp_path: Path) -> None:
    scores = {"baseline": 2.0, "worse": 1.0, "a-tie": 2.0, "better": 3.0, "over-budget": 4.0}
    spec = campaign(
        max_workers=1,
        top_k=1,
        max_trials=4,
        candidates=tuple(Candidate(candidate_id=name, params={"name": name}) for name in scores),
    )
    store = SQLiteStore(tmp_path / "queue")
    dispatched = []

    class ScoringBackend(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            assert store.queue_depth(spec.campaign_id) == (0, 1)
            name = attempt.trial.candidate.candidate_id
            dispatched.append(name)
            return Result(attempt=attempt, status="ok", metrics={"score": scores[name]})

    backend = ScoringBackend()
    worker = WorkerLoop(store, backend, "worker")
    result = await SwarmLoop(spec, store, backend, worker).run()
    assert result.reason == "trial_limit" and result.attempts == result.trials == 4
    assert result.selected and result.top == (result.selected,)
    assert result.selected.result.attempt.trial.candidate.candidate_id == "better"
    with sqlite3.connect(tmp_path / "queue") as db:
        selected = [
            row[0]
            for row in db.execute(
                "SELECT trial_id FROM swarm_events WHERE kind='selected' ORDER BY id"
            )
        ]
    assert selected == [
        trial.trial_id
        for trial in store.trials(spec.campaign_id)
        if trial.candidate.candidate_id in {"baseline", "better"}
    ]
    assert await SwarmLoop(spec, store, backend, worker).run() == result
    assert dispatched == ["baseline", "worse", "a-tie", "better"]


@pytest.mark.asyncio
async def test_refill_on_first_completion_and_tell_lineage(tmp_path: Path) -> None:
    spec = campaign()
    store, backend, producer = SQLiteStore(tmp_path / "queue"), Backend(), Producer()
    loop = SwarmLoop(spec, store, backend, WorkerLoop(store, backend, "worker"), proposer=producer)
    summary = await loop.run()
    assert producer.requests == [2, 1] and sorted(producer.observed) == ["child", "fast", "slow"]
    assert summary.trials == 3 and summary.selected
    trial = summary.selected.result.attempt.trial
    assert trial.seed == 17 and trial.fidelity == 2
    assert loop.population.lineage("child") == ("fast",)
    assert await loop.run() == summary
    assert sorted(producer.observed) == ["child", "fast", "slow"]


@pytest.mark.asyncio
async def test_idle_proposer_timeout_and_no_affordable_claim_finish(tmp_path: Path) -> None:
    class Slow(Producer):
        async def ask(
            self, spec: CampaignSpec, archive: Sequence[Result], k: int
        ) -> Sequence[Candidate]:
            await asyncio.Event().wait()
            return []

    store, backend = SQLiteStore(tmp_path / "queue"), Backend()
    worker = WorkerLoop(store, backend, "worker")
    timed_out = await asyncio.wait_for(
        SwarmLoop(
            campaign(proposal_timeout_seconds=0.01), store, backend, worker, proposer=Slow()
        ).run(),
        2,
    )
    assert timed_out.reason == "proposal_timeout" and timed_out.attempts == 0
    assert store.exhausted_after("refill") is None
    capped = campaign(
        campaign_id="capped",
        candidates=(Candidate(candidate_id="fast"),),
        max_cost=0.0,
        price_per_hour=1.0,
    )
    denied = await asyncio.wait_for(SwarmLoop(capped, store, backend, worker).run(), 2)
    assert denied.reason == "dispatch_unavailable" and denied.selected is None


@pytest.mark.asyncio
async def test_exhausted_resume_reuses_history_until_a_retry_or_new_observation(
    tmp_path: Path,
) -> None:
    class Empty(Producer):
        async def ask(
            self, spec: CampaignSpec, archive: Sequence[Result], k: int
        ) -> Sequence[Candidate]:
            self.requests.append(len(archive))
            return []

    spec = campaign(max_workers=1)
    path = tmp_path / "queue"
    producer = Empty()

    def reopen() -> SwarmLoop:
        store, backend = SQLiteStore(path), Backend()
        return SwarmLoop(
            spec, store, backend, WorkerLoop(store, backend, "worker"), proposer=producer
        )

    first = await reopen().run()
    assert first.reason == "exhausted" and producer.requests == [0]
    assert await reopen().run() == first and producer.requests == [0]
    assert await reopen().run(retry_exhausted=True) == first and producer.requests == [0, 0]
    store = SQLiteStore(path)
    store.submit(
        Trial(
            trial_id="external",
            campaign_id=spec.campaign_id,
            candidate=Candidate(candidate_id="external"),
            seed=1,
            fidelity=1.0,
        )
    )
    resumed = await reopen().run()
    assert resumed.attempts == 1 and resumed.selected and producer.requests == [0, 0, 1]
    store.mark_exhausted(spec.campaign_id, 0)
    assert await reopen().run() == resumed and producer.requests == [0, 0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("budget,expected_wait", [(None, 60), (5 / 3600, 5)])
async def test_worker_retry_hint_waits_for_capacity_within_campaign_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: float | None, expected_wait: int
) -> None:
    now = 1000.0
    waits: list[float] = []
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr("research_swarm.swarm.loop.time", clock)
    monkeypatch.setattr("research_swarm.swarm.store.time", clock)

    async def sleep(seconds: float) -> None:
        nonlocal now
        waits.append(seconds)
        now += seconds

    # Advance only the controller's retry wait; worker heartbeats use the real event loop.
    controller_asyncio = SimpleNamespace(**vars(asyncio))
    controller_asyncio.sleep = sleep
    monkeypatch.setattr("research_swarm.swarm.loop.asyncio", controller_asyncio)
    spec = campaign(max_hours=budget, max_trials=1, candidates=(Candidate(candidate_id="fast"),))
    store, backend = SQLiteStore(tmp_path / "queue"), Backend()

    class RateLimited(WorkerLoop):
        def retry_after(self, spec: CampaignSpec) -> float | None:
            return 1060 - now

        async def run_once(self, spec: CampaignSpec, **kwargs: object) -> bool:
            if now < 1060:
                return False
            return await super().run_once(spec)

    summary = await SwarmLoop(spec, store, backend, RateLimited(store, backend, "worker")).run()
    assert waits == [expected_wait]
    if budget is None:
        assert summary.attempts == 1 and summary.selected and summary.reason == "trial_limit"
    else:
        assert summary.attempts == 0 and summary.selected is None and summary.reason == "time_limit"


@pytest.mark.asyncio
async def test_restores_pending_trials_before_first_ask(tmp_path: Path) -> None:
    store, backend = SQLiteStore(tmp_path / "queue"), Backend()
    spec = campaign(max_trials=2)
    restored = Trial(
        trial_id="pending",
        campaign_id=spec.campaign_id,
        candidate=Candidate(candidate_id="fast"),
        seed=11,
        fidelity=1,
    )
    store.create_campaign(spec)
    store.submit(restored)

    class Resumable(Producer):
        def restore_trials(self, trials: Sequence[Trial]) -> None:
            assert list(trials) == [restored]
            self.reserved = trials[0].seed

        async def ask(
            self, spec: CampaignSpec, archive: Sequence[Result], k: int
        ) -> Sequence[Candidate]:
            return [Candidate(candidate_id="replicate", seed=self.reserved + 1)]

    result = await SwarmLoop(
        spec, store, backend, WorkerLoop(store, backend, "worker"), proposer=Resumable()
    ).run()
    assert result.attempts == 2
    assert [t.seed for t in store.trials(spec.campaign_id)] == [11, 12]


def test_population_ranks_means_at_comparable_fidelity_by_family() -> None:
    spec = campaign(top_k=2, min_replicates=2)
    pop = Population(spec, min_replicates=2)

    def add(name: str, seed: int, level: float, metric: float, family: str) -> None:
        trial = Trial(
            trial_id=f"{name}-{seed}-{level}",
            campaign_id=spec.campaign_id,
            candidate=Candidate(candidate_id=name, family=family),
            seed=seed,
            fidelity=level,
        )
        attempt = Attempt(
            attempt_id=trial.trial_id, trial=trial, worker_id="w", number=1, started_at=0
        )
        pop.add(Result(attempt=attempt, status="ok", metrics={"score": metric}))

    for seed, score in enumerate((2.0, 4.0)):
        add("a", seed, 1.0, score, "x")
        add("b", seed, 1.0, 2.9, "y")
    add("a", 0, 2.0, 1.0, "x")
    assert [r.score for r in pop.top()] == [3.0, 2.9]
    assert [r.score for r in pop.top(family="y")] == [2.9]
    add("a", 1, 2.0, 1.0, "x")
    assert [r.score for r in pop.top()] == [1.0]


@pytest.mark.asyncio
async def test_calibrate_and_hold_out_decision_before_persisting_winner(tmp_path: Path) -> None:
    events: list[str] = []

    class Decision:
        promoted = False

    class Study:
        def calibrate(self) -> None:
            events.append("calibrated")

        def record_search(self, candidate_key: str, seed: int) -> None:
            assert json.loads(candidate_key)["params"] == {"x": 1}
            events.append("search")

        def consider(self, challenger_key: str, incumbent_key: str | None) -> Decision:
            events.append("consider")
            return Decision()

    spec = campaign(
        candidates=(Candidate(candidate_id="fast", params={"x": 1}),),
        search_panel="search",
        evaluation_mode="calibrated",
    )
    store, backend = SQLiteStore(tmp_path / "queue"), Backend()
    summary = await SwarmLoop(
        spec, store, backend, WorkerLoop(store, backend, "worker"), panels=Study()
    ).run()
    assert events == ["calibrated", "search", "consider"] and summary.attempts == 1
    assert summary.selected is None and store.incumbent(spec.campaign_id) is None

    events.clear()
    expired = replace(spec, campaign_id="expired", max_hours=0)
    store.create_campaign(expired)
    store.submit(
        Trial(
            trial_id="waiting",
            campaign_id="expired",
            candidate=spec.candidates[0],
            seed=0,
            fidelity=1,
        )
    )
    stopped = await SwarmLoop(
        expired, store, backend, WorkerLoop(store, backend, "worker"), panels=Study()
    ).run()
    assert stopped.reason == "time_limit" and stopped.attempts == 0 and events == []


@pytest.mark.asyncio
async def test_calibrated_mode_requires_policy_before_admitting_trials(tmp_path: Path) -> None:
    store, backend = SQLiteStore(tmp_path / "queue"), Backend()
    worker = WorkerLoop(store, backend, "worker")
    with pytest.raises(ValueError, match="panel_policy"):
        await SwarmLoop(campaign(evaluation_mode="calibrated"), store, backend, worker).run()
    with pytest.raises(ValueError, match="cannot declare"):
        await SwarmLoop(campaign(selection_panel="held-out"), store, backend, worker).run()
    assert store.trials("refill") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True])
async def test_rejected_leader_does_not_hide_valid_challenger(tmp_path: Path, custom: bool) -> None:
    calls: list[int] = []

    class Study:
        def bind_campaign(self, campaign_id, digest, expected, prior):
            return "bound-study"

        def record_search(self, key: str, seed: int) -> None:
            pass

        def calibrate(self) -> None:
            pass

        def consider(self, key: str, previous: str | None) -> object:
            score = json.loads(key)["params"]["score"]
            calls.append(score)
            return SimpleNamespace(promoted=score != 100)

    class Scores(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            return Result(attempt=attempt, status="ok", metrics=attempt.trial.candidate.params)

    store, backend = SQLiteStore(tmp_path / "queue"), Scores()
    spec = campaign(
        evaluation_mode="calibrated",
        confirm_policy="every",
        max_workers=1,
        top_k=1,
        max_trials=4,
        candidates=tuple(
            Candidate(candidate_id=str(score), params={"score": score}) for score in (0, 100, 10)
        ),
    )

    def highest(archive: Sequence[Result]) -> Result:
        return max(archive, key=lambda r: r.metrics["score"])

    async def resume() -> RunSummary:
        reopened = SQLiteStore(store.path)
        return await SwarmLoop(
            spec,
            reopened,
            backend,
            WorkerLoop(reopened, backend, "worker"),
            panels=Study(),
            selection=highest if custom else None,
        ).run()

    summary = await resume()
    assert calls == [0, 100, 10]
    assert summary.selected and summary.selected.score == 10
    assert await resume() == summary
    assert calls == [0, 100, 10]

    # An interrupted or older queue may have results without a matching checkpoint.
    with sqlite3.connect(store.path) as db:
        db.execute("DELETE FROM swarm_events WHERE kind='panel_checkpoint'")
    assert await resume() == summary
    assert calls == [0, 100, 10, 100]

    late = Trial(
        trial_id="independent",
        campaign_id=spec.campaign_id,
        candidate=Candidate(candidate_id="late", params={"score": 150}),
        seed=0,
        fidelity=1,
    )
    assert store.submit(late)
    assert await WorkerLoop(store, backend, "independent").run_once(spec)
    changed = await resume()
    assert changed.selected and changed.selected.score == 150
    assert calls[-1] == 150
    before = list(calls)
    assert await resume() == changed and calls == before


@pytest.mark.asyncio
async def test_slow_held_out_scoring_keeps_sibling_worker_heartbeating(tmp_path: Path) -> None:
    evaluating, heartbeat = threading.Event(), threading.Event()

    class Store(SQLiteStore):
        def heartbeat(self, attempt_id: str, *, cost: float = 0) -> bool:
            if evaluating.is_set():
                heartbeat.set()
            return super().heartbeat(attempt_id, cost=cost)

    class Study:
        def calibrate(self) -> None:
            pass

        def record_search(self, key: str, seed: int) -> None:
            pass

        def consider(self, key: str, previous: str | None) -> object:
            evaluating.set()
            assert heartbeat.wait(timeout=2), "panel evaluation stalled the worker heartbeat"
            return SimpleNamespace(promoted=True)

    class Scores(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            if attempt.trial.candidate.candidate_id == "slow":
                while not heartbeat.is_set():
                    await asyncio.sleep(0.005)
            return Result(attempt=attempt, status="ok", metrics={"score": 1})

    store, backend = Store(tmp_path / "queue"), Scores()
    spec = campaign(
        evaluation_mode="calibrated",
        confirm_policy="every",
        candidates=(Candidate(candidate_id="fast"), Candidate(candidate_id="slow")),
    )
    worker = WorkerLoop(store, backend, "worker", heartbeat_seconds=0.01, lost_after_seconds=1)
    summary = await SwarmLoop(spec, store, backend, worker, panels=Study()).run()
    assert summary.attempts == 2 and summary.lost == 0 and heartbeat.is_set()


@pytest.mark.asyncio
async def test_search_looks_count_restored_attempts_and_retries_but_not_denied_claims(
    tmp_path: Path,
) -> None:
    looks: list[int] = []

    class Study:
        def calibrate(self) -> None:
            pass

        def record_search(self, key: str, seed: int) -> None:
            looks.append(seed)

        def consider(self, key: str, previous: str | None) -> object:
            return SimpleNamespace(promoted=True)

    class PreemptedOnce(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            # An exposure must have been recorded before this backend can read the panel.
            assert looks == [11] * attempt.number
            if attempt.number == 1:
                return Result(attempt=attempt, status="lost")
            return Result(attempt=attempt, status="ok", metrics={"score": 1})

    store, backend = SQLiteStore(tmp_path / "queue"), PreemptedOnce()
    spec = campaign(evaluation_mode="calibrated", max_trials=1)
    store.create_campaign(spec)
    store.submit(
        Trial(
            trial_id="restored",
            campaign_id=spec.campaign_id,
            candidate=Candidate(candidate_id="recipe"),
            seed=11,
            fidelity=1,
        )
    )
    worker = WorkerLoop(store, backend, "worker")
    result = await SwarmLoop(spec, store, backend, worker, panels=Study()).run()
    assert result.attempts == 2 and result.lost == 1 and result.selected and looks == [11, 11]
    denied = replace(
        spec,
        campaign_id="no-budget",
        max_cost=0,
        price_per_hour=1,
        candidates=(Candidate(candidate_id="expensive"),),
    )
    result = await SwarmLoop(denied, store, backend, worker, panels=Study()).run()
    assert result.attempts == 0 and looks == [11, 11]


@pytest.mark.asyncio
async def test_policy_score_drives_target_and_survives_resume(tmp_path: Path) -> None:
    class SeedScore(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            return Result(attempt=attempt, status="ok", metrics={"score": attempt.trial.seed})

    def means(results: Sequence[Result]) -> Ranked | None:
        if len(results) < 2:
            return None
        first = min(results, key=lambda r: r.metrics["score"])
        return Ranked(first, sum(r.metrics["score"] for r in results) / len(results), len(results))

    spec = campaign(
        target=15,
        max_trials=2,
        candidates=tuple(Candidate(candidate_id="recipe", seed=seed) for seed in (10, 20)),
    )
    store, backend = SQLiteStore(tmp_path / "queue"), SeedScore()
    worker = WorkerLoop(store, backend, "worker")
    summary = await SwarmLoop(spec, store, backend, worker, selection=means).run()
    assert summary.reason == "target" and summary.selected is not None
    assert summary.selected.result.metrics["score"] == 10
    assert (summary.selected.score, summary.selected.replicates) == (15, 2)
    replay = await SwarmLoop(spec, store, backend, worker, selection=lambda _: None).run()
    assert replay == summary


@pytest.mark.asyncio
async def test_default_spec_and_yaml_run_in_direct_mode_without_panels(tmp_path: Path) -> None:
    spec_path = tmp_path / "minimal.yaml"
    spec_path.write_text(
        json.dumps(
            {
                "campaign_id": "minimal-direct",
                "metric": "score",
                "direction": "maximize",
                "command": ["test"],
                "max_trials": 3,
                "max_workers": 1,
                "candidates": [
                    {"candidate_id": "a", "params": {"score": 1}},
                    {"candidate_id": "b", "params": {"score": 5}},
                    {"candidate_id": "c", "params": {"score": 3}},
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_spec(spec_path)
    assert loaded.evaluation_mode == "auto"
    assert loaded.confirm_policy == "end"

    class ParamScores(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            return Result(attempt=attempt, status="ok", metrics=attempt.trial.candidate.params)

    store, backend = SQLiteStore(tmp_path / "queue.sqlite"), ParamScores()
    worker = WorkerLoop(store, backend, "worker")
    summary = await SwarmLoop(loaded, store, backend, worker).run()
    assert summary.evaluation_mode == "direct"
    assert summary.attempts == 3
    assert summary.selected is not None and summary.selected.score == 5

    # Auto mode resolves to calibrated when panels are provided or declared.
    class AcceptStudy:
        def calibrate(self) -> None:
            pass

        def record_search(self, key: str, seed: int) -> None:
            pass

        def consider(self, key: str, previous: str | None) -> object:
            return SimpleNamespace(promoted=True)

    calibrated_spec = replace(loaded, campaign_id="auto-calibrated")
    cal_summary = await SwarmLoop(
        calibrated_spec, store, backend, worker, panels=AcceptStudy()
    ).run()
    assert cal_summary.evaluation_mode == "calibrated"
    assert cal_summary.selected is not None and cal_summary.selected.score == 5

    # Auto mode with declared panels but no policy raises the calibrated error.
    with pytest.raises(ValueError, match="panel_policy"):
        await SwarmLoop(
            replace(loaded, campaign_id="missing-policy", selection_panel="held-out"),
            store,
            backend,
            worker,
        ).run()

    # Explicit direct mode forbids panels in both SwarmLoop and YAML loading.
    with pytest.raises(ValueError, match="cannot declare"):
        await SwarmLoop(
            replace(loaded, campaign_id="direct-with-panels", evaluation_mode="direct"),
            store,
            backend,
            worker,
            panels=AcceptStudy(),
        ).run()
    bad_yaml = tmp_path / "bad-direct.yaml"
    bad_yaml.write_text(
        json.dumps(
            {
                "campaign_id": "bad-direct",
                "evaluation_mode": "direct",
                "selection_panel": "held-out",
                "metric": "score",
                "direction": "maximize",
                "command": ["test"],
                "max_trials": 1,
                "max_workers": 1,
                "candidates": [{"candidate_id": "a"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot declare"):
        load_spec(bad_yaml)


@pytest.mark.asyncio
async def test_confirm_policy_end_avoids_mid_search_burns_and_falls_back_on_overfit(
    tmp_path: Path,
) -> None:
    class ParamScores(Backend):
        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            return Result(attempt=attempt, status="ok", metrics=attempt.trial.candidate.params)

    # Monotonically improving search scores where the top candidate (100) is overfit.
    candidates = tuple(
        Candidate(candidate_id=f"c-{score}", params={"score": score})
        for score in (1, 2, 3, 4, 5, 6, 100)
    )

    def make_study(calls: list[int]) -> object:
        class Study:
            def bind_campaign(self, campaign_id, digest, expected, prior):
                return f"study-{campaign_id}"

            def calibrate(self) -> None:
                pass

            def record_search(self, key: str, seed: int) -> None:
                pass

            def consider(self, key: str, previous: str | None) -> object:
                score = json.loads(key)["params"]["score"]
                calls.append(score)
                return SimpleNamespace(promoted=score != 100)

        return Study()

    backend = ParamScores()
    end_calls: list[int] = []
    every_calls: list[int] = []

    end_spec = CampaignSpec(
        campaign_id="confirm-end",
        metric="score",
        direction="maximize",
        command=("test",),
        max_workers=1,
        max_trials=len(candidates),
        candidates=candidates,
        confirm_policy="end",
    )
    end_store = SQLiteStore(tmp_path / "end.sqlite")
    end_study = make_study(end_calls)
    end_summary = await SwarmLoop(
        end_spec,
        end_store,
        backend,
        WorkerLoop(end_store, backend, "worker"),
        panels=end_study,  # type: ignore[arg-type]
    ).run()

    every_spec = replace(end_spec, campaign_id="confirm-every", confirm_policy="every")
    every_store = SQLiteStore(tmp_path / "every.sqlite")
    every_summary = await SwarmLoop(
        every_spec,
        every_store,
        backend,
        WorkerLoop(every_store, backend, "worker"),
        panels=make_study(every_calls),  # type: ignore[arg-type]
    ).run()

    # End-of-search confirmation only checks the top overfit nominee (100) and falls back to 6.
    assert end_calls == [100, 6]
    assert every_calls == [1, 2, 3, 4, 5, 6, 100]
    assert len(end_calls) < len(every_calls)
    assert end_summary.evaluation_mode == "calibrated"
    assert end_summary.selected is not None and end_summary.selected.score == 6
    assert every_summary.selected is not None and every_summary.selected.score == 6

    # Clean resume of confirm_policy="end" uses panel_checkpoint and burns 0 extra looks.
    reopened = SQLiteStore(tmp_path / "end.sqlite")
    replay = await SwarmLoop(
        end_spec,
        reopened,
        backend,
        WorkerLoop(reopened, backend, "worker"),
        panels=end_study,  # type: ignore[arg-type]
    ).run()
    assert replay == end_summary
    assert end_calls == [100, 6]

    # A target reached during confirm_policy="end" still stops search and confirms once at end.
    target_calls: list[int] = []
    target_spec = replace(
        end_spec,
        campaign_id="confirm-end-target",
        target=4.0,
        candidates=tuple(
            Candidate(candidate_id=f"t-{score}", params={"score": score})
            for score in (1, 2, 4, 5, 6)
        ),
    )
    target_store = SQLiteStore(tmp_path / "target.sqlite")
    target_summary = await SwarmLoop(
        target_spec,
        target_store,
        backend,
        WorkerLoop(target_store, backend, "worker"),
        panels=make_study(target_calls),  # type: ignore[arg-type]
    ).run()
    assert target_summary.reason == "target"
    assert target_summary.attempts == 3
    assert target_calls == [4]
    assert target_summary.selected is not None and target_summary.selected.score == 4
