import asyncio
import json
import math
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.operators import llm
from research_swarm.swarm.operators.bandit import OperatorBandit
from research_swarm.swarm.operators.config import SearchOptions
from research_swarm.swarm.operators.coordination import ContextPolicy
from research_swarm.swarm.operators.factorial import FiniteMutation
from research_swarm.swarm.operators.llm import TextRewrite
from research_swarm.swarm.operators.params import ParamMutation
from research_swarm.swarm.operators.portfolio import SearchPortfolio

SPEC = CampaignSpec(
    campaign_id="allocation",
    metric="score",
    direction="maximize",
    command=("evaluate",),
    max_trials=8,
    max_workers=2,
)


def result(name, key, value, cost, *, number=1, fidelity=1.0):
    candidate = Candidate(candidate_id=key, operator=name, params={"label": key})
    trial = Trial(
        trial_id=key, campaign_id=SPEC.campaign_id, candidate=candidate, seed=0, fidelity=fidelity
    )
    attempt = Attempt(
        attempt_id=f"{key}-{number}", trial=trial, worker_id="cpu", number=number, started_at=0
    )
    return Result(
        attempt=attempt,
        status="failed" if value is None else "ok",
        metrics={} if value is None else {"score": value},
        cost=cost,
    )


class Offer:
    def __init__(self, name):
        self.name = name
        self.calls = 0

    async def propose(self, spec, parents, k):
        self.calls += 1
        return [
            Candidate(
                candidate_id=f"{self.name}-{self.calls}",
                operator=self.name,
                params={"new": self.name},
            )
        ]


async def test_gain_per_cost_and_pending_work_survive_replay():
    operators = {name: Offer(name) for name in ("cheap", "expensive")}
    policy = SearchPortfolio(SPEC, operators)
    baseline = result("seed", "baseline", 0, 0)
    cheap = result("cheap", "one", 1, 1)
    pricey = result("expensive", "two", 3, 100)
    # A lower-fidelity score cannot set the reference for full-fidelity gain.
    coarse = result("seed", "coarse", 500, 1, fidelity=0.25)
    archive = [coarse, baseline, cheap, pricey]
    (proposal,) = await policy.ask(SPEC, archive, 1)
    assert proposal.operator == "cheap"
    assert policy.bandit.arms["expensive"].gain == 2
    assert policy.bandit.arms["cheap"].gain == 1
    failure = result("cheap", "failed", None, 30)
    policy.tell(failure)
    policy.tell(failure)
    assert policy.bandit.arms["cheap"].cost == 31

    fresh = SearchPortfolio(SPEC, {name: Offer(name) for name in operators})
    for observation in [*archive, failure]:
        fresh.tell(observation)
    pending = replace(cheap.attempt.trial, trial_id="pending", candidate=proposal)
    fresh.restore_trials([*(r.attempt.trial for r in archive), pending])
    (other,) = await fresh.ask(SPEC, archive, 1)
    assert other.operator == "expensive" and other.params != proposal.params
    assert fresh.bandit.arms["cheap"].cost == policy.bandit.arms["cheap"].cost


async def test_silent_local_model_keeps_fast_sibling_and_does_not_hold_loop():
    async def silent(prompt, schema, seed):
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    model = TextRewrite(silent, "rewrite the text")
    fast = Offer("fast")
    spec = replace(SPEC, proposal_timeout_seconds=0.25)
    policy = SearchPortfolio(
        spec,
        {model.name: model, fast.name: fast},
        context_policy=ContextPolicy(blind=False, coordination=False),
    )
    async with asyncio.timeout(spec.proposal_timeout_seconds):
        children = await policy.ask(spec, [result("seed", "baseline", 0, 0)], 2)
    assert [c.operator for c in children] == ["fast"]
    assert model.timeouts == 1


@pytest.mark.parametrize(
    "error",
    [
        None,
        asyncio.CancelledError("provider cancelled"),
        KeyboardInterrupt("provider interrupted"),
        SystemExit("provider exited"),
        AssertionError("operator defect"),
        ValueError("provider defect"),
        FileNotFoundError("provider configuration missing"),
    ],
)
async def test_completed_provider_delivers_outcome_and_releases_slot(error, monkeypatch):
    release_publisher = threading.Event()

    class PausedPublisher(Future):
        def set_result(self, value):
            super().set_result(value)
            release_publisher.wait(timeout=5)

        def set_exception(self, exc):
            super().set_exception(exc)
            # Keep publication on the worker's stack through the caller's next ask.
            release_publisher.wait(timeout=5)

    monkeypatch.setattr(llm, "Future", PausedPublisher)

    async def interrupted(prompt, schema, seed):
        if seed == SPEC.seed + 1 and error is not None:
            raise error
        return json.dumps({"content": str(seed), "rationale": "rewrite"})

    model = TextRewrite(interrupted, "rewrite the text", concurrency=1)
    policy = SearchPortfolio(
        SPEC, {model.name: model}, context_policy=ContextPolicy(blind=False, coordination=False)
    )
    archive = [result("seed", "baseline", 0, 0)]
    try:
        if error is None:
            (first,) = await policy.ask(SPEC, archive, 1)
            assert first.text == str(SPEC.seed + 1)
        else:
            with pytest.raises(type(error), match=str(error)):
                await policy.ask(SPEC, archive, 1)
        (child,) = await policy.ask(SPEC, archive, 1)
        assert child.text == str(SPEC.seed + 2)
    finally:
        release_publisher.set()
    assert model.errors == model.timeouts == 0


async def test_expected_provider_failures_keep_healthy_siblings():
    async def mixed(prompt, schema, seed):
        if seed == SPEC.seed + 1:
            raise TimeoutError()
        if seed == SPEC.seed + 2:
            raise httpx.ConnectError("provider unavailable")
        if seed == SPEC.seed + 3:
            return '{"content":false}'
        return '{"content":"healthy","rationale":"rewrite"}'

    model = TextRewrite(mixed, "rewrite the text")
    policy = SearchPortfolio(
        SPEC, {model.name: model}, context_policy=ContextPolicy(blind=False, coordination=False)
    )
    (child,) = await policy.ask(SPEC, [result("seed", "baseline", 0, 0)], 4)
    assert child.text == "healthy"
    assert (model.timeouts, model.errors) == (1, 2)


async def test_custom_operators_control_exhaustion_even_with_a_declared_grid():
    operator = Offer("constant")
    spec = replace(SPEC, search_space={"new": ["constant", "next"]})
    policy = SearchPortfolio(spec, {operator.name: operator})
    (first,) = await policy.ask(spec, (), 1)
    assert first.params == {"new": "constant"}
    assert await policy.ask(spec, (), 1) == []


def test_installed_bandit_runs_and_resumes_without_repeating_recipes(tmp_path):
    command = (
        "import json, os; from pathlib import Path; "
        "trial=json.loads(Path(os.environ['SWARM_TRIAL']).read_text()); "
        "score=sum(trial['candidate']['params'].values()); "
        "Path(os.environ['SWARM_METRICS']).write_text(json.dumps({'score':score}))"
    )
    document = {
        "campaign_id": "release-bandit",
        "metric": "score",
        "direction": "maximize",
        "evaluation_mode": "smoke",
        "max_trials": 10,
        "max_workers": 1,
        "command": [sys.executable, "-c", command],
        "search_space": {"x": [0, 1, 2], "y": [0, 1, 2]},
        "candidates": [
            {"candidate_id": "low", "params": {"x": 0, "y": 0}, "text": "starter"},
            {"candidate_id": "high", "params": {"x": 1, "y": 1}, "text": "starter"},
        ],
        "proposer": "research_swarm.swarm.operators.config:from_spec",
        "search": {"replicate": False},
    }
    path = tmp_path / "campaign.yaml"
    path.write_text(json.dumps(document))
    args = [str(Path(sys.executable).parent / "research"), "swarm", "run", str(path)]
    first, resumed = [
        json.loads(
            subprocess.run(args, text=True, capture_output=True, check=True, timeout=20).stdout
        )
        for _ in range(2)
    ]
    assert first["trials"] == first["attempts"] >= 2 and first["failed"] == 0
    assert resumed["attempts"] == first["attempts"] and resumed["selected"] == first["selected"]
    with sqlite3.connect(tmp_path / "swarm.sqlite") as db:
        recipes = [json.loads(row[0]) for row in db.execute("SELECT payload FROM swarm_candidates")]
    assert sum(c["operator"] == "seed" for c in recipes) == 2
    assert all(c["text"] == "starter" for c in recipes)
    coords = [(c["params"]["x"], c["params"]["y"]) for c in recipes]
    assert len(coords) == len(set(coords))


def test_operator_bandit_penalizes_regressions_and_keeps_negative_rates_ordered():
    bandit = OperatorBandit(["productive", "regressing"], exploration=0.25)
    assert bandit.choose(bandit.arms) == "productive"
    bandit.observe("productive", 1.0, 1.0)
    assert bandit.choose(bandit.arms) == "regressing"
    bandit.observe("regressing", 1.0, 1.0)
    # Feed many regressions into "regressing"; it must score strictly below "productive".
    for _ in range(20):
        bandit.observe("regressing", -1.0, 1.0)
    assert bandit.arms["regressing"].regressions == 20
    assert bandit.arms["regressing"].gain == 1.0
    assert bandit.arms["regressing"].net_gain == -19.0
    assert bandit.arms["regressing"].rate < 0 < bandit.arms["productive"].rate
    picks = [bandit.choose(bandit.arms) for _ in range(10)]
    assert picks.count("productive") > picks.count("regressing")

    # When every arm has negative net gain, the less-bad operator must still win (no sign flip).
    all_negative = OperatorBandit(["mild", "terrible"], exploration=0.0)
    for name, loss in [("mild", -1.0), ("terrible", -10.0)]:
        assert all_negative.choose(all_negative.arms) == name
        all_negative.observe(name, loss, 1.0)
    assert all_negative.choose(all_negative.arms) == "mild"
    assert math.isfinite(all_negative.arms["mild"].rate)
    assert math.isfinite(all_negative.arms["terrible"].rate)


async def test_empty_and_duplicate_asks_do_not_inflate_pulls_or_loop():
    class EmptyOp:
        name = "empty"
        calls = 0

        async def propose(self, spec, parents, k):
            self.calls += 1
            return []

    class DuplicateOp:
        name = "dup"

        async def propose(self, spec, parents, k):
            return [
                Candidate(candidate_id=f"dup-{i}", operator=self.name, params={"x": "same"})
                for i in range(k)
            ]

    class ProductiveOp:
        name = "good"
        n = 0

        async def propose(self, spec, parents, k):
            out = []
            for _ in range(k):
                self.n += 1
                out.append(
                    Candidate(
                        candidate_id=f"good-{self.n}", operator=self.name, params={"x": self.n}
                    )
                )
            return out

    empty, dup, good = EmptyOp(), DuplicateOp(), ProductiveOp()
    policy = SearchPortfolio(SPEC, {empty.name: empty, dup.name: dup, good.name: good})
    arms = policy.bandit.arms

    first_batch = await policy.ask(SPEC, [], 3)
    assert len(first_batch) == 2
    # Empty never produced a candidate, so its real pulls must remain 0 (not inflated).
    assert arms["empty"].pulls == 0
    assert arms["empty"].empty_pulls == 1
    assert arms["dup"].pulls == 1
    assert arms["good"].pulls == 1

    # Ask again: dup only emits duplicates of its earlier recipe, so its pulls must not inflate.
    second_batch = await policy.ask(SPEC, [], 2)
    assert len(second_batch) >= 1
    assert all(c.operator == "good" for c in second_batch)
    assert arms["empty"].pulls == 0
    assert arms["dup"].pulls == 1
    assert arms["good"].pulls == 1 + len(second_batch)

    # Give "good" positive realized gain, then ask repeatedly: "empty" must not starve or loop.
    good_cand = next(c for c in first_batch if c.operator == "good")
    archive = [
        result("seed", "base", 0.0, 1.0),
        Result(
            attempt=Attempt(
                attempt_id="g1",
                trial=Trial(
                    trial_id="g1",
                    campaign_id=SPEC.campaign_id,
                    candidate=replace(good_cand, seed=None, fidelity=None),
                    seed=0,
                    fidelity=1.0,
                ),
                worker_id="cpu",
                number=1,
                started_at=0,
            ),
            status="ok",
            metrics={"score": 5.0},
            cost=1.0,
        ),
    ]
    calls_before = empty.calls
    for _ in range(4):
        batch = await policy.ask(SPEC, archive, 1)
        assert len(batch) == 1
        assert batch[0].operator == "good"
    assert arms["empty"].pulls == 0
    assert empty.calls == calls_before


def test_search_options_explicit_finite_factorial_and_param_random_mutate():
    string_space = {"x": ["a", "b"], "y": ["1", "2"]}
    mixed_space = {"x": ["a", "b"], "lr": [0.01, 0.1]}

    explicit = SearchOptions.model_validate(
        {
            "space": string_space,
            "operators": ["finite-factorial", "param-random-mutate", "param-mutate"],
            "replicate": False,
        }
    ).build(SPEC)
    assert isinstance(explicit.operators["finite-factorial"], FiniteMutation)
    assert explicit.operators["finite-factorial"].name == "finite-factorial"
    assert isinstance(explicit.operators["param-random-mutate"], ParamMutation)
    assert explicit.operators["param-random-mutate"].name == "param-random-mutate"
    assert isinstance(explicit.operators["param-mutate"], FiniteMutation)

    numeric = SearchOptions.model_validate(
        {"space": mixed_space, "operators": ["param-mutate"], "replicate": False}
    ).build(SPEC)
    assert isinstance(numeric.operators["param-mutate"], ParamMutation)

    with pytest.raises(ValueError, match="string-valued domains"):
        SearchOptions.model_validate(
            {"space": mixed_space, "operators": ["finite-factorial"], "replicate": False}
        ).build(SPEC)
