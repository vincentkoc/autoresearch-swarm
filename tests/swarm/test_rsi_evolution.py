"""Tests for RSI evolution: feedback wiring, archive selection, novelty, and scratchpad."""

from __future__ import annotations

import json
import random
from dataclasses import replace
from typing import Any

from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.operators import (
    CodeCrossover,
    CodeDiff,
    NoveltyFilter,
    ParamMutation,
    TextRewrite,
)
from research_swarm.swarm.operators.config import SearchOptions
from research_swarm.swarm.operators.portfolio import SearchPortfolio


def _spec(
    *,
    campaign_id: str = "rsi-evo",
    metric: str = "score",
    direction: str = "maximize",
    candidates: tuple[Candidate, ...] = (),
    top_k: int = 2,
    max_attempts: int = 1,
    seed: int = 0,
    task_dir: str = ".",
) -> CampaignSpec:
    return CampaignSpec(
        campaign_id=campaign_id,
        metric=metric,
        direction=direction,  # type: ignore[arg-type]
        command=("eval",),
        task_dir=task_dir,
        max_trials=30,
        max_workers=4,
        candidates=candidates,
        top_k=top_k,
        max_attempts=max_attempts,
        seed=seed,
    )


def _obs(
    spec: CampaignSpec,
    candidate: Candidate,
    score: float | None,
    *,
    status: str = "ok",
    extra_metrics: dict[str, float] | None = None,
    feedback: dict[str, Any] | None = None,
    error: str | None = None,
    logs: tuple[str, ...] = (),
    attempt_id: str | None = None,
    seed: int = 0,
    fidelity: float = 1.0,
) -> Result:
    aid = attempt_id or f"att-{candidate.candidate_id}-{seed}-{fidelity}"
    trial = Trial(
        trial_id=f"trial-{candidate.candidate_id}-{seed}-{fidelity}",
        campaign_id=spec.campaign_id,
        candidate=replace(candidate, seed=None, fidelity=None),
        seed=seed,
        fidelity=fidelity,
    )
    attempt = Attempt(
        attempt_id=aid,
        trial=trial,
        worker_id="worker-1",
        number=1,
        started_at=0.0,
    )
    metrics = dict(extra_metrics or {})
    if score is not None:
        metrics[spec.metric] = score
    return Result(
        attempt=attempt,
        status=status,  # type: ignore[arg-type]
        metrics=metrics,
        error=error,
        logs=logs,
        feedback=dict(feedback or {}),
    )


async def test_feedback_injected_into_code_diff_and_crossover_excluding_held_out() -> None:
    base_src = "def solve(x):\n    return x + 1\n"
    spec = _spec(direction="maximize")
    diff_prompts: list[dict[str, Any]] = []
    cross_prompts: list[dict[str, Any]] = []

    async def diff_gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        diff_prompts.append(json.loads(prompt))
        return json.dumps(
            {
                "before": "return x + 1",
                "after": "return x + 2",
                "rationale": "bump offset",
            }
        )

    async def cross_gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        cross_prompts.append(ctx)
        before_line = (
            "return x * 2" if "return x * 2" in ctx["source"]["current_file"] else "return x + 2"
        )
        return json.dumps(
            {
                "before": before_line,
                "after": "return x + 3",
                "rationale": "combine specialists",
            }
        )

    for held_out in (-123.0, 456.0):
        diff_op = CodeDiff(diff_gen, "maximize score", path="m.py", source=base_src, revision="r1")
        cross_op = CodeCrossover(
            cross_gen, "maximize score", path="m.py", source=base_src, revision="r1"
        )

        root = Candidate(candidate_id="root", family="f0", source_revision="r1")
        parent_a = Candidate(
            candidate_id="pa",
            family="f1",
            parents=("root",),
            diff=(
                "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
                " def solve(x):\n-    return x + 1\n+    return x + 2\n"
            ),
            source_revision="r1",
        )
        parent_b = Candidate(
            candidate_id="pb",
            family="f2",
            parents=("root",),
            diff=(
                "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
                " def solve(x):\n-    return x + 1\n+    return x * 2\n"
            ),
            source_revision="r1",
        )
        failed = Candidate(
            candidate_id="pf",
            family="f3",
            parents=("root",),
            diff=(
                "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
                " def solve(x):\n-    return x + 1\n+    return x / 0\n"
            ),
            source_revision="r1",
        )

        fb_root = {
            "summary": "baseline trace " + ("x" * 700),
            "failing_tests": ["test_large", "test_neg"],
            "case_scores": {"c1": 0.5, "c2": 0.5},
            "profile": {"solve_ms": 12.5, "hot": "loop"},
        }
        fb_a = {
            "summary": "fast on c1",
            "failing_tests": ["c2"],
            "case_scores": {"c1": 1.0, "c2": 0.1},
            "profile": "solve: 90%",
        }
        fb_b = {
            "summary": "fast on c2",
            "failing_tests": ["c1"],
            "case_scores": {"c1": 0.1, "c2": 1.0},
            "profile": "solve: 85%",
        }
        fb_fail = {
            "summary": "division by zero",
            "failing_tests": ["test_zero"],
            "trace": "ZeroDivisionError",
        }

        observations = [
            _obs(
                spec,
                root,
                0.5,
                extra_metrics={"selection": held_out, "confirmation": -held_out},
                feedback=fb_root,
            ),
            _obs(
                spec,
                parent_a,
                0.55,
                extra_metrics={"selection": held_out, "confirmation": held_out},
                feedback=fb_a,
            ),
            _obs(
                spec,
                parent_b,
                0.55,
                extra_metrics={"selection": -held_out, "confirmation": held_out},
                feedback=fb_b,
            ),
            _obs(
                spec,
                failed,
                None,
                status="failed",
                extra_metrics={"selection": held_out},
                feedback=fb_fail,
                error="ZeroDivisionError",
            ),
        ]
        for obs in observations:
            diff_op.tell(obs)
            cross_op.tell(obs)

        await diff_op.propose(spec, [root], 1)
        await cross_op.propose(spec, [parent_a, parent_b], 1)

    # Zero leakage of held-out metrics across opposite held-out values.
    assert diff_prompts[0] == diff_prompts[1]
    assert cross_prompts[0] == cross_prompts[1]

    dctx = diff_prompts[0]
    assert "selection" not in json.dumps(dctx)
    assert "confirmation" not in json.dumps(dctx)
    assert dctx["parent_recipe"]["feedback"]["failing_tests"] == ["test_large", "test_neg"]
    assert dctx["parent_recipe"]["feedback"]["case_scores"] == {"c1": 0.5, "c2": 0.5}
    assert dctx["parent_recipe"]["feedback"]["profile"] == {"solve_ms": 12.5, "hot": "loop"}
    assert len(dctx["parent_recipe"]["feedback"]["summary"]) <= 512
    assert dctx["best_so_far"][0]["feedback"]["case_scores"] in (
        {"c1": 1.0, "c2": 0.1},
        {"c1": 0.1, "c2": 1.0},
    )
    assert any(
        row.get("feedback", {}).get("summary") == "fast on c1" for row in dctx["recent_results"]
    )
    assert dctx["recent_failures"][0]["feedback"]["failing_tests"] == ["test_zero"]
    assert dctx["recent_failures"][0]["feedback"]["trace"] == "ZeroDivisionError"

    cctx = cross_prompts[0]
    assert "selection" not in json.dumps(cctx)
    assert "confirmation" not in json.dumps(cctx)
    pair_scores = [
        cctx["parent_a"]["feedback"]["case_scores"],
        cctx["parent_b"]["feedback"]["case_scores"],
    ]
    assert {"c1": 1.0, "c2": 0.1} in pair_scores
    assert {"c1": 0.1, "c2": 1.0} in pair_scores


def test_portfolio_cmp_parent_selection_prefers_productive_clade() -> None:
    op = ParamMutation({"x": [0, 1, 2, 3, 4, 5]}, random.Random(1))
    spec = _spec(campaign_id="cmp-2", direction="minimize", top_k=2)
    portfolio = SearchPortfolio(
        spec,
        {op.name: op},
        parent_selection="cmp",
        cmp_weight=0.6,
        family_cap=1,
    )
    a = Candidate(candidate_id="a", family="fa", params={"x": 1})
    b = Candidate(candidate_id="b", family="fb", params={"x": 2})
    c = Candidate(candidate_id="c", family="fc", params={"x": 3})
    # b spawns a breakthrough descendant while a spawns a regressing descendant.
    b_desc = Candidate(candidate_id="b_desc", family="fb2", parents=("b",), params={"x": 4})
    a_desc = Candidate(candidate_id="a_desc", family="fa2", parents=("a",), params={"x": 5})
    for cand, loss in ((a, 1.00), (b, 1.05), (c, 1.02), (b_desc, 0.05), (a_desc, 3.0)):
        portfolio.tell(_obs(spec, cand, loss))

    selected_ids = [cand.candidate_id for cand in portfolio._parents()]
    assert selected_ids[0] == "b_desc"
    assert selected_ids[1] == "b"


async def test_portfolio_pareto_selection_fallback_and_complementary_crossover() -> None:
    base_src = "def f(x):\n    return x\n"
    spec = _spec(direction="maximize", top_k=2)
    seen_pairs: list[tuple[str, str]] = []

    async def cross_gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        seen_pairs.append((ctx["parent_a"]["candidate_id"], ctx["parent_b"]["candidate_id"]))
        return json.dumps(
            {
                "before": "return x + 1",
                "after": "return x + 10",
                "rationale": "fuse complementary parents",
            }
        )

    cross = CodeCrossover(cross_gen, "maximize score", path="m.py", source=base_src, revision="r1")
    portfolio = SearchPortfolio(
        spec,
        {cross.name: cross},
        parent_selection="pareto",
    )

    # Fallback to island_parents when no case_scores or pareto_metrics exist.
    c0 = Candidate(candidate_id="c0", family="f0", params={"x": 0}, source_revision="r1")
    c1 = Candidate(candidate_id="c1", family="f1", params={"x": 1}, source_revision="r1")
    portfolio.tell(_obs(spec, c0, 0.4))
    portfolio.tell(_obs(spec, c1, 0.8))
    fallback_ids = [p.candidate_id for p in portfolio._parents()]
    assert fallback_ids[0] == "c1"

    # Two complementary specialists plus a mediocre generalist with slightly higher scalar score.
    spec_a = Candidate(
        candidate_id="spec_a",
        family="fa",
        diff=(
            "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
            " def f(x):\n-    return x\n+    return x + 1\n"
        ),
        source_revision="r1",
    )
    spec_b = Candidate(
        candidate_id="spec_b",
        family="fb",
        diff=(
            "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
            " def f(x):\n-    return x\n+    return x + 2\n"
        ),
        source_revision="r1",
    )
    generalist = Candidate(
        candidate_id="generalist",
        family="fg",
        diff=(
            "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
            " def f(x):\n-    return x\n+    return x + 3\n"
        ),
        source_revision="r1",
    )
    portfolio.tell(_obs(spec, spec_a, 0.55, feedback={"case_scores": {"t1": 1.0, "t2": 0.1}}))
    portfolio.tell(_obs(spec, spec_b, 0.55, feedback={"case_scores": {"t1": 0.1, "t2": 1.0}}))
    portfolio.tell(_obs(spec, generalist, 0.60, feedback={"case_scores": {"t1": 0.6, "t2": 0.6}}))

    pareto_selected = {p.candidate_id for p in portfolio._parents()}
    assert pareto_selected == {"spec_a", "spec_b"}

    # CodeCrossover through portfolio.ask() prioritizes the complementary pair.
    await portfolio.ask(spec, [], 1)
    assert seen_pairs
    assert set(seen_pairs[0]) == {"spec_a", "spec_b"}


def test_portfolio_map_elites_descriptors_and_island_migration() -> None:
    spec = _spec(direction="minimize", top_k=2, seed=7)
    op = ParamMutation({"x": list(range(20))}, random.Random(1))
    portfolio = SearchPortfolio(
        spec,
        {op.name: op},
        parent_selection="map_elites",
        descriptors=["latency", "diff_lines"],
        islands=2,
        migration_interval=4,
    )
    assert portfolio.map_elites is not None

    c0 = Candidate(
        candidate_id="i0_fast",
        family="f0",
        params={"x": 0},
        diff="--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a\n+b\n",
    )
    c1 = Candidate(
        candidate_id="i1_slow",
        family="f1",
        params={"x": 1},
        diff="--- a/m.py\n+++ b/m.py\n@@ -1,3 +1,3 @@\n-a\n-b\n-c\n+d\n+e\n+f\n",
    )
    c2 = Candidate(
        candidate_id="i0_mid",
        family="f0",
        parents=("i0_fast",),
        params={"x": 2},
        diff="--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n-a\n-b\n+c\n+d\n",
    )
    c3 = Candidate(
        candidate_id="i1_fast",
        family="f1",
        parents=("i1_slow",),
        params={"x": 3},
        diff="--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a\n+z\n",
    )

    portfolio.tell(_obs(spec, c0, 0.2, extra_metrics={"latency": 1.0}))
    portfolio.tell(_obs(spec, c1, 0.5, extra_metrics={"latency": 10.0}))
    portfolio.tell(_obs(spec, c2, 0.4, extra_metrics={"latency": 5.0}))
    assert portfolio.migrations == 0

    # 4th observation hits migration_interval=4 and triggers ring migration between islands.
    portfolio.tell(_obs(spec, c3, 0.1, extra_metrics={"latency": 1.0}))
    assert portfolio.migrations >= 1
    island0_ids = {e.candidate_id for e in portfolio.map_elites.elites(island=0)}
    island1_ids = {e.candidate_id for e in portfolio.map_elites.elites(island=1)}
    assert "i1_fast" in island0_ids
    assert island1_ids
    parents = portfolio._parents()
    assert len(parents) == 2


def test_search_options_wires_parent_selection_modes() -> None:
    spec = _spec(direction="minimize")
    opts = SearchOptions.model_validate(
        {
            "space": {"x": [1, 2, 3]},
            "parent_selection": "map_elites",
            "cmp_weight": 0.4,
            "pareto_metrics": ["latency"],
            "descriptors": ["diff_lines"],
            "islands": 3,
            "migration_interval": 5,
        }
    )
    portfolio = opts.build(spec)
    assert portfolio.parent_selection == "map_elites"
    assert portfolio.cmp_weight == 0.4
    assert portfolio.pareto_metrics == ("latency",)
    assert portfolio.descriptors == ("diff_lines",)
    assert portfolio.islands == 3
    assert portfolio.migration_interval == 5
    assert portfolio.map_elites is not None
    assert portfolio.map_elites.num_islands == 3


def test_novelty_filter_ast_equivalence_and_token_fallback() -> None:
    flt = NoveltyFilter(threshold=0.95)
    c1 = Candidate(candidate_id="c1", text="def solve(x):\n    return x + 2\n")
    c2 = Candidate(
        candidate_id="c2",
        text="# formatting and comment noise\ndef solve( x ):\n\n    return (x + 2)  # noop\n",
    )
    c3 = Candidate(candidate_id="c3", text="def solve(x):\n    return x * 3 - 1\n")

    assert flt.similarity(c1, c2) == 1.0
    assert flt.similarity(c1, c3) < 0.8

    assert flt.is_novel(c1) == (True, 0.0, None)
    flt.register(c1)
    novel_c2, sim_c2, closest_c2 = flt.is_novel(c2)
    assert novel_c2 is False
    assert sim_c2 == 1.0
    assert closest_c2 == "c1"

    novel_c3, sim_c3, closest_c3 = flt.is_novel(c3)
    assert novel_c3 is True
    assert sim_c3 < 0.95
    assert closest_c3 == "c1"

    # Non-Python prose fallback via token 3-grams.
    prose_flt = NoveltyFilter(threshold=0.9)
    p1 = Candidate(candidate_id="p1", text="alpha beta gamma delta epsilon zeta")
    p2 = Candidate(candidate_id="p2", text="alpha   beta\ngamma delta   epsilon zeta")
    p3 = Candidate(candidate_id="p3", text="completely different wording about sorting trees")
    prose_flt.register(p1)
    assert prose_flt.is_novel(p2)[0] is False
    assert prose_flt.is_novel(p3)[0] is True


async def test_code_diff_novelty_rejects_ast_equivalent_and_retries() -> None:
    base_src = (
        "def helper(a):\n    return a * a\n\ndef solve(x):\n    y = helper(x)\n    return y + 1\n"
    )
    spec = _spec(direction="maximize")
    prompts: list[dict[str, Any]] = []
    calls = 0

    async def gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal calls
        calls += 1
        prompts.append(json.loads(prompt))
        if calls == 1:
            # AST-equivalent reformat of existing candidate c1 (adds comment + parens only).
            return json.dumps(
                {
                    "before": "return y + 1",
                    "after": "# reformatted duplicate\n    return (y + 2)",
                    "rationale": "add comment",
                }
            )
        # Retry returns a genuinely distinct semantic edit.
        return json.dumps(
            {
                "before": "return y + 1",
                "after": "return y * 3 + 5",
                "rationale": "use cubic scaling",
            }
        )

    op = CodeDiff(
        gen,
        "maximize score",
        path="m.py",
        source=base_src,
        revision="r1",
        max_edit_retries=1,
        novelty_threshold=0.95,
    )
    root = Candidate(candidate_id="root", family="f0", source_revision="r1")
    existing = Candidate(
        candidate_id="c1",
        family="f1",
        parents=("root",),
        diff=(
            "--- a/m.py\n+++ b/m.py\n@@ -4,3 +4,3 @@\n"
            " def solve(x):\n     y = helper(x)\n-    return y + 1\n+    return y + 2\n"
        ),
        source_revision="r1",
    )
    op.tell(_obs(spec, existing, 0.7))

    proposals = await op.propose(spec, [root], 1)
    assert len(proposals) == 1
    assert calls == 2
    assert "previous_error" in prompts[1]
    assert "c1" in prompts[1]["previous_error"]
    assert "similarity=" in prompts[1]["previous_error"]
    assert proposals[0].diff is not None
    assert "return y * 3 + 5" in proposals[0].diff


async def test_portfolio_and_search_options_wire_novelty_threshold() -> None:
    spec = _spec(direction="maximize")
    opts = SearchOptions.model_validate(
        {
            "provider": "openai",
            "model": "gpt-4o-mini",
            "objective": "improve prompt",
            "novelty_threshold": 0.92,
        }
    )
    portfolio = opts.build(spec)
    assert portfolio.novelty_threshold == 0.92
    text_op = portfolio.operators["llm-text-rewrite"]
    assert isinstance(text_op, TextRewrite)
    assert text_op.novelty_filter is not None
    assert text_op.novelty_filter.threshold == 0.92
