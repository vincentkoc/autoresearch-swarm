"""Tests for progress-adaptive exploration, contrastive pairs, and lineage reflection."""

from __future__ import annotations

import json
import random
from dataclasses import replace
from typing import Any

import pytest

from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.operators import CodeCrossover, CodeDiff, ParamMutation, TextRewrite
from research_swarm.swarm.operators.adaptive import (
    AdaptiveExplorationState,
    AdaptiveExplorer,
    build_contrastive_pairs,
    build_lineage_trajectories,
)
from research_swarm.swarm.operators.coordination import ContextPolicy
from research_swarm.swarm.operators.portfolio import SearchPortfolio


def _spec(**kwargs: Any) -> CampaignSpec:
    defaults: dict[str, Any] = {
        "campaign_id": "adaptive-test",
        "metric": "loss",
        "direction": "minimize",
        "command": ("eval",),
        "max_trials": 30,
        "max_workers": 4,
        "max_attempts": 1,
        "seed": 7,
    }
    defaults.update(kwargs)
    return CampaignSpec(**defaults)


def _obs(
    spec: CampaignSpec,
    candidate: Candidate,
    score: float | None,
    *,
    attempt_id: str | None = None,
    status: str = "ok",
    extra_metrics: dict[str, float] | None = None,
    feedback: dict[str, Any] | None = None,
    error: str | None = None,
    seed: int = 0,
    fidelity: float = 1.0,
) -> Result:
    trial = Trial(
        trial_id=attempt_id or f"{candidate.candidate_id}-s{seed}-f{fidelity}",
        campaign_id=spec.campaign_id,
        candidate=replace(candidate, seed=None, fidelity=None),
        seed=seed,
        fidelity=fidelity,
    )
    attempt = Attempt(
        attempt_id=attempt_id or f"att-{candidate.candidate_id}-s{seed}-f{fidelity}",
        trial=trial,
        worker_id="worker-1",
        number=1,
        started_at=0.0,
    )
    metrics: dict[str, float] = dict(extra_metrics or {})
    if score is not None:
        metrics[spec.metric] = score
    return Result(
        attempt=attempt,
        status=status,  # type: ignore[arg-type]
        metrics=metrics,
        feedback=dict(feedback or {}),
        error=error,
    )


def test_adaptive_explorer_ramps_during_stagnation_and_tightens_on_compounding_gains() -> None:
    explorer = AdaptiveExplorer(
        islands=1,
        window_size=8,
        min_exploration=0.10,
        max_exploration=0.75,
        base_exploration=0.30,
        stagnation_scale=5,
        base_novelty_threshold=0.90,
        min_novelty_threshold=0.65,
        max_novelty_threshold=0.98,
        minimize=True,
    )
    assert explorer.exploration_rate == pytest.approx(0.30)
    assert explorer.stagnation_count == 0
    assert explorer.improvement_velocity == pytest.approx(0.0)
    assert explorer.novelty_threshold() == pytest.approx(0.90)

    # First baseline observation sets best_score without falsely triggering stagnation.
    baseline_rate = explorer.observe(score=1.0)
    assert baseline_rate == pytest.approx(0.30)
    assert explorer.best_score == pytest.approx(1.0)
    assert explorer.stagnation_count == 0

    # Compounding gains monotonically tighten exploration toward min_exploration.
    exploit_rates: list[float] = []
    for score in (0.9, 0.8, 0.7, 0.6, 0.5, 0.4):
        exploit_rates.append(explorer.observe(score=score))
    assert all(exploit_rates[i] >= exploit_rates[i + 1] for i in range(len(exploit_rates) - 1))
    assert 0.10 <= exploit_rates[-1] < 0.15
    assert explorer.stagnation_count == 0
    assert explorer.consecutive_improvements == 6
    assert explorer.improvement_velocity == pytest.approx(1.0)
    assert explorer.regime == "exploit"
    assert explorer.novelty_threshold() > 0.90
    assert explorer.parent_novelty_weight(0.25) < 0.25

    # Consecutive non-improving evaluations monotonically ramp exploration & novelty pressure.
    stagnation_rates: list[float] = []
    for _ in range(12):
        stagnation_rates.append(explorer.observe(score=0.55))
    assert all(
        stagnation_rates[i] <= stagnation_rates[i + 1] for i in range(len(stagnation_rates) - 1)
    )
    assert explorer.stagnation_count == 12
    assert 0.65 < stagnation_rates[-1] <= 0.75
    assert explorer.improvement_velocity == pytest.approx(0.0)
    assert explorer.regime == "explore"
    # Lower structural threshold = stricter novelty filter = higher diversity pressure.
    assert 0.65 <= explorer.novelty_threshold() < 0.72
    assert explorer.parent_novelty_weight(0.25) > 0.60

    # A breakthrough improvement resets stagnation and pulls exploration back down.
    recovered_rate = explorer.observe(score=0.1)
    assert explorer.stagnation_count == 0
    assert recovered_rate < stagnation_rates[-1]
    assert recovered_rate < 0.30


def test_adaptive_explorer_maximize_direction() -> None:
    explorer = AdaptiveExplorer(minimize=False, base_exploration=0.30)
    explorer.observe(score=10.0)
    r_gain = explorer.observe(score=12.0)
    assert r_gain < 0.30
    assert explorer.best_score == pytest.approx(12.0)

    r_stag = explorer.observe(score=11.0)
    assert r_stag > 0.30
    assert explorer.stagnation_count == 1


def test_adaptive_explorer_island_weights_shift_and_broaden() -> None:
    explorer = AdaptiveExplorer(islands=3, window_size=8, stagnation_scale=4)

    # Island 1 compounds gains while islands 0 and 2 stall.
    for _ in range(4):
        explorer.observe(improved=False, island=0)
        explorer.observe(improved=False, island=2)
    for _ in range(6):
        explorer.observe(improved=True, gain=0.2, island=1)

    rates = explorer.island_improvement_rates()
    assert rates[1] == pytest.approx(1.0)
    assert rates[0] == pytest.approx(0.0)
    assert rates[2] == pytest.approx(0.0)

    exploit_weights = explorer.island_weights()
    assert sum(exploit_weights) == pytest.approx(1.0)
    assert exploit_weights[1] > 0.85
    assert exploit_weights[1] > exploit_weights[0]
    assert exploit_weights[1] > exploit_weights[2]

    # Now enter global stagnation: island weights must broaden and boost under-sampled islands.
    for _ in range(10):
        explorer.observe(improved=False, island=1)

    stagnant_weights = explorer.island_weights()
    assert sum(stagnant_weights) == pytest.approx(1.0)
    # Island 1 was heavily exploited and now stalled; weights flatten toward islands 0 and 2.
    assert stagnant_weights[1] < exploit_weights[1]
    assert min(stagnant_weights[0], stagnant_weights[2]) > 0.25

    rng = random.Random(42)
    picks = [explorer.select_island(rng, eligible=[0, 2]) for _ in range(20)]
    assert all(p in (0, 2) for p in picks)


def test_adaptive_explorer_checkpoint_restore_roundtrip_and_validation() -> None:
    original = AdaptiveExplorer(
        islands=2,
        window_size=6,
        min_exploration=0.12,
        max_exploration=0.72,
        base_exploration=0.32,
        base_novelty_threshold=0.92,
        minimize=True,
    )
    original.observe(score=1.0, island=0)
    original.observe(score=0.8, island=0)
    original.observe(score=0.9, island=1)
    original.observe(score=0.95, island=1)

    raw_json = json.dumps(original.checkpoint_state(), allow_nan=False)
    decoded = json.loads(raw_json)
    state_model = AdaptiveExplorationState.model_validate(decoded)
    assert state_model.total_observations == 4
    assert state_model.stagnation_count == 2

    restored = AdaptiveExplorer(islands=2)
    restored.restore_state(decoded)
    assert restored.checkpoint_state() == original.checkpoint_state()
    assert restored.exploration_rate == pytest.approx(original.exploration_rate)
    assert restored.improvement_velocity == pytest.approx(original.improvement_velocity)
    assert restored.novelty_threshold() == pytest.approx(original.novelty_threshold())
    assert restored.island_weights() == pytest.approx(original.island_weights())

    # Continued observations after restore must match identically.
    for score, isl in ((0.5, 0), (0.6, 1), (0.4, 0)):
        assert restored.observe(score=score, island=isl) == pytest.approx(
            original.observe(score=score, island=isl)
        )
    assert restored.checkpoint_state() == original.checkpoint_state()

    wrong_islands = AdaptiveExplorer(islands=3)
    with pytest.raises(ValueError, match="islands"):
        wrong_islands.restore_state(decoded)

    with pytest.raises(ValueError, match="min_exploration"):
        AdaptiveExplorer(min_exploration=0.6, base_exploration=0.3, max_exploration=0.8)


def test_contrastive_pairs_prefer_shared_parent_regressed_sibling_and_exact_delta() -> None:
    spec = _spec(metric="loss", direction="minimize")
    parent = Candidate(candidate_id="p0", family="fam-a", params={"lr": 0.1, "wd": 0.1})
    win_sib = Candidate(
        candidate_id="c_win",
        family="fam-a",
        parents=("p0",),
        operator="param-mutate",
        params={"lr": 0.01, "wd": 0.1},
    )
    reg_sib = Candidate(
        candidate_id="c_reg",
        family="fam-a",
        parents=("p0",),
        operator="param-mutate",
        params={"lr": 0.5, "wd": 0.1},
    )
    unrelated_bad = Candidate(
        candidate_id="other_bad",
        family="fam-b",
        operator="seed",
        params={"lr": 2.0, "wd": 0.0},
    )

    results = [
        _obs(spec, parent, 1.0),
        _obs(
            spec,
            win_sib,
            0.6,
            feedback={"summary": "converged smoothly", "case_scores": {"easy": 0.9}},
            extra_metrics={"selection": 999.0},
        ),
        _obs(
            spec,
            reg_sib,
            1.3,
            feedback={"summary": "diverged gradient", "failing_tests": ["test_stability"]},
            extra_metrics={"confirmation": -999.0},
        ),
        _obs(spec, unrelated_bad, 2.5),
    ]

    pairs = build_contrastive_pairs(
        results,
        [parent, win_sib, reg_sib, unrelated_bad],
        metric="loss",
        direction="minimize",
        max_pairs=1,
        rationales={"c_win": "lower lr stabilizes loss", "c_reg": "aggressive lr"},
    )
    assert len(pairs) == 1
    pair = pairs[0]
    assert pair.winner_id == "c_win"
    assert pair.loser_id == "c_reg"
    assert pair.relation == "shared_parent"
    assert pair.shared_parent_id == "p0"
    assert pair.metric_delta == pytest.approx(0.7)
    assert pair.param_diff == {"lr": {"loser": 0.5, "winner": 0.01}}
    assert pair.winner_feedback == {"summary": "converged smoothly", "case_scores": {"easy": 0.9}}
    assert pair.loser_feedback == {
        "summary": "diverged gradient",
        "failing_tests": ["test_stability"],
    }
    assert pair.winner_rationale == "lower lr stabilizes loss"

    prompt_dict = pair.as_prompt_dict()
    serialized = json.dumps(prompt_dict)
    assert "selection" not in serialized
    assert "confirmation" not in serialized
    assert prompt_dict["metric_delta"] == pytest.approx(0.7)


def test_contrastive_pairs_respect_bounds_direction_fidelity_and_disqualification() -> None:
    spec = _spec(metric="score", direction="maximize")
    huge_diff_win = "--- a/model.py\n+++ b/model.py\n@@ -1 +1 @@\n" + "\n".join(
        f"+line_{i} = {i} * 2" for i in range(120)
    )
    huge_diff_lose = "--- a/model.py\n+++ b/model.py\n@@ -1 +1 @@\n" + "\n".join(
        f"+bad_line_{i} = {i}" for i in range(120)
    )
    root = Candidate(candidate_id="root", family="code")
    c_win = Candidate(candidate_id="win", family="code", parents=("root",), diff=huge_diff_win)
    c_lose = Candidate(candidate_id="lose", family="code", parents=("root",), diff=huge_diff_lose)
    c_low_fid = Candidate(candidate_id="low_fid", family="code", parents=("root",), text="fast")
    c_disq = Candidate(candidate_id="disq", family="code", parents=("root",), text="invalid")

    results = [
        _obs(spec, root, 10.0, fidelity=1.0),
        _obs(spec, c_win, 25.0, fidelity=1.0, extra_metrics={"confirmation": -123.0}),
        _obs(spec, c_lose, 5.0, fidelity=1.0, extra_metrics={"selection": 456.0}),
        _obs(spec, c_low_fid, 1.0, fidelity=0.25),
        _obs(spec, c_disq, 99.0, fidelity=1.0),
    ]

    from research_swarm.swarm.loop import candidate_key

    pairs = build_contrastive_pairs(
        results,
        metric="score",
        direction="maximize",
        max_pairs=3,
        max_summary_chars=120,
        max_diff_chars=180,
        disqualified_keys={candidate_key(c_disq)},
    )
    assert pairs
    assert pairs[0].winner_id == "win"
    assert pairs[0].loser_id == "lose"
    assert pairs[0].metric_delta == pytest.approx(20.0)
    assert all(p.winner_id != "disq" and p.loser_id != "disq" for p in pairs)
    assert all(p.winner_id != "low_fid" and p.loser_id != "low_fid" for p in pairs)

    prompt_dict = pairs[0].as_prompt_dict(max_summary_chars=120, max_diff_chars=180)
    assert len(prompt_dict["winner"]["summary"]) <= 120
    assert len(prompt_dict["loser"]["summary"]) <= 120
    assert len(prompt_dict["diff_summary"]) <= 180
    serialized = json.dumps(prompt_dict)
    assert "confirmation" not in serialized
    assert "selection" not in serialized


def test_lineage_trajectory_summarizes_improvements_regressions_and_failures() -> None:
    spec = _spec(metric="loss", direction="minimize")
    root = Candidate(candidate_id="root", params={"lr": 0.1, "layers": 2}, operator="seed")
    c1 = Candidate(
        candidate_id="c1",
        parents=("root",),
        params={"lr": 0.05, "layers": 2},
        operator="param-mutate",
    )
    c2 = Candidate(
        candidate_id="c2",
        parents=("c1",),
        params={"lr": 0.05, "layers": 4},
        operator="param-mutate",
    )
    c_best = Candidate(
        candidate_id="c_best",
        parents=("c2",),
        params={"lr": 0.02, "layers": 4},
        operator="param-mutate",
    )
    c_reg = Candidate(
        candidate_id="c_reg",
        parents=("c2",),
        params={"lr": 0.5, "layers": 4},
        operator="param-mutate",
    )
    c_fail = Candidate(
        candidate_id="c_fail",
        parents=("root",),
        params={"lr": 0.1, "layers": 128},
        operator="param-mutate",
    )

    results = [
        _obs(spec, root, 1.0),
        _obs(spec, c1, 0.7, feedback={"summary": "halving lr helped"}),
        _obs(spec, c2, 0.4, feedback={"summary": "deeper model improved fit"}),
        _obs(spec, c_best, 0.25, extra_metrics={"selection": 77.0}),
        _obs(spec, c_reg, 0.85, feedback={"summary": "lr spike caused oscillation"}),
        _obs(spec, c_fail, None, status="failed", error="RuntimeError: OOM"),
    ]

    trajectories = build_lineage_trajectories(
        results,
        metric="loss",
        direction="minimize",
        max_trajectories=3,
        rationales={"c_best": "fine-tune lr"},
    )
    assert len(trajectories) == 3

    # First trajectory is the best-scoring chain.
    best_traj = trajectories[0]
    assert best_traj.root_id == "root"
    assert best_traj.leaf_id == "c_best"
    assert [s.outcome for s in best_traj.steps] == ["root", "improved", "improved", "improved"]
    assert best_traj.improvements == 3
    assert best_traj.regressions == 0
    assert best_traj.net_delta == pytest.approx(0.75)
    assert best_traj.steps[1].delta_from_parent == pytest.approx(0.3)
    assert best_traj.steps[-1].reason == "fine-tune lr"
    assert "lr: 0.1 -> 0.05" in best_traj.steps[1].change_summary

    # Second trajectory captures the mixed improvement + regression branch.
    reg_traj = trajectories[1]
    assert reg_traj.leaf_id == "c_reg"
    assert [s.outcome for s in reg_traj.steps] == ["root", "improved", "improved", "regressed"]
    assert reg_traj.improvements == 2
    assert reg_traj.regressions == 1
    assert reg_traj.steps[-1].delta_from_parent == pytest.approx(-0.45)
    assert reg_traj.steps[-1].reason is not None
    assert "oscillation" in reg_traj.steps[-1].reason

    # Third trajectory captures the failed mutation.
    fail_traj = trajectories[2]
    assert fail_traj.leaf_id == "c_fail"
    assert fail_traj.steps[-1].outcome == "failed"
    assert fail_traj.steps[-1].reason is not None
    assert "OOM" in fail_traj.steps[-1].reason

    serialized = json.dumps([t.as_prompt_dict() for t in trajectories])
    assert "selection" not in serialized


def test_lineage_trajectory_depth_char_bounds_and_cycle_safety() -> None:
    spec = _spec(metric="loss", direction="minimize")
    nodes: list[Candidate] = []
    results: list[Result] = []
    for i in range(12):
        parents = (f"n{i - 1}",) if i > 0 else ()
        cand = Candidate(
            candidate_id=f"n{i}",
            parents=parents,
            text=f"step {i} " + ("x" * 400),
            operator="llm-text-rewrite",
        )
        nodes.append(cand)
        results.append(_obs(spec, cand, 2.0 - 0.1 * i))

    trajs = build_lineage_trajectories(
        results,
        nodes,
        metric="loss",
        direction="minimize",
        max_trajectories=2,
        max_depth=5,
        max_step_chars=80,
        max_reason_chars=60,
        rationales={f"n{i}": "rationale " * 30 for i in range(12)},
    )
    assert len(trajs) == 1
    traj = trajs[0]
    assert len(traj.steps) == 5
    assert traj.steps[0].candidate_id == "n0"
    assert traj.steps[-1].candidate_id == "n11"
    prompt_dict = traj.as_prompt_dict(max_step_chars=80, max_reason_chars=60)
    for step in prompt_dict["steps"]:
        if "change" in step:
            assert len(step["change"]) <= 80
        if "reason" in step:
            assert len(step["reason"]) <= 60

    # Cyclic parents must terminate cleanly without error.
    cyc_a = Candidate(candidate_id="a", parents=("b",), params={"x": 1})
    cyc_b = Candidate(candidate_id="b", parents=("a",), params={"x": 2})
    build_lineage_trajectories(
        [_obs(spec, cyc_a, 1.0), _obs(spec, cyc_b, 0.5)],
        [cyc_a, cyc_b],
        metric="loss",
    )


async def test_llm_and_code_proposers_prompt_compatibility_and_contrastive_injection() -> None:
    spec = _spec(metric="loss", direction="minimize")
    base_code = "X = 1\nY = 2\n"
    captured: list[dict[str, Any]] = []

    async def fake_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        captured.append(ctx)
        if "before" in schema["properties"]:
            return json.dumps({"before": "Y = 2", "after": f"Y = {seed + 3}", "rationale": "bump"})
        return json.dumps({"content": f"rewritten-{seed}", "rationale": "refine"})

    text_op = TextRewrite(fake_generate, "minimize loss")
    code_op = CodeDiff(
        fake_generate, "minimize loss", path="app.py", source=base_code, revision="r0"
    )
    xover_op = CodeCrossover(
        fake_generate, "minimize loss", path="app.py", source=base_code, revision="r0"
    )

    p_a = Candidate(
        candidate_id="pa",
        family="f1",
        text="alpha",
        diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-X = 1\n+X = 2\n",
        source_revision="r0",
    )
    p_b = Candidate(
        candidate_id="pb",
        family="f2",
        text="beta",
        diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-X = 1\n+X = 5\n",
        source_revision="r0",
    )

    # Without contrastive context set, optional fields are omitted (100% backward compatible).
    await text_op.propose(spec, [p_a], 1)
    await code_op.propose(spec, [p_a], 1)
    await xover_op.propose(spec, [p_a, p_b], 1)
    assert len(captured) == 3
    for ctx in captured:
        assert "contrastive_pairs" not in ctx
        assert "lineage_trajectories" not in ctx
        assert "adaptive_search" not in ctx

    # With contrastive context set, all three LLM/code proposers include them cleanly.
    root = Candidate(candidate_id="root", family="f1", text="start")
    c_win = Candidate(candidate_id="win", family="f1", parents=("root",), text="better")
    c_reg = Candidate(candidate_id="reg", family="f1", parents=("root",), text="worse")
    archive = [_obs(spec, root, 1.0), _obs(spec, c_win, 0.5), _obs(spec, c_reg, 1.4)]
    pairs = build_contrastive_pairs(archive, metric="loss", direction="minimize")
    trajs = build_lineage_trajectories(archive, metric="loss", direction="minimize")
    guidance = {"regime": "explore", "exploration_rate": 0.65, "stagnation_count": 5}

    for op in (text_op, code_op, xover_op):
        op.set_contrastive_context(pairs, trajs, adaptive_guidance=guidance)

    captured.clear()
    await text_op.propose(spec, [p_a], 1)
    await code_op.propose(spec, [p_a], 1)
    await xover_op.propose(spec, [p_a, p_b], 1)
    assert len(captured) == 3
    for ctx in captured:
        assert ctx["contrastive_pairs"][0]["winner"]["candidate_id"] == "win"
        assert ctx["contrastive_pairs"][0]["loser"]["candidate_id"] == "reg"
        assert ctx["lineage_trajectories"]
        assert ctx["adaptive_search"] == guidance

    # Clearing context omits the optional keys again.
    text_op.set_contrastive_context([], [], adaptive_guidance=None)
    captured.clear()
    await text_op.propose(spec, [p_a], 1)
    assert "contrastive_pairs" not in captured[0]
    assert "lineage_trajectories" not in captured[0]
    assert "adaptive_search" not in captured[0]


async def test_portfolio_end_to_end_adaptive_control_contrastive_broadcast_and_checkpoint() -> None:
    base_code = "STEP = 1\nSCALE = 2\n"
    spec = _spec(metric="loss", direction="minimize", top_k=2)
    prompts: list[dict[str, Any]] = []

    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        prompts.append(ctx)
        return json.dumps(
            {
                "before": "SCALE = 2",
                "after": f"SCALE = {seed + 10}",
                "rationale": f"try scale {seed}",
            }
        )

    code_op = CodeDiff(generate, "minimize loss", path="app.py", source=base_code, revision="r0")
    portfolio = SearchPortfolio(
        spec,
        {code_op.name: code_op},
        context_policy=ContextPolicy(blind=False, coordination=False),
        novelty_threshold=0.92,
        exploration=1.0,
    )
    assert code_op.novelty_filter is not None
    assert code_op.novelty_filter.threshold == pytest.approx(0.92)

    root = Candidate(candidate_id="root", family="f0", source_revision="r0")
    win = Candidate(
        candidate_id="win",
        family="f0",
        parents=("root",),
        operator=code_op.name,
        diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-STEP = 1\n+STEP = 4\n",
        source_revision="r0",
    )
    reg = Candidate(
        candidate_id="reg",
        family="f0",
        parents=("root",),
        operator=code_op.name,
        diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-STEP = 1\n+STEP = 99\n",
        source_revision="r0",
    )

    # 1) Baseline + improving child tightens exploration.
    portfolio.tell(_obs(spec, root, 1.0))
    portfolio.tell(
        _obs(
            spec,
            win,
            0.5,
            feedback={"summary": "step 4 reduced loss"},
            extra_metrics={"confirmation": -888.0},
        )
    )
    exploit_bandit_exp = portfolio.bandit.exploration
    exploit_novelty = code_op.novelty_filter.threshold
    assert exploit_bandit_exp < 1.0
    assert exploit_novelty > 0.92

    # 2) Regressed sibling + further stagnant results ramp exploration & tighten novelty filter.
    portfolio.tell(
        _obs(
            spec,
            reg,
            1.4,
            feedback={"summary": "step 99 diverged"},
            extra_metrics={"selection": 888.0},
        )
    )
    for i in range(6):
        stag = Candidate(
            candidate_id=f"stag-{i}",
            family="f0",
            parents=("win",),
            operator=code_op.name,
            diff=f"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-STEP = 1\n+STEP = {20 + i}\n",
            source_revision="r0",
        )
        portfolio.tell(_obs(spec, stag, 0.8 + 0.01 * i))

    assert portfolio.adaptive_explorer.stagnation_count == 7
    assert portfolio.bandit.exploration > 1.0
    assert code_op.novelty_filter.threshold < 0.92

    # 3) ask() broadcasts contrastive pairs, lineage trajectories, and adaptive guidance.
    batch = await portfolio.ask(spec, [], 1)
    assert len(batch) == 1
    assert prompts
    ctx = prompts[-1]
    assert "contrastive_pairs" in ctx
    assert ctx["contrastive_pairs"][0]["winner"]["candidate_id"] == "win"
    assert ctx["contrastive_pairs"][0]["loser"]["candidate_id"] == "reg"
    assert "lineage_trajectories" in ctx
    assert ctx["adaptive_search"]["regime"] == "explore"
    assert ctx["adaptive_search"]["stagnation_count"] == 7
    serialized = json.dumps(ctx)
    assert "confirmation" not in serialized
    assert "selection" not in serialized

    # 4) Checkpoint / restore preserves adaptive state and derived controls exactly.
    checkpoint = portfolio.checkpoint_state()
    assert "adaptive" in checkpoint
    assert checkpoint["adaptive"]["stagnation_count"] == 7

    code_op_2 = CodeDiff(generate, "minimize loss", path="app.py", source=base_code, revision="r0")
    resumed = SearchPortfolio(
        spec,
        {code_op_2.name: code_op_2},
        context_policy=ContextPolicy(blind=False, coordination=False),
        novelty_threshold=0.92,
        exploration=1.0,
    )
    for res in portfolio._archive:
        resumed.tell(res)
    resumed.restore_state(json.loads(json.dumps(checkpoint, allow_nan=False)))
    assert resumed.checkpoint_state() == checkpoint
    assert resumed.bandit.exploration == pytest.approx(portfolio.bandit.exploration)
    assert code_op_2.novelty_filter is not None
    assert code_op_2.novelty_filter.threshold == pytest.approx(code_op.novelty_filter.threshold)

    # 5) Legacy checkpoints without the "adaptive" field remain 100% backward compatible.
    legacy = dict(checkpoint)
    legacy.pop("adaptive")
    resumed.restore_state(legacy)


async def test_portfolio_non_llm_operators_unaffected_and_adaptive_map_elites_islands() -> None:
    spec = _spec(metric="loss", direction="minimize", top_k=2, seed=11)
    mut = ParamMutation({"x": list(range(200))}, random.Random(3))
    portfolio = SearchPortfolio(
        spec,
        {mut.name: mut},
        parent_selection="map_elites",
        descriptors=["latency"],
        islands=2,
        migration_interval=100,
    )

    # Seed island 0 and island 1.
    i0 = Candidate(candidate_id="i0", family="f0", params={"x": 0})
    i1 = Candidate(candidate_id="i1", family="f1", params={"x": 1})
    portfolio.tell(_obs(spec, i0, 1.0, extra_metrics={"latency": 1.0}))
    portfolio.tell(_obs(spec, i1, 1.0, extra_metrics={"latency": 5.0}))

    # Island 0 compounds gains; island 1 stagnates.
    prev_i0 = "i0"
    for step in range(1, 6):
        c_good = Candidate(
            candidate_id=f"i0-{step}",
            family="f0",
            parents=(prev_i0,),
            operator=mut.name,
            params={"x": step + 1},
        )
        portfolio.tell(
            _obs(spec, c_good, 1.0 - 0.15 * step, extra_metrics={"latency": float(step)})
        )
        prev_i0 = c_good.candidate_id

        c_bad = Candidate(
            candidate_id=f"i1-{step}",
            family="f1",
            parents=("i1",),
            operator=mut.name,
            params={"x": 15 + step},
        )
        portfolio.tell(_obs(spec, c_bad, 1.2 + 0.05 * step, extra_metrics={"latency": float(step)}))

    # Finish with an improvement on island 0 so global regime is exploiting.
    c_final = Candidate(
        candidate_id="i0-final",
        family="f0",
        parents=(prev_i0,),
        operator=mut.name,
        params={"x": 9},
    )
    portfolio.tell(_obs(spec, c_final, 0.1, extra_metrics={"latency": 2.0}))

    weights = portfolio.adaptive_explorer.island_weights()
    assert weights[0] > weights[1]

    # _parents() concentrates draws on productive island 0 while exploiting.
    exploit_i0_hits = 0
    for _ in range(30):
        chosen = portfolio._parents()
        if chosen and chosen[0].family == "f0":
            exploit_i0_hits += 1
    assert exploit_i0_hits >= 20

    # After prolonged stagnation on island 0, island weights broaden toward island 1.
    for s in range(10):
        stag = Candidate(
            candidate_id=f"i0-stag-{s}",
            family="f0",
            parents=(prev_i0,),
            operator=mut.name,
            params={"x": 100 + s},
        )
        portfolio.tell(_obs(spec, stag, 0.9 + 0.01 * s, extra_metrics={"latency": 2.0}))
    stagnant_weights = portfolio.adaptive_explorer.island_weights()
    assert stagnant_weights[1] > weights[1]

    # ask() works cleanly with non-LLM operators (no set_contrastive_context hook required).
    proposals = await portfolio.ask(spec, [], 2)
    assert len(proposals) == 2
