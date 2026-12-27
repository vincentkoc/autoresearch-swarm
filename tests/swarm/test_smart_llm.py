"""Tests for smart LLM research memory, parallel diversity, retry, failure repair, and config."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.operators import CodeCrossover, CodeDiff, TextRewrite
from research_swarm.swarm.operators.choices import ChoiceRewrite
from research_swarm.swarm.operators.config import SearchOptions
from research_swarm.swarm.operators.coordination import ContextPolicy
from research_swarm.swarm.operators.params import Crossover, ParamMutation
from research_swarm.swarm.operators.portfolio import SearchPortfolio

SPEC = CampaignSpec(
    campaign_id="smart-llm",
    metric="loss",
    direction="minimize",
    command=("train",),
    max_workers=4,
    max_trials=20,
    max_attempts=1,
)


def _obs(
    candidate: Candidate,
    score: float | None,
    *,
    attempt_id: str | None = None,
    status: str = "ok",
    extra_metrics: dict[str, float] | None = None,
    error: str | None = None,
    logs: tuple[str, ...] = (),
    number: int = 1,
    seed: int = 0,
    fidelity: float = 1.0,
) -> Result:
    trial = Trial(
        trial_id=attempt_id or candidate.candidate_id,
        campaign_id=SPEC.campaign_id,
        candidate=replace(candidate, seed=None, fidelity=None),
        seed=seed,
        fidelity=fidelity,
    )
    attempt = Attempt(
        attempt_id=attempt_id or candidate.candidate_id,
        trial=trial,
        worker_id="worker-1",
        number=number,
        started_at=0.0,
    )
    metrics: dict[str, float] = dict(extra_metrics or {})
    if score is not None:
        metrics[SPEC.metric] = score
    return Result(
        attempt=attempt,
        status=status,  # type: ignore[arg-type]
        metrics=metrics,
        error=error,
        logs=logs,
    )


async def test_research_memory_top_k_failures_and_held_out_exclusion() -> None:
    prompts: list[dict[str, Any]] = []

    async def capture(prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompts.append(json.loads(prompt))
        return json.dumps({"content": "refined text", "rationale": "improve clarity"})

    # Run twice with opposite held-out metrics to prove zero leakage into any prompt section.
    for held_out in (-99.0, 99.0):
        op = TextRewrite(capture, "minimize loss", top_k_memory=5)
        root = Candidate(candidate_id="root", text="baseline prompt")
        op._remember_rationale("best-old", "strong structural rewrite")

        # 1) Record an early strong candidate that scrolls past the 8-item recent_results window.
        best_old = Candidate(
            candidate_id="best-old",
            text="winning prompt v1",
            params={"temp": 0.1},
            operator="llm-text-rewrite",
        )
        op.tell(
            _obs(best_old, 0.12, extra_metrics={"selection": held_out, "confirmation": held_out})
        )

        # 2) Record 10 worse candidates so best-old is no longer in recent_results (maxlen=8).
        for idx in range(10):
            cand = Candidate(
                candidate_id=f"mid-{idx}",
                text=f"attempt {idx}",
                params={"idx": idx},
                operator="llm-text-rewrite",
            )
            op.tell(
                _obs(
                    cand,
                    0.50 + idx * 0.1,
                    extra_metrics={"selection": -held_out, "confirmation": held_out * idx},
                )
            )

        # 3) Record 8 failed attempts so recent_failures keeps the last 6.
        for fidx in range(8):
            failed_cand = Candidate(
                candidate_id=f"fail-{fidx}",
                text=f"broken-{fidx}",
                params={"bad": fidx},
                operator="llm-text-rewrite",
            )
            op.tell(
                _obs(
                    failed_cand,
                    None,
                    status="failed",
                    extra_metrics={"selection": held_out},
                    error=f"crash-{fidx}",
                    logs=(f"traceback detail {fidx}",),
                )
            )

        (proposal,) = await op.propose(SPEC, [root], 1)
        assert proposal.text == "refined text"

    assert len(prompts) == 2
    assert prompts[0] == prompts[1]

    ctx = prompts[0]
    for required_key in (
        "objective",
        "metric",
        "direction",
        "best_so_far",
        "parent_recipe",
        "source",
        "recent_results",
        "recent_failures",
        "search_angle",
        "batch_slot",
        "instruction",
    ):
        assert required_key in ctx

    # Top-5 leaderboard remembers best-old even though it scrolled out of recent_results.
    best = ctx["best_so_far"]
    assert len(best) == 5
    assert [row["candidate_id"] for row in best] == ["best-old", "mid-0", "mid-1", "mid-2", "mid-3"]
    assert best[0]["score"] == 0.12
    assert best[0]["text"] == "winning prompt v1"
    assert best[0]["rationale"] == "strong structural rewrite"
    assert best[0]["params"] == {"temp": 0.1}

    # Recent failures bounded to last 6 with error, output_tail, params, and text excerpt.
    failures = ctx["recent_failures"]
    assert len(failures) == 6
    assert [f["candidate_id"] for f in failures] == [f"fail-{i}" for i in range(2, 8)]
    assert failures[-1]["error"] == "crash-7"
    assert failures[-1]["output_tail"] == ["traceback detail 7"]
    assert failures[-1]["text"] == "broken-7"

    # Held-out metric names must never appear anywhere in the serialized prompt.
    serialized = json.dumps(ctx)
    assert "selection" not in serialized
    assert "confirmation" not in serialized


async def test_research_memory_best_so_far_respects_maximize_and_code_diff() -> None:
    captured: list[dict[str, Any]] = []
    base = "X = 1\nY = 2\n"

    async def fake(prompt: str, schema: dict[str, Any], seed: int) -> str:
        captured.append(json.loads(prompt))
        return json.dumps({"before": "Y = 2", "after": "Y = 3", "rationale": "bump Y"})

    op = CodeDiff(fake, "maximize score", path="app.py", source=base, revision="rev0")
    max_spec = replace(SPEC, metric="score", direction="maximize")

    c_low = Candidate(
        candidate_id="low",
        diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-X = 1\n+X = 2\n",
    )
    c_high = Candidate(
        candidate_id="high",
        diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-X = 1\n+X = 9\n",
    )
    op._remember_rationale("high", "large X wins")

    op.tell(_obs(c_low, None, extra_metrics={"score": 10.0, "held_out": 999.0}))
    op.tell(_obs(c_high, None, extra_metrics={"score": 42.0, "held_out": -50.0}))

    (child_cand,) = await op.propose(max_spec, [Candidate(candidate_id="root")], 1)
    assert child_cand.diff is not None
    assert [row["candidate_id"] for row in captured[0]["best_so_far"]] == ["high", "low"]
    assert captured[0]["best_so_far"][0]["score"] == 42.0
    assert "X = 9" in captured[0]["best_so_far"][0]["diff"]
    assert captured[0]["best_so_far"][0]["rationale"] == "large X wins"
    assert "held_out" not in json.dumps(captured[0])


async def test_failure_diagnosis_triggers_after_scored_trials_and_preserves_exploration() -> None:
    baseline = Candidate(candidate_id="baseline", text="x = 1")
    spec = replace(SPEC, candidates=(baseline,), max_workers=3, max_attempts=1)
    calls: list[dict[str, Any]] = []
    counter = 0

    async def fake(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal counter
        counter += 1
        ctx = json.loads(prompt)
        calls.append(ctx)
        if "cause" in schema["properties"]:
            return json.dumps({"cause": "workload", "reason": "ZeroDivisionError in candidate"})
        if "diagnosis" in ctx:
            return json.dumps({"content": f"repaired-{counter}", "rationale": "guard divisor"})
        angle = ctx["search_angle"]
        return json.dumps({"content": f"explore-{angle}-{counter}", "rationale": f"try {angle}"})

    model = TextRewrite(fake, "minimize loss", concurrency=4)
    policy = SearchPortfolio(
        spec, {model.name: model}, context_policy=ContextPolicy(blind=False, coordination=False)
    )

    # 1) Seed baseline and score it so self._by_recipe is NON-empty.
    (seeded,) = await policy.ask(spec, [], 1)
    archive = [_obs(seeded, 1.0, attempt_id="att-base")]

    # 2) Propose and fail a second candidate terminally (attempt.number >= max_attempts).
    broken = Candidate(candidate_id="cand-broken", text="1 / 0", parents=(seeded.candidate_id,))
    failed = _obs(
        broken,
        None,
        attempt_id="att-fail-1",
        status="failed",
        error="ZeroDivisionError",
        logs=("Traceback: ZeroDivisionError: division by zero",),
    )
    archive.append(failed)

    # 3) Ask for k=3: diagnose the failure (1 repair slot) AND run hill-climbing (2 slots).
    batch = await policy.ask(spec, archive, 3)
    assert len(batch) == 3
    repaired = [c for c in batch if c.text and c.text.startswith("repaired-")]
    explored = [c for c in batch if c.text and c.text.startswith("explore-")]
    assert len(repaired) == 1
    assert repaired[0].parents == (broken.candidate_id,)
    assert len(explored) == 2
    assert any("failure" in call for call in calls)

    # 4) Next ask with no new terminal failure must NOT re-diagnose att-fail-1.
    before = len(calls)
    next_batch = await policy.ask(spec, archive, 1)
    assert len(next_batch) == 1
    assert all("failure" not in call for call in calls[before:])

    # 5) A NEW terminal failure later in the campaign triggers diagnosis again!
    broken2 = Candidate(candidate_id="cand-broken-2", text="2 / 0", parents=(seeded.candidate_id,))
    archive.append(
        _obs(
            broken2,
            None,
            attempt_id="att-fail-2",
            status="failed",
            error="ZeroDivisionError again",
            logs=("division by zero #2",),
        )
    )
    before2 = len(calls)
    batch2 = await policy.ask(spec, archive, 1)
    assert len(batch2) == 1
    assert batch2[0].text and batch2[0].text.startswith("repaired-")
    assert batch2[0].parents == (broken2.candidate_id,)
    assert any("failure" in call for call in calls[before2:])


async def test_parallel_batch_diversity_distinct_angles_parents_and_deduplication() -> None:
    seen: list[dict[str, Any]] = []

    async def diverse_fake(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        seen.append(ctx)
        angle = ctx["search_angle"]
        return json.dumps({"content": f"variant-{angle}", "rationale": f"angle {angle}"})

    op = TextRewrite(diverse_fake, "minimize loss", concurrency=4)
    p0 = Candidate(candidate_id="p0", text="parent zero")
    p1 = Candidate(candidate_id="p1", text="parent one")
    p2 = Candidate(candidate_id="p2", text="parent two")

    batch = await op.propose(SPEC, [p0, p1, p2], 3)
    assert len(batch) == 3

    # Sort captured prompts by batch_slot.index since parallel threads finish in any order.
    ordered = sorted(seen, key=lambda c: c["batch_slot"]["index"])
    assert [c["search_angle"] for c in ordered] == ["refine", "explore", "combine_simplify"]
    assert [c["batch_slot"]["index"] for c in ordered] == [0, 1, 2]
    assert all(c["batch_slot"]["of"] == 3 for c in ordered)
    assert all(c["batch_slot"]["guidance"] for c in ordered)
    assert [c["parent_recipe"]["candidate_id"] for c in ordered] == ["p0", "p1", "p2"]

    # With a recent failure recorded, k=4 includes "repair" in slot 3.
    seen.clear()
    op.tell(_obs(Candidate(candidate_id="f1", text="bad"), None, status="failed", error="boom"))
    batch4 = await op.propose(SPEC, [p0, p1], 4)
    assert len(batch4) == 4
    ordered4 = sorted(seen, key=lambda c: c["batch_slot"]["index"])
    assert [c["search_angle"] for c in ordered4] == [
        "refine",
        "explore",
        "combine_simplify",
        "repair",
    ]

    # Deduplication: when all parallel slots emit identical text, batch returns only 1 candidate.
    async def duplicate_fake(prompt: str, schema: dict[str, Any], seed: int) -> str:
        return json.dumps({"content": "identical output", "rationale": "duplicate"})

    dup_op = TextRewrite(duplicate_fake, "minimize loss", concurrency=3)
    deduped = await dup_op.propose(SPEC, [p0], 3)
    assert len(deduped) == 1
    assert deduped[0].text == "identical output"


async def test_single_retry_recovers_from_rejected_edit_syntax_error_and_bad_json() -> None:
    base_source = "VALUE = 10\n\ndef compute(x):\n    return x + VALUE\n"

    # 1) Bad before substring (0 matches) -> retry sees exact feedback and recovers.
    bad_before_prompts: list[dict[str, Any]] = []

    async def bad_before_then_fix(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        bad_before_prompts.append(ctx)
        if len(bad_before_prompts) == 1:
            return json.dumps(
                {"before": "NONEXISTENT = 99", "after": "VALUE = 20", "rationale": "bad"}
            )
        assert "matched 0 times" in ctx["previous_error"]
        assert "retry_instruction" in ctx
        return json.dumps({"before": "VALUE = 10", "after": "VALUE = 20", "rationale": "fixed"})

    op_before = CodeDiff(
        bad_before_then_fix, "opt", path="mod.py", source=base_source, revision="r0"
    )
    (cand1,) = await op_before.propose(SPEC, [Candidate(candidate_id="root")], 1)
    assert cand1.diff and "VALUE = 20" in cand1.diff
    assert op_before.errors == 0
    assert len(bad_before_prompts) == 2

    # Subsequent proposal in the same campaign sees recent_rejected_edits in research memory.
    follow_prompts: list[dict[str, Any]] = []

    async def inspect_memory(prompt: str, schema: dict[str, Any], seed: int) -> str:
        follow_prompts.append(json.loads(prompt))
        return json.dumps({"before": "VALUE = 10", "after": "VALUE = 30", "rationale": "next"})

    op_before.generate = inspect_memory
    await op_before.propose(SPEC, [Candidate(candidate_id="root")], 1)
    assert any(
        "matched 0 times" in row["error"] for row in follow_prompts[0]["recent_rejected_edits"]
    )

    # 2) SyntaxError -> retry sees SyntaxError message and recovers.
    syntax_prompts: list[dict[str, Any]] = []

    async def syntax_then_fix(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        syntax_prompts.append(ctx)
        if len(syntax_prompts) == 1:
            return json.dumps(
                {
                    "before": "return x + VALUE",
                    "after": "return x + (",
                    "rationale": "broken syntax",
                }
            )
        assert "SyntaxError" in ctx["previous_error"]
        return json.dumps(
            {"before": "return x + VALUE", "after": "return x * VALUE", "rationale": "valid syntax"}
        )

    op_syntax = CodeDiff(syntax_then_fix, "opt", path="mod.py", source=base_source, revision="r0")
    (cand2,) = await op_syntax.propose(SPEC, [Candidate(candidate_id="root")], 1)
    assert cand2.diff and "return x * VALUE" in cand2.diff
    assert op_syntax.errors == 0
    assert len(syntax_prompts) == 2

    # 3) Malformed JSON (ValidationError) -> retry recovers cleanly.
    json_calls = 0

    async def bad_json_then_fix(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal json_calls
        json_calls += 1
        ctx = json.loads(prompt)
        if json_calls == 1:
            return '{"wrong": 123}'
        assert "previous_error" in ctx
        return json.dumps({"content": "valid now", "rationale": "fixed schema"})

    op_text = TextRewrite(bad_json_then_fix, "rewrite")
    (cand3,) = await op_text.propose(SPEC, [Candidate(candidate_id="root", text="old")], 1)
    assert cand3.text == "valid now"
    assert op_text.errors == 0
    assert json_calls == 2

    # 4) Tight timeout budget (< 2s remaining) skips retry so it never blows the deadline.
    tight_calls = 0

    async def always_bad(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal tight_calls
        tight_calls += 1
        return '{"wrong": 123}'

    op_tight = TextRewrite(always_bad, "rewrite")
    tight_spec = replace(SPEC, proposal_timeout_seconds=1.0)
    assert await op_tight.propose(tight_spec, [Candidate(candidate_id="root", text="old")], 1) == []
    assert tight_calls == 1
    assert op_tight.errors == 1


def test_search_options_auto_infers_default_operators(tmp_path: Path) -> None:
    (tmp_path / "train.py").write_text("LR = 0.01\n", encoding="utf-8")
    (tmp_path / "model.py").write_text("D = 64\n", encoding="utf-8")
    spec = replace(SPEC, task_dir=str(tmp_path))

    # 1) Default (no LLM / path config) stays 100% backwards compatible.
    default_opts = SearchOptions.model_validate({})
    assert default_opts.operators == ["param-mutate", "crossover"]
    param_opts = SearchOptions.model_validate({"space": {"lr": [0.01, 0.1]}})
    assert param_opts.operators == ["param-mutate", "crossover"]
    default_portfolio = param_opts.build(spec)
    assert isinstance(default_portfolio.operators["param-mutate"], ParamMutation)
    assert isinstance(default_portfolio.operators["crossover"], Crossover)

    # 2) path set -> ["llm-code-diff", "llm-code-crossover"]
    code_single = SearchOptions.model_validate(
        {"path": "train.py", "model": "gpt-4o", "provider": "openai", "objective": "lower loss"}
    )
    assert code_single.operators == ["llm-code-diff", "llm-code-crossover"]
    code_single_portfolio = code_single.build(spec)
    assert isinstance(code_single_portfolio.operators["llm-code-diff"], CodeDiff)
    assert isinstance(code_single_portfolio.operators["llm-code-crossover"], CodeCrossover)

    # 3) paths set -> ["llm-code-diff", "llm-code-crossover"]
    code_multi = SearchOptions.model_validate(
        {
            "paths": ["train.py", "model.py"],
            "provider": "agent",
            "agent_command": ["echo", "{}"],
            "objective": "lower loss",
        }
    )
    assert code_multi.operators == ["llm-code-diff", "llm-code-crossover"]
    code_multi_portfolio = code_multi.build(spec)
    assert isinstance(code_multi_portfolio.operators["llm-code-diff"], CodeDiff)
    assert isinstance(code_multi_portfolio.operators["llm-code-crossover"], CodeCrossover)

    # 4) model + objective (no space) -> ["llm-text-rewrite"]
    text_by_model = SearchOptions.model_validate({"model": "qwen2.5", "objective": "shorten"})
    assert text_by_model.operators == ["llm-text-rewrite"]
    assert isinstance(text_by_model.build(spec).operators["llm-text-rewrite"], TextRewrite)

    # 5) explicit provider + objective -> ["llm-text-rewrite"]
    text_by_provider = SearchOptions.model_validate(
        {"provider": "anthropic", "objective": "shorten"}
    )
    assert text_by_provider.operators == ["llm-text-rewrite"]

    # 6) agent_command + objective -> ["llm-text-rewrite"]
    text_by_agent = SearchOptions.model_validate(
        {"provider": "agent", "agent_command": ["echo", "{}"], "objective": "shorten"}
    )
    assert text_by_agent.operators == ["llm-text-rewrite"]

    # 7) model + objective + string-only space -> ["llm-choice-rewrite"]
    choice_opts = SearchOptions.model_validate(
        {
            "model": "qwen2.5",
            "objective": "maximize score",
            "space": {"opt": ["adam", "sgd"], "act": ["relu", "gelu"]},
        }
    )
    assert choice_opts.operators == ["llm-choice-rewrite"]
    assert isinstance(choice_opts.build(spec).operators["llm-choice-rewrite"], ChoiceRewrite)

    # 8) model + objective + numeric/mixed space -> ["llm-text-rewrite"] (not choice-rewrite)
    mixed_opts = SearchOptions.model_validate(
        {
            "model": "qwen2.5",
            "objective": "maximize score",
            "space": {"opt": ["adam", "sgd"], "lr": [0.001, 0.01]},
        }
    )
    assert mixed_opts.operators == ["llm-text-rewrite"]

    # 9) Explicit operators always win over inference.
    explicit_opts = SearchOptions.model_validate(
        {
            "operators": ["param-mutate"],
            "path": "train.py",
            "model": "gpt-4o",
            "objective": "lower loss",
        }
    )
    assert explicit_opts.operators == ["param-mutate"]

    # 10) Objective alone without provider/model/agent_command/path stays param-mutate + crossover.
    obj_only = SearchOptions.model_validate({"objective": "lower loss"})
    assert obj_only.operators == ["param-mutate", "crossover"]
