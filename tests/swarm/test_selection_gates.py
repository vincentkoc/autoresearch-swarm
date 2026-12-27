"""Tests for hard metric constraints, reference baselines, and multi-seed falsification gates."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from research_swarm.swarm.interfaces import (
    Attempt,
    CampaignSpec,
    Candidate,
    MetricConstraint,
    ReferenceBaseline,
    Result,
    Trial,
)
from research_swarm.swarm.loop import SwarmLoop, candidate_key
from research_swarm.swarm.operators.config import from_spec, selection_from_spec
from research_swarm.swarm.operators.params import child
from research_swarm.swarm.operators.portfolio import ReplicatedSelection, SearchPortfolio
from research_swarm.swarm.population import Population
from research_swarm.swarm.selection import (
    compare_against_baselines,
    compare_seeds,
    evaluate_constraints,
    meets_baseline_floor,
)
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop


def _result(
    candidate: Candidate,
    metrics: dict[str, float],
    *,
    campaign_id: str = "gates",
    seed: int | None = None,
    fidelity: float | None = None,
    trial_id: str | None = None,
    status: str = "ok",
    feedback: dict[str, Any] | None = None,
) -> Result:
    resolved_seed = (
        seed if seed is not None else (candidate.seed if candidate.seed is not None else 0)
    )
    resolved_fidelity = (
        fidelity
        if fidelity is not None
        else (candidate.fidelity if candidate.fidelity is not None else 1.0)
    )
    tid = trial_id or f"{candidate.candidate_id}-s{resolved_seed}-f{resolved_fidelity}"
    trial = Trial(
        trial_id=tid,
        campaign_id=campaign_id,
        candidate=replace(candidate, seed=None, fidelity=None),
        seed=resolved_seed,
        fidelity=resolved_fidelity,
    )
    attempt = Attempt(
        attempt_id=f"att-{tid}",
        trial=trial,
        worker_id="worker",
        number=1,
        started_at=0.0,
    )
    return Result(
        attempt=attempt,
        status=status,  # type: ignore[arg-type]
        metrics=metrics,
        feedback=feedback or {},
    )


def _spec(**overrides: Any) -> CampaignSpec:
    defaults: dict[str, Any] = {
        "campaign_id": "gates",
        "evaluation_mode": "smoke",
        "metric": "speedup",
        "direction": "maximize",
        "command": ("eval",),
        "max_trials": 20,
        "max_workers": 2,
    }
    defaults.update(overrides)
    return CampaignSpec(**defaults)


class _DictBackend:
    """Deterministic in-memory backend keyed by candidate params['name'] and trial seed."""

    def __init__(self, table: dict[tuple[str, int], dict[str, float]]) -> None:
        self.table = table
        self.calls: list[tuple[str, str, int]] = []

    def free_slots(self, spec: CampaignSpec) -> int:
        return spec.max_workers

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        cand = attempt.trial.candidate
        name = str(cand.params.get("name", cand.candidate_id))
        seed = attempt.trial.seed
        self.calls.append((cand.candidate_id, name, seed))
        metrics = dict(self.table[(name, seed)])
        return Result(attempt=attempt, status="ok", metrics=metrics)


class _ScriptedOperator:
    """Operator that records every parent list passed to it and yields scripted children."""

    name = "scripted"

    def __init__(self, proposals: Sequence[Candidate]) -> None:
        self._queue = list(proposals)
        self.observed_parents: list[tuple[str, ...]] = []

    async def propose(
        self, spec: CampaignSpec, parents: Sequence[Candidate], k: int
    ) -> list[Candidate]:
        self.observed_parents.append(tuple(p.candidate_id for p in parents))
        if not parents or not self._queue:
            return []
        parent = parents[0]
        next_cand = self._queue.pop(0)
        return [replace(next_cand, parents=(parent.candidate_id,), operator=self.name)]


# ---------------------------------------------------------------------------
# 1. Spec & YAML validation + SQLite v1 compatibility
# ---------------------------------------------------------------------------


def test_load_spec_parses_constraints_baselines_and_confirmation(tmp_path: Path) -> None:
    payload = {
        "campaign_id": "yaml-gates",
        "metric": "speedup",
        "direction": "maximize",
        "evaluation_mode": "smoke",
        "command": ["python", "-c", "pass"],
        "max_trials": 12,
        "max_workers": 2,
        "candidates": [{"candidate_id": "base", "params": {"name": "base"}}],
        "constraints": [
            {"metric": "max_abs_err", "op": "<=", "threshold": 1e-4},
            {"metric": "vram_gb", "op": "<", "threshold": 16, "required": False},
        ],
        "reference_baselines": [
            {"name": "stock", "score": 1.0, "metrics": {"vram_gb": 12}},
            {"name": "torch_compile", "score": 1.25},
        ],
        "baseline_floor": "torch_compile",
        "confirmation_replicates": 3,
        "min_improvement_margin": 0.05,
        "require_confirmation_for_parents": True,
        "search": {"operators": ["param-mutate"], "space": {"x": [1, 2]}},
    }
    path = tmp_path / "campaign.yaml"
    path.write_text(json.dumps(payload), encoding="utf-8")
    spec = load_spec(path)
    assert spec.constraints == (
        MetricConstraint("max_abs_err", "<=", 1e-4, required=True),
        MetricConstraint("vram_gb", "<", 16.0, required=False),
    )
    assert spec.reference_baselines == (
        ReferenceBaseline("stock", 1.0, {"vram_gb": 12.0}),
        ReferenceBaseline("torch_compile", 1.25, {}),
    )
    assert spec.baseline_floor == "torch_compile"
    assert spec.confirmation_replicates == 3
    assert spec.min_improvement_margin == 0.05
    assert spec.require_confirmation_for_parents is True

    # SearchOptions factories inherit confirmation settings cleanly.
    portfolio = from_spec(spec)
    selection = selection_from_spec(spec)
    assert portfolio.selection is not None
    assert portfolio.selection.min_replicates == 3
    assert portfolio.require_confirmation_for_parents is True
    assert selection.min_replicates == 3
    assert selection.min_improvement_margin == 0.05


def test_spec_validation_rejects_invalid_constraints_baselines_and_confirmation(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Unsupported MetricConstraint op"):
        MetricConstraint("err", "!=", 0.1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite number"):
        MetricConstraint("err", "<=", math.nan)
    with pytest.raises(ValueError, match="Duplicate reference baseline"):
        _spec(
            reference_baselines=(
                ReferenceBaseline("stock", 1.0),
                ReferenceBaseline("stock", 1.2),
            )
        )
    with pytest.raises(ValueError, match="Unknown baseline_floor"):
        _spec(
            reference_baselines=(ReferenceBaseline("stock", 1.0),),
            baseline_floor="sota_ref",
        )
    with pytest.raises(ValueError, match="confirmation_replicates"):
        _spec(confirmation_replicates=0)
    with pytest.raises(ValueError, match="min_improvement_margin"):
        _spec(min_improvement_margin=-0.1)

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        json.dumps(
            {
                "campaign_id": "bad",
                "metric": "speedup",
                "direction": "maximize",
                "evaluation_mode": "smoke",
                "command": ["echo"],
                "max_trials": 1,
                "max_workers": 1,
                "candidates": [{"candidate_id": "a"}],
                "constraints": [{"metric": "vram", "op": "<=", "threshold": 8, "extra": 1}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unknown MetricConstraint field"):
        load_spec(bad_yaml)


def test_sqlite_store_resume_compatible_with_new_and_legacy_specs(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite"
    store = SQLiteStore(path)
    spec = _spec(
        constraints=(MetricConstraint("vram_gb", "<=", 16.0),),
        reference_baselines=(ReferenceBaseline("stock", 1.0, {"vram_gb": 12.0}),),
        baseline_floor="stock",
        confirmation_replicates=3,
        min_improvement_margin=0.05,
        require_confirmation_for_parents=True,
    )
    store.create_campaign(spec)
    # Re-opening with identical spec succeeds; modified constraint fails.
    SQLiteStore(path).create_campaign(spec)
    assert SQLiteStore(path).campaign_spec(spec.campaign_id) == spec
    with pytest.raises(ValueError, match="different spec"):
        SQLiteStore(path).create_campaign(replace(spec, confirmation_replicates=2))

    # Legacy stored JSON lacking the new optional fields still resumes with default CampaignSpec.
    legacy_path = tmp_path / "legacy.sqlite"
    legacy_spec = _spec(campaign_id="legacy")
    legacy_store = SQLiteStore(legacy_path)
    legacy_store.create_campaign(legacy_spec)
    with sqlite3.connect(legacy_path) as db:
        raw = json.loads(
            db.execute("SELECT spec FROM swarm_campaigns WHERE campaign_id='legacy'").fetchone()[0]
        )
        for field_name in (
            "constraints",
            "reference_baselines",
            "baseline_floor",
            "confirmation_replicates",
            "min_improvement_margin",
            "require_confirmation_for_parents",
        ):
            raw.pop(field_name, None)
        db.execute(
            "UPDATE swarm_campaigns SET spec=? WHERE campaign_id='legacy'",
            (json.dumps(raw, sort_keys=True),),
        )
    SQLiteStore(legacy_path).create_campaign(legacy_spec)


# ---------------------------------------------------------------------------
# 2. Hard Metric Constraints & Advisory Constraints
# ---------------------------------------------------------------------------


def test_evaluate_constraints_all_operators_and_structured_violations() -> None:
    constraints = (
        MetricConstraint("le", "<=", 10.0),
        MetricConstraint("lt", "<", 10.0),
        MetricConstraint("ge", ">=", 1.0),
        MetricConstraint("gt", ">", 1.0),
        MetricConstraint("eq", "==", 0.0),
        MetricConstraint("advisory", "<=", 5.0, required=False),
    )
    passing = evaluate_constraints(
        {"le": 10.0, "lt": 9.9, "ge": 1.0, "gt": 1.1, "eq": 0.0, "advisory": 8.0},
        constraints,
    )
    assert passing.satisfied is True
    assert passing.required_violations == ()
    assert len(passing.advisory_violations) == 1
    assert passing.advisory_violations[0].metric == "advisory"
    assert passing.advisory_violations[0].observed == 8.0
    assert passing.advisory_violations[0].reason == "violated"

    failing = evaluate_constraints(
        {"le": 10.1, "lt": 10.0, "ge": 1.0, "gt": math.nan, "advisory": 1.0},
        constraints,
    )
    assert failing.satisfied is False
    by_metric = {v.metric: v for v in failing.required_violations}
    assert set(by_metric) == {"le", "lt", "gt", "eq"}
    assert by_metric["le"].reason == "violated" and by_metric["le"].observed == 10.1
    assert by_metric["lt"].reason == "violated" and by_metric["lt"].observed == 10.0
    assert by_metric["gt"].reason == "non_finite" and by_metric["gt"].observed is None
    assert by_metric["eq"].reason == "missing" and by_metric["eq"].observed is None


@pytest.mark.asyncio
async def test_constraint_violation_disqualifies_high_score_from_promotion_and_parents(
    tmp_path: Path,
) -> None:
    constraints = (
        MetricConstraint("max_abs_err", "<=", 1e-4, required=True),
        MetricConstraint("vram_gb", "<=", 16.0, required=True),
        MetricConstraint("compile_s", "<=", 5.0, required=False),
    )
    spec = _spec(
        constraints=constraints,
        candidates=(
            Candidate(candidate_id="cheater", params={"name": "cheater"}),
            Candidate(candidate_id="valid", params={"name": "valid"}),
        ),
        max_trials=2,
        max_workers=1,
    )
    # Population direct check
    pop = Population(spec)
    cheater_res = _result(
        spec.candidates[0],
        {"speedup": 9.5, "max_abs_err": 0.05, "vram_gb": 24.0, "compile_s": 1.0},
    )
    valid_res = _result(
        spec.candidates[1],
        {"speedup": 1.4, "max_abs_err": 1e-6, "vram_gb": 10.0, "compile_s": 8.0},
    )
    pop.add(cheater_res)
    pop.add(valid_res)
    assert pop.disqualified(1.0, "cheater") is True
    assert pop.disqualified(1.0, "valid") is False
    cheater_eval = pop.constraint_evaluation(1.0, "cheater")
    assert cheater_eval.satisfied is False
    assert {v.metric for v in cheater_eval.required_violations} == {"max_abs_err", "vram_gb"}
    valid_eval = pop.constraint_evaluation(1.0, "valid")
    assert valid_eval.satisfied is True
    assert [v.metric for v in valid_eval.advisory_violations] == ["compile_s"]
    assert [r.result.attempt.trial.candidate.candidate_id for r in pop.ranked()] == ["valid"]

    # SwarmLoop promotion check
    backend = _DictBackend(
        {
            ("cheater", 0): {"speedup": 9.5, "max_abs_err": 0.05, "vram_gb": 24.0, "compile_s": 1},
            ("valid", 0): {"speedup": 1.4, "max_abs_err": 1e-6, "vram_gb": 10.0, "compile_s": 8},
        }
    )
    store = SQLiteStore(tmp_path / "constraints.sqlite")
    loop = SwarmLoop(spec, store, backend, WorkerLoop(store, backend, "w"))
    summary = await loop.run()
    assert summary.selected is not None
    assert summary.selected.result.attempt.trial.candidate.candidate_id == "valid"
    assert summary.selected.score == pytest.approx(1.4)

    # SearchPortfolio parent selection across all parent modes (cmp, island, pareto, map_elites)
    for mode in ("cmp", "island", "pareto", "map_elites"):
        op = _ScriptedOperator([Candidate(candidate_id="next", params={"name": "next"})])
        portfolio = SearchPortfolio(
            spec,
            {op.name: op},
            parent_selection=mode,
            descriptors=("vram_gb",) if mode == "map_elites" else (),
        )
        portfolio.tell(cheater_res)
        portfolio.tell(valid_res)
        parents = portfolio._parents()
        assert [p.candidate_id for p in parents] == ["valid"], f"mode={mode}"
        assert candidate_key(spec.candidates[0]) in portfolio.disqualified
        assert portfolio.disqualified[candidate_key(spec.candidates[0])].satisfied is False


def test_constraint_violation_on_later_replicate_disqualifies_candidate() -> None:
    spec = _spec(
        constraints=(MetricConstraint("vram_gb", "<=", 16.0),),
        confirmation_replicates=2,
    )
    cand = Candidate(candidate_id="oom-on-s1", params={"name": "oom"})
    rep1 = child(cand, "replicate", seed=1, fidelity=1.0)
    archive = [
        _result(cand, {"speedup": 3.0, "vram_gb": 12.0}, seed=0),
        _result(rep1, {"speedup": 3.1, "vram_gb": 20.0}, seed=1),
    ]
    selection = ReplicatedSelection(spec, min_replicates=2)
    evaluation = selection.evaluate(archive)
    assert evaluation.selected is None
    assert candidate_key(cand) in evaluation.disqualified
    assert evaluation.groups == {}


# ---------------------------------------------------------------------------
# 3. Named Reference Baselines & Baseline Floor
# ---------------------------------------------------------------------------


def test_reference_baselines_comparison_and_floor_helper() -> None:
    baselines = (
        ReferenceBaseline("stock", 1.0, {"latency_ms": 10.0, "vram_gb": 8.0}),
        ReferenceBaseline("torch_compile", 1.3, {"latency_ms": 7.5}),
        ReferenceBaseline("sota_ref", 1.8),
    )
    cmps = compare_against_baselines(
        1.45,
        baselines,
        minimize=False,
        metrics={"latency_ms": 6.5, "vram_gb": 7.0},
    )
    assert cmps["stock"].beats is True
    assert cmps["stock"].improvement == pytest.approx(0.45)
    assert cmps["stock"].metric_deltas == {"latency_ms": pytest.approx(-3.5), "vram_gb": -1.0}
    assert cmps["torch_compile"].beats is True
    assert cmps["sota_ref"].beats is False
    assert cmps["sota_ref"].improvement == pytest.approx(-0.35)

    # Margin floor check (requires improvement >= min_margin)
    assert (
        meets_baseline_floor(
            1.34, baselines, "torch_compile", minimize=False, min_margin=0.05
        ).beats
        is False
    )
    assert (
        meets_baseline_floor(
            1.35, baselines, "torch_compile", minimize=False, min_margin=0.05
        ).beats
        is True
    )
    # Tie does not beat floor when margin == 0
    assert meets_baseline_floor(1.3, baselines, "torch_compile", minimize=False).beats is False


@pytest.mark.asyncio
async def test_baseline_floor_blocks_sub_floor_promotion_until_beaten(tmp_path: Path) -> None:
    baselines = (
        ReferenceBaseline("stock", 1.0),
        ReferenceBaseline("torch_compile", 1.5),
    )
    # Campaign 1: candidate beats stock (1.2) but does NOT beat baseline_floor torch_compile (1.5).
    base = Candidate(candidate_id="sub-floor", params={"name": "sub"})
    spec_blocked = _spec(
        campaign_id="floor-blocked",
        reference_baselines=baselines,
        baseline_floor="torch_compile",
        candidates=(base,),
        max_trials=1,
        max_workers=1,
    )
    backend_blocked = _DictBackend({("sub", 0): {"speedup": 1.2}})
    store1 = SQLiteStore(tmp_path / "floor1.sqlite")
    summary1 = await SwarmLoop(
        spec_blocked, store1, backend_blocked, WorkerLoop(store1, backend_blocked, "w")
    ).run()
    assert summary1.selected is None

    # Campaign 2: sub-floor candidate can still serve as parent to climb above torch_compile.
    winner = Candidate(candidate_id="above-floor", params={"name": "above"})
    op = _ScriptedOperator([winner])
    spec_climb = _spec(
        campaign_id="floor-climb",
        reference_baselines=baselines,
        baseline_floor="torch_compile",
        candidates=(base,),
        max_trials=2,
        max_workers=1,
    )
    portfolio = SearchPortfolio(spec_climb, {op.name: op})
    backend_climb = _DictBackend(
        {
            ("sub", 0): {"speedup": 1.2},
            ("above", 0): {"speedup": 1.75},
        }
    )
    store2 = SQLiteStore(tmp_path / "floor2.sqlite")
    summary2 = await SwarmLoop(
        spec_climb,
        store2,
        backend_climb,
        WorkerLoop(store2, backend_climb, "w"),
        proposer=portfolio,
    ).run()
    assert op.observed_parents == [("sub-floor",)]
    assert summary2.selected is not None
    assert summary2.selected.result.attempt.trial.candidate.candidate_id == "above-floor"
    assert summary2.selected.score == pytest.approx(1.75)


# ---------------------------------------------------------------------------
# 4. Multi-Seed Falsification Gate & Noisy-Elite Guard
# ---------------------------------------------------------------------------


def test_compare_seeds_paired_cancellation_spike_rejection_and_margin() -> None:
    # Shared seed-difficulty shifts cancel under paired comparison.
    incumbent_shifted = {0: 10.0, 1: 0.0, 2: -10.0}
    winner_shifted = {0: 10.5, 1: 0.5, 2: -9.5}
    paired_win = compare_seeds(incumbent_shifted, winner_shifted, minimize=False, min_replicates=3)
    assert paired_win.decision == "promote"
    assert paired_win.paired_seeds == 3
    assert paired_win.gain == pytest.approx(0.5)

    # Single-seed spike fails multi-seed confidence despite positive mean.
    incumbent = {0: 1.0, 1: 1.0, 2: 1.0}
    spike = {0: 3.0, 1: 1.0, 2: 1.0}
    spike_cmp = compare_seeds(incumbent, spike, minimize=False, min_replicates=3)
    assert spike_cmp.decision == "retain"
    assert spike_cmp.z_score == pytest.approx(1.0)
    assert spike_cmp.reason == "insufficient_confidence"

    # min_improvement_margin blocks small noise-free gain and allows >= margin.
    tiny = {0: 1.02, 1: 1.02, 2: 1.02}
    margin_reject = compare_seeds(
        incumbent,
        tiny,
        minimize=False,
        min_replicates=3,
        min_improvement_margin=0.05,
    )
    assert margin_reject.decision == "retain"
    assert margin_reject.reason == "below_margin"

    solid = {0: 1.06, 1: 1.06, 2: 1.06}
    margin_accept = compare_seeds(
        incumbent,
        solid,
        minimize=False,
        min_replicates=3,
        min_improvement_margin=0.05,
    )
    assert margin_accept.decision == "promote"
    assert margin_accept.reason == "promoted"


@pytest.mark.asyncio
async def test_multiseed_falsification_gate_rejects_spike_and_promotes_winner(
    tmp_path: Path,
) -> None:
    base = Candidate(candidate_id="base", params={"name": "base"})
    spike = Candidate(candidate_id="spike", params={"name": "spike"})
    winner = Candidate(candidate_id="winner", params={"name": "winner"})
    after_winner = Candidate(candidate_id="after-winner", params={"name": "after"})

    op = _ScriptedOperator([spike, winner, after_winner])
    spec = _spec(
        campaign_id="falsification-e2e",
        candidates=(base,),
        confirmation_replicates=3,
        min_improvement_margin=0.1,
        require_confirmation_for_parents=True,
        max_trials=10,
        max_workers=1,
    )
    portfolio = SearchPortfolio(spec, {op.name: op}, parent_selection="cmp")

    # base: steady 1.0 across seeds 0, 1, 2
    # spike: huge 2.5 on seed 0, collapses on seeds 1 (0.5) & 2 (0.6) -> falsified_multiseed
    # winner: consistent 1.6 / 1.65 / 1.55 across seeds 0, 1, 2 -> confirmed & promoted!
    # after: worse than winner (1.1) on seed 0 -> should not waste confirmation replicates
    backend = _DictBackend(
        {
            ("base", 0): {"speedup": 1.0},
            ("base", 1): {"speedup": 1.0},
            ("base", 2): {"speedup": 1.0},
            ("spike", 0): {"speedup": 2.5},
            ("spike", 1): {"speedup": 0.5},
            ("spike", 2): {"speedup": 0.6},
            ("winner", 0): {"speedup": 1.6},
            ("winner", 1): {"speedup": 1.65},
            ("winner", 2): {"speedup": 1.55},
            ("after", 0): {"speedup": 1.1},
        }
    )

    incumbent_history: list[tuple[str, int, str | None]] = []

    def on_result(res: Result, inc: Any, done: int, total: int) -> None:
        name = str(res.attempt.trial.candidate.params["name"])
        inc_name = (
            str(inc.result.attempt.trial.candidate.params["name"]) if inc is not None else None
        )
        incumbent_history.append((name, res.attempt.trial.seed, inc_name))

    store = SQLiteStore(tmp_path / "falsification.sqlite")
    loop = SwarmLoop(
        spec,
        store,
        backend,
        WorkerLoop(store, backend, "w"),
        proposer=portfolio,
        on_result=on_result,
    )
    summary = await loop.run()

    # Execution order: base confirmed (0,1,2) -> spike (0) triggers immediate confirmation (1,2)
    # -> winner (0) triggers immediate confirmation (1,2) -> after (0) does NOT trigger replicates.
    assert [(name, seed) for _, name, seed in backend.calls] == [
        ("base", 0),
        ("base", 1),
        ("base", 2),
        ("spike", 0),
        ("spike", 1),
        ("spike", 2),
        ("winner", 0),
        ("winner", 1),
        ("winner", 2),
        ("after", 0),
    ]

    # Spike NEVER became incumbent, even right after its 2.5 seed-0 spike!
    assert all(inc_name != "spike" for _, _, inc_name in incumbent_history)
    # Incumbent stayed None until base completed all 3 confirmation seeds.
    assert incumbent_history[0][2] is None
    assert incumbent_history[1][2] is None
    assert incumbent_history[2][2] == "base"
    # Incumbent stayed base through spike's 3 seeds and winner's first 2 seeds, then became winner.
    assert incumbent_history[3][2] == "base"
    assert incumbent_history[5][2] == "base"
    assert incumbent_history[7][2] == "base"
    assert incumbent_history[8][2] == "winner"

    # Final confirmed incumbent is winner with 3 replicates and mean 1.6.
    assert summary.selected is not None
    assert summary.selected.result.attempt.trial.candidate.params == {"name": "winner"}
    assert summary.selected.replicates == 3
    assert summary.selected.score == pytest.approx(1.6)

    # Spike is recorded as falsified_multiseed in both loop and portfolio.
    spike_key = candidate_key(spike)
    assert spike_key in loop.falsified
    assert loop.falsified[spike_key].reason == "falsified_multiseed"
    assert loop.falsified[spike_key].candidate_id == "spike"
    assert spike_key in portfolio.falsified
    assert portfolio.falsified[spike_key].reason == "falsified_multiseed"

    # Noisy-elite guard: spike NEVER appeared in parents (spawned zero child lineages).
    # First proposal happens only after base confirmed; after winner confirms, winner leads parents.
    assert op.observed_parents[0] == ("base",)
    assert op.observed_parents[1] == ("base",)
    assert "winner" in op.observed_parents[2]
    assert all("spike" not in parents for parents in op.observed_parents)


@pytest.mark.asyncio
async def test_noisy_elite_guard_blocks_unconfirmed_map_elites_island_founders() -> None:
    base = Candidate(candidate_id="base", params={"name": "base"})
    spike = Candidate(candidate_id="spike", params={"name": "spike"}, parents=("base",))
    winner = Candidate(candidate_id="winner", params={"name": "winner"}, parents=("base",))
    spec = _spec(
        campaign_id="gates",
        candidates=(base,),
        confirmation_replicates=3,
        require_confirmation_for_parents=True,
        max_trials=12,
        max_workers=2,
    )
    op = _ScriptedOperator([])
    portfolio = SearchPortfolio(
        spec,
        {op.name: op},
        parent_selection="map_elites",
        descriptors=("vram_gb",),
        islands=2,
    )
    # Seed 0 of base: unconfirmed -> map_elites stays empty and _parents() returns [].
    portfolio.tell(_result(base, {"speedup": 1.0, "vram_gb": 4.0}, seed=0))
    assert portfolio.map_elites is not None
    assert portfolio.map_elites.elites() == []
    assert portfolio._parents() == []

    # Complete base seeds 1 and 2 -> base confirmed and admitted to map_elites.
    portfolio.tell(
        _result(child(base, "replicate", seed=1), {"speedup": 1.0, "vram_gb": 4.0}, seed=1)
    )
    portfolio.tell(
        _result(child(base, "replicate", seed=2), {"speedup": 1.0, "vram_gb": 4.0}, seed=2)
    )
    assert [e.candidate_id for e in portfolio.map_elites.elites()] == ["base"]
    assert [p.candidate_id for p in portfolio._parents()] == ["base"]

    # Single-seed spike on a brand-new descriptor cell (vram_gb=12.0):
    # MUST NOT enter map_elites or become an island founder while unconfirmed!
    portfolio.tell(_result(spike, {"speedup": 4.0, "vram_gb": 12.0}, seed=0))
    assert [e.candidate_id for e in portfolio.map_elites.elites()] == ["base"]
    assert [p.candidate_id for p in portfolio._parents()] == ["base"]

    # Spike fails confirmation on seeds 1 and 2 -> falsified_multiseed, NEVER enters map_elites.
    portfolio.tell(
        _result(child(spike, "replicate", seed=1), {"speedup": 0.4, "vram_gb": 12.0}, seed=1)
    )
    portfolio.tell(
        _result(child(spike, "replicate", seed=2), {"speedup": 0.5, "vram_gb": 12.0}, seed=2)
    )
    assert candidate_key(spike) in portfolio.falsified
    assert [e.candidate_id for e in portfolio.map_elites.elites()] == ["base"]
    assert [p.candidate_id for p in portfolio._parents()] == ["base"]

    # Genuine winner confirms across 3 seeds -> admitted to map_elites cleanly!
    portfolio.tell(_result(winner, {"speedup": 1.8, "vram_gb": 8.0}, seed=0))
    assert [e.candidate_id for e in portfolio.map_elites.elites()] == ["base"]
    portfolio.tell(
        _result(child(winner, "replicate", seed=1), {"speedup": 1.85, "vram_gb": 8.0}, seed=1)
    )
    portfolio.tell(
        _result(child(winner, "replicate", seed=2), {"speedup": 1.75, "vram_gb": 8.0}, seed=2)
    )
    assert {e.candidate_id for e in portfolio.map_elites.elites()} == {"base", "winner"}
    assert "spike" not in {e.candidate_id for e in portfolio.map_elites.elites()}


@pytest.mark.asyncio
async def test_default_spec_preserves_single_seed_backward_compatibility(tmp_path: Path) -> None:
    base = Candidate(candidate_id="base", params={"name": "base"})
    challenger = Candidate(candidate_id="fast", params={"name": "fast"})
    op = _ScriptedOperator([challenger])
    spec = _spec(
        campaign_id="compat",
        candidates=(base,),
        max_trials=2,
        max_workers=1,
    )
    assert spec.confirmation_replicates == 1
    assert spec.min_improvement_margin == 0.0
    assert spec.require_confirmation_for_parents is False
    assert spec.constraints == ()
    assert spec.reference_baselines == ()
    assert spec.baseline_floor is None

    portfolio = SearchPortfolio(spec, {op.name: op})
    backend = _DictBackend({("base", 0): {"speedup": 1.0}, ("fast", 0): {"speedup": 1.5}})
    store = SQLiteStore(tmp_path / "compat.sqlite")
    summary = await SwarmLoop(
        spec, store, backend, WorkerLoop(store, backend, "w"), proposer=portfolio
    ).run()
    assert [(name, seed) for _, name, seed in backend.calls] == [("base", 0), ("fast", 0)]
    assert summary.selected is not None
    assert summary.selected.result.attempt.trial.candidate.candidate_id == "fast"
    assert summary.selected.replicates == 1


@pytest.mark.asyncio
async def test_parallel_workers_prioritize_distinct_confirmation_seeds_and_guard_crossover() -> (
    None
):
    base = Candidate(candidate_id="base", params={"name": "base"})
    spike = Candidate(candidate_id="spike", params={"name": "spike"}, parents=("base",))
    spec = _spec(
        candidates=(base,),
        confirmation_replicates=3,
        require_confirmation_for_parents=True,
        max_trials=12,
        max_workers=3,
    )
    op = _ScriptedOperator([])
    portfolio = SearchPortfolio(spec, {op.name: op}, parent_selection="cmp")

    # Confirm base across 3 seeds
    archive = [
        _result(base, {"speedup": 1.0}, seed=0, feedback={"case_scores": {"c1": 1.0, "c2": 0.5}}),
        _result(
            child(base, "replicate", seed=1),
            {"speedup": 1.0},
            seed=1,
            feedback={"case_scores": {"c1": 1.0, "c2": 0.5}},
        ),
        _result(
            child(base, "replicate", seed=2),
            {"speedup": 1.0},
            seed=2,
            feedback={"case_scores": {"c1": 1.0, "c2": 0.5}},
        ),
    ]
    # Spike looks complementary on seed 0 with high score
    archive.append(
        _result(spike, {"speedup": 3.0}, seed=0, feedback={"case_scores": {"c1": 0.5, "c2": 3.0}})
    )
    for r in archive:
        portfolio.tell(r)

    # With k=2, followups immediately schedule BOTH distinct confirmation seeds (1 and 2)
    followups = portfolio._followups(2)
    assert [(c.params["name"], c.operator, c.seed) for c in followups] == [
        ("spike", "replicate", 1),
        ("spike", "replicate", 2),
    ]
    # Crossover parents MUST NOT include unconfirmed spike
    crossover_parents = portfolio._crossover_parents(portfolio._parents())
    assert [p.candidate_id for p in crossover_parents] == ["base"]
