"""Durable meta-learning and recovery at exact result-prefix boundaries."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from research_swarm.swarm.cli_ux import campaign_status, render_status, watch_campaign
from research_swarm.swarm.db import SCHEMA_VERSION, connection
from research_swarm.swarm.events import search_checkpoint
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import SwarmLoop, _trial
from research_swarm.swarm.operators import TextRewrite
from research_swarm.swarm.operators.coordination import ContextPolicy
from research_swarm.swarm.operators.portfolio import SearchPortfolio
from research_swarm.swarm.scratchpad import ProgramEvolver, Scratchpad
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop


def spec_for(**kwargs: Any) -> CampaignSpec:
    return CampaignSpec(
        campaign_id="memory",
        metric="score",
        direction="maximize",
        command=("unused",),
        max_workers=1,
        max_attempts=1,
        **kwargs,
    )


class Backend:
    def free_slots(self, spec: CampaignSpec) -> int:
        return 1

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        return Result(attempt=attempt, status="ok", metrics={"score": 0.1})


async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
    fields = schema["properties"]
    if "working_hypotheses" in fields:
        assert "confirmation" not in prompt
        assert "selection" not in prompt
        return json.dumps({"confirmed_insights": ["small changes help"]})
    if "program" in fields:
        return json.dumps({"program": "Try small changes", "rationale": "Evidence"})
    return json.dumps({"content": f"proposal-{seed}", "rationale": "Follow memory"})


def portfolio(spec: CampaignSpec) -> SearchPortfolio:
    op = TextRewrite(generate, "maximize score")
    return SearchPortfolio(
        spec,
        {op.name: op},
        context_policy=ContextPolicy(blind=False, coordination=False),
        program="Initial strategy",
        evolve_program=True,
        scratchpad_interval=2,
    )


def finish(store: SQLiteStore, spec: CampaignSpec, index: int, score: float) -> Result:
    candidate = Candidate(
        candidate_id=f"c{index}", text=f"candidate-{index}", operator="llm-text-rewrite"
    )
    assert store.submit(_trial(spec, candidate))
    attempt = store.claim(spec.campaign_id, "worker")
    assert attempt is not None
    result = Result(
        attempt=attempt,
        status="ok",
        metrics={"score": score, "selection": 987.0, "confirmation": -987.0},
    )
    assert store.report(result)
    return result


def loop_for(store: SQLiteStore, spec: CampaignSpec, search: SearchPortfolio) -> SwarmLoop:
    backend = Backend()
    return SwarmLoop(
        spec,
        store,
        backend,
        WorkerLoop(store, backend, "worker"),
        proposer=search,
    )


async def test_program_checkpoint_retains_pending_rollback_and_full_history() -> None:
    original = ProgramEvolver(program="Baseline", evolve=True)
    await original.step(
        generate,
        objective="score",
        metric="score",
        direction="maximize",
        scratchpad=None,
        operator_hit_rates={},
        window_hit_rate=0.75,
    )
    resumed = ProgramEvolver(program="Changed local document", evolve=True)
    resumed.restore_state(json.loads(json.dumps(original.checkpoint_state())))
    assert resumed.checkpoint_state() == original.checkpoint_state()
    assert resumed.evaluate_window(0.1) is True
    assert original.evaluate_window(0.1) is True
    assert resumed.current_program == "Baseline"
    assert resumed.checkpoint_state() == original.checkpoint_state()
    # A second restart after rollback retains history, best pointer and next version number.
    third = ProgramEvolver(program="Ignored", evolve=True)
    third.restore_state(resumed.checkpoint_state())
    await third.step(
        generate,
        objective="score",
        metric="score",
        direction="maximize",
        scratchpad=None,
        operator_hit_rates={},
        window_hit_rate=0.8,
    )
    assert third.current_version == 2
    assert len(third.history) == 3
    assert third.rollbacks == 1


@pytest.mark.parametrize("tail", [0, 1, 2])
async def test_resume_restores_memory_at_prefix_then_replays_tail_once(
    tmp_path: Path,
    tail: int,
) -> None:
    spec = spec_for(max_trials=2 + tail)
    path = tmp_path / "campaign.sqlite"
    store = SQLiteStore(path)
    store.create_campaign(spec)
    original = portfolio(spec)
    for i, score in enumerate((0.1, 0.9)):
        original.tell(finish(store, spec, i, score))
    await original._refresh_meta(spec)
    assert original._scratchpad_rounds == 1
    store.record_search_checkpoint(spec.campaign_id, original.checkpoint_state())
    # Results published by workers after the coordinator's last checkpoint.
    for i in range(tail):
        original.tell(finish(store, spec, i + 2, 0.2))
    expected = original.checkpoint_state()

    resumed = portfolio(spec)
    reopened = SQLiteStore(path)
    loop = loop_for(reopened, spec, resumed)
    summary = await loop.run()
    assert summary.attempts == 2 + tail
    assert resumed.checkpoint_state() == expected
    assert len(resumed._seen) == 2 + tail
    assert resumed.bandit.arms == original.bandit.arms
    assert reopened.search_checkpoint(spec.campaign_id) == expected
    # Same loop instance and fresh instance are both idempotent, without extra meta calls.
    await loop.run()
    assert resumed.checkpoint_state() == expected
    again = portfolio(spec)
    await loop_for(SQLiteStore(path), spec, again).run()
    assert again.checkpoint_state() == expected
    assert again.program_evolver is not None
    if tail == 2:
        await again._refresh_meta(spec)
        assert again.program_evolver.rollbacks == 1
        assert again.program_evolver.current_program == "Initial strategy"


async def test_interrupted_ask_checkpoints_meta_and_resumes_without_redistillation(
    tmp_path: Path,
) -> None:
    spec = spec_for(max_trials=3)
    store = SQLiteStore(tmp_path / "campaign.sqlite")
    store.create_campaign(spec)
    finish(store, spec, 0, 0.1)
    finish(store, spec, 1, 0.9)

    class Interrupted(SearchPortfolio):
        async def ask(
            self,
            spec: CampaignSpec,
            archive: Sequence[Result],
            k: int,
        ) -> Sequence[Candidate]:
            await super().ask(spec, archive, k)
            raise RuntimeError("simulated interruption after meta refresh")

    op = TextRewrite(generate, "maximize score")
    interrupted = Interrupted(
        spec,
        {op.name: op},
        context_policy=ContextPolicy(blind=False, coordination=False),
        scratchpad_interval=2,
        program="Initial strategy",
        evolve_program=True,
    )
    with pytest.raises(RuntimeError, match="simulated interruption"):
        await loop_for(store, spec, interrupted).run()
    saved = store.search_checkpoint(spec.campaign_id)
    assert saved is not None and saved["scratchpad_rounds"] == 1
    assert saved["observations_since_scratchpad"] == 0
    assert saved["program"]["pending_evaluation"] is True

    resumed = portfolio(spec)
    summary = await loop_for(SQLiteStore(store.path), spec, resumed).run()
    assert summary.attempts == 3
    assert resumed._scratchpad_rounds == 1
    assert resumed._observations_since_scratchpad == 1
    assert resumed.scratchpad == Scratchpad(confirmed_insights=["small changes help"])


def test_additive_event_payload_and_bounded_readonly_status(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    spec = spec_for(max_trials=1)
    store = SQLiteStore(path)
    store.create_campaign(spec)
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE swarm_events DROP COLUMN payload")
    before = path.read_bytes()
    with connection(path, read_only=True) as db:
        assert search_checkpoint(db, spec.campaign_id) is None
    old_status = campaign_status(path)
    assert old_status["search_memory"] is None
    assert old_status["verifier_rejections"] == {"static": 0, "audit": 0, "total": 0}
    assert path.read_bytes() == before

    store = SQLiteStore(path)
    search = portfolio(spec)
    search.scratchpad = Scratchpad(
        confirmed_insights=["very long insight " * 100] * 20,
        dead_ends=["bad\nidea", "another failed idea", "third"],
    )
    saved = search.checkpoint_state()
    store.record_search_checkpoint(spec.campaign_id, saved)
    store.record_search_checkpoint(spec.campaign_id, saved)
    store.record_proposer_usage(spec.campaign_id, requests=1, input_tokens=20, output_tokens=5)
    with connection(path, read_only=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 1
        assert len(db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()) == 6
        assert (
            db.execute(
                "SELECT COUNT(*) FROM swarm_events WHERE kind='search_checkpoint'"
            ).fetchone()[0]
            == 1
        )
    status = campaign_status(path)
    assert status["proposer_usage"]["requests"] == 1
    memory = status["search_memory"]
    assert len(memory["scratchpad"]["confirmed_insights"]) == 1
    assert len(memory["scratchpad"]["confirmed_insights"][0]) <= 120
    assert len(memory["scratchpad"]["dead_ends"]) == 2
    assert "history" not in memory["program"]
    assert "Memory: 0 refreshes" in render_status(status)
    stream = io.StringIO()
    watch_campaign(path, None, once=True, stream=stream)
    assert "confirmed insights:" in stream.getvalue()


async def test_resume_without_checkpoint_replays_old_campaign(tmp_path: Path) -> None:
    spec = spec_for(max_trials=1)
    store = SQLiteStore(tmp_path / "old.sqlite")
    store.create_campaign(spec)
    finish(store, spec, 0, 0.1)
    search = portfolio(spec)
    await loop_for(store, spec, search).run()
    assert search._scratchpad_rounds == 0
    assert search._window_trials == 1
    assert search._observations_since_scratchpad == 1


@pytest.mark.parametrize("cancel_phase", ["distillation", "evolution"])
async def test_cancelled_meta_refresh_preserves_window_and_pending_rollback(
    tmp_path: Path,
    cancel_phase: str,
) -> None:
    spec = spec_for(max_trials=5)
    store = SQLiteStore(tmp_path / "cancelled.sqlite")
    store.create_campaign(spec)
    original = portfolio(spec)
    for i, score in enumerate((0.1, 0.9)):
        original.tell(finish(store, spec, i, score))
    await original._refresh_meta(spec)
    store.record_search_checkpoint(spec.campaign_id, original.checkpoint_state())
    # Distillation cancellation must preserve a regressing window for rollback.
    # Evolution cancellation must undo the partial evaluate_window mutation too.
    scores = (0.2, 0.3) if cancel_phase == "distillation" else (1.0, 2.0)
    for i, score in enumerate(scores, start=2):
        original.tell(finish(store, spec, i, score))
    expected = original.checkpoint_state()
    assert expected["program"]["pending_evaluation"] is True

    async def interrupted_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        fields = schema["properties"]
        if (
            cancel_phase == "distillation"
            and "working_hypotheses" in fields
            or cancel_phase == "evolution"
            and "program" in fields
        ):
            raise asyncio.CancelledError("interrupted provider call")
        return await generate(prompt, schema, seed)

    op = TextRewrite(interrupted_generate, "maximize score")
    cancelled = SearchPortfolio(
        spec,
        {op.name: op},
        context_policy=ContextPolicy(blind=False, coordination=False),
        scratchpad_interval=2,
        program="Initial strategy",
        evolve_program=True,
    )
    with pytest.raises(asyncio.CancelledError):
        await loop_for(store, spec, cancelled).run()
    assert store.search_checkpoint(spec.campaign_id) == expected

    resumed = portfolio(spec)
    await loop_for(SQLiteStore(store.path), spec, resumed).run()
    assert resumed.program_evolver is not None
    assert resumed._scratchpad_rounds == 2
    assert resumed.program_evolver.rollbacks == (1 if cancel_phase == "distillation" else 0)
    assert resumed.program_evolver.current_version == (0 if cancel_phase == "distillation" else 2)
    op = resumed.operators["llm-text-rewrite"]
    assert isinstance(op, TextRewrite)
    assert op._scratchpad == resumed.scratchpad
    assert op._research_program == resumed.program_evolver.prompt_text()
