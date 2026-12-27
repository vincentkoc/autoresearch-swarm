"""Prompt-boundary tests use synthetic private sentinels; no live providers."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError

from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.loop import SwarmLoop, candidate_key
from research_swarm.swarm.operators.config import ModelConfig, SearchOptions
from research_swarm.swarm.operators.coordination import ContextPolicy, ReservationBook, retrieve
from research_swarm.swarm.operators.llm import CodeCrossover, TextRewrite
from research_swarm.swarm.operators.novelty import NoveltyFilter
from research_swarm.swarm.operators.portfolio import SearchPortfolio
from research_swarm.swarm.scratchpad import Scratchpad
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.verifier import StaticCandidateVerifier, VerificationResult

ROOT = Candidate(candidate_id="root", text="user seed")
SPEC = CampaignSpec(
    campaign_id="blind",
    metric="loss",
    direction="minimize",
    command=("train",),
    candidates=(ROOT,),
    max_trials=30,
    max_workers=2,
    max_attempts=1,
)


def obs(candidate: Candidate, *, campaign: str = "blind", status: str = "ok") -> Result:
    return Result(
        attempt=Attempt(
            attempt_id=candidate.candidate_id,
            trial=Trial(
                trial_id=candidate.candidate_id,
                campaign_id=campaign,
                candidate=candidate,
                seed=0,
                fidelity=1.0,
            ),
            worker_id="worker",
            number=1,
            started_at=0,
        ),
        status=status,
        metrics={"loss": 1.0, "held_out": 999.0},  # type: ignore[arg-type]
        feedback={"summary": "HELDOUT_SENTINEL"},
        error="PRIVATE_ERROR",
        logs=("PRIVATE_LOG",),
    )


async def test_simultaneous_blind_arms_never_receive_peer_or_stale_context() -> None:
    prompts: dict[str, list[str]] = {"a": [], "b": []}
    barrier = threading.Barrier(2)

    def operator(name: str) -> TextRewrite:
        async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
            prompts[name].append(prompt)
            barrier.wait(timeout=5)
            return json.dumps({"content": f"draft {name}", "rationale": f"PRIVATE_{name}"})

        return TextRewrite(generate, "user objective")

    ops = {name: operator(name) for name in prompts}
    portfolio = SearchPortfolio(SPEC, ops, scratchpad_interval=1, program="PRIVATE_PROGRAM")
    for name in ops:
        private = Candidate(candidate_id=f"PRIVATE_{name}", text=f"PRIVATE_{name}", operator=name)
        # Both actual portfolio replay and deliberately contaminated legacy caches.
        portfolio.tell(obs(private))
        for victim in ops.values():
            victim.tell(obs(private))
            victim.set_research_program("PRIVATE_PROGRAM")
            victim.set_scratchpad(Scratchpad())
            victim.set_contrastive_context([{"text": "PRIVATE_CONTRAST"}])
    saved = portfolio.checkpoint_state()
    portfolio.restore_state(saved)
    await portfolio._refresh_meta(SPEC)
    assert not any(prompts.values())  # no hidden shared meta call
    for name in ops:
        parents = portfolio._arm_context(name, portfolio._parents())
        assert parents == [ROOT]
    assert await portfolio.ask(SPEC, [], 1)  # issue declared seed first
    proposals = await portfolio.ask(SPEC, [], 2)
    assert len(proposals) == 2
    for name in prompts:
        assert len(prompts[name]) == 1
        assert "user objective" in prompts[name][0]
        assert "user seed" in prompts[name][0]
        assert "PRIVATE" not in prompts[name][0]
        assert "HELDOUT" not in prompts[name][0]
        assert "999" not in prompts[name][0]


async def test_blind_novelty_retry_and_diagnosis_are_generic() -> None:
    prompts: list[str] = []

    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompts.append(prompt)
        return json.dumps({"content": "duplicate", "rationale": "own rationale"})

    novelty = NoveltyFilter()
    novelty.register(Candidate(candidate_id="SECRET_PEER_ID", text="duplicate"))
    op = TextRewrite(generate, "objective", novelty_filter=novelty)
    portfolio = SearchPortfolio(SPEC, {"a": op})
    portfolio._arm_context("a", [])
    failed = obs(ROOT, status="failed")
    assert await op.propose(SPEC, [ROOT], 1, failure=failed) == []
    assert len(prompts) == 2
    combined = "".join(prompts)
    assert "previous_error" in combined
    for forbidden in (
        "SECRET_PEER_ID",
        "similarity",
        "threshold",
        "PRIVATE_ERROR",
        "PRIVATE_LOG",
        "HELDOUT_SENTINEL",
    ):
        assert forbidden not in combined


async def test_crossover_filters_stale_summary_and_disallowed_parent() -> None:
    prompts: list[str] = []

    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompts.append(prompt)
        return json.dumps({"before": "x = 1", "after": "x = 2", "rationale": "own"})

    op = CodeCrossover(generate, "objective", path="x.py", source="x = 1\n")
    b = Candidate(candidate_id="b", params={"v": 2})
    portfolio = SearchPortfolio(replace(SPEC, candidates=(ROOT, b)), {"a": op})
    op._remember_rationale(ROOT.candidate_id, "PRIVATE_RATIONALE")
    op.set_research_program("PRIVATE_PROGRAM")
    portfolio._arm_context("a", [])
    await op._one_pair(SPEC, ROOT, b, 1)
    assert prompts and "PRIVATE" not in prompts[0]
    assert await op._one_pair(SPEC, ROOT, Candidate(candidate_id="peer"), 2) is None
    assert len(prompts) == 1


def test_retrieval_filters_before_citation_ranking_and_bounds() -> None:
    a = Candidate(candidate_id="a", text="own", operator="left")
    b = Candidate(candidate_id="b", text="own child", parents=("a",), operator="left")
    c = Candidate(candidate_id="c", text="PEER", parents=("a",), operator="right")
    bad = Candidate(candidate_id="bad", text="DISQUALIFIED", parents=("c",))
    foreign = Candidate(candidate_id="foreign", text="FOREIGN", parents=("c",))
    failed = Candidate(candidate_id="failed", text="FAILED", parents=("c",))
    archive = [
        obs(a),
        obs(b),
        obs(c),
        obs(bad),
        obs(foreign, campaign="other"),
        obs(failed, status="failed"),
    ]
    owners = {"a": "left", "b": "left", "c": "right"}

    def get(policy: ContextPolicy) -> list[dict[str, Any]]:
        return retrieve(
            SPEC, archive, arm="left", owners=owners, policy=policy, excluded={candidate_key(bad)}
        )

    assert get(ContextPolicy()) == []
    own = get(ContextPolicy(own_history=True))
    assert [r["source_candidate_id"] for r in own] == ["a", "b"]
    assert own[0]["lineage_citations"] == 1
    assert "PEER" not in json.dumps(own)
    assert "held_out" not in json.dumps(own)
    shared = get(ContextPolicy(shared_history=True, retrieval_k=1))
    assert shared[0]["lineage_citations"] == 2
    assert len(shared) == 1
    assert get(ContextPolicy(shared_history=True, retrieval_scan=1)) == []


def test_pending_and_verifier_exclusion_fail_closed_and_resume() -> None:
    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        raise AssertionError("not called")

    spec = replace(SPEC, verify={"audit_provider": "agent"})
    op = TextRewrite(generate, "objective")
    policy = ContextPolicy(own_history=True)
    p = SearchPortfolio(spec, {"a": op}, context_policy=policy)
    own = Candidate(candidate_id="own", text="OWN", operator="a")
    p.tell(obs(own))
    assert p._arm_context("a", []) == [ROOT]
    p.set_context_exclusions([])
    assert "own" in {c.candidate_id for c in p._arm_context("a", [])}
    pending = replace(obs(own).attempt.trial, seed=1)
    p.restore_trials([pending])
    assert p._arm_context("a", []) == [ROOT]
    resumed = SearchPortfolio(
        spec, {"a": TextRewrite(generate, "objective")}, context_policy=policy
    )
    resumed.tell(obs(own))
    resumed.restore_trials([pending])
    resumed.set_context_exclusions([])
    assert resumed._arm_context("a", []) == [ROOT]
    p.set_context_exclusions([candidate_key(own)])
    assert p._arm_context("a", []) == [ROOT]


def test_reservations_atomic_bounded_expire_and_cancel() -> None:
    now = [0.0]
    book = ReservationBook(clock=lambda: now[0])
    policy = ContextPolicy(reservation_capacity=1, reservation_seconds=2.0)
    candidate = Candidate(candidate_id="a", text="same draft")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: book.reserve(candidate, policy), range(2)))
    assert sorted(results) == [False, True]
    other = Candidate(candidate_id="other", text="different")
    assert not book.reserve(other, policy)
    now[0] = 2.0
    assert len(book) == 0
    assert book.reserve(other, policy)
    book.release(other)
    assert len(book) == 0
    assert book.reserve(candidate, policy)


def test_model_and_operator_overrides_reach_constructors() -> None:
    options = SearchOptions(
        objective="objective",
        operators=["llm-text-rewrite"],
        context=ContextPolicy(own_history=True),
        models=[
            ModelConfig(provider="ollama", model="a", context=ContextPolicy(blind=False)),
            ModelConfig(
                provider="ollama",
                model="b",
                operator_context={"llm-text-rewrite": ContextPolicy(retrieval_k=2)},
            ),
        ],
    )
    portfolio = options.build(SPEC)
    a, b = portfolio.operators.values()
    assert isinstance(a, TextRewrite) and isinstance(b, TextRewrite)
    assert not a.context_policy.blind
    assert b.context_policy.blind and b.context_policy.own_history
    assert b.context_policy.retrieval_k == 2


@pytest.mark.parametrize(
    "raw",
    [
        {"retrieval_k": -1},
        {"retrieval_k": 33},
        {"retrieval_scan": 0},
        {"reservation_seconds": float("nan")},
        {"blind": "yes"},
        {"unknown": True},
        {"similarity_threshold": 1.1},
        {"reservation_capacity": 0},
    ],
)
def test_invalid_policies_rejected(raw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ContextPolicy.model_validate(raw)


async def test_toggle_off_retains_legacy_history_and_meta_broadcast() -> None:
    prompts: list[str] = []

    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompts.append(prompt)
        return json.dumps({"content": "new", "rationale": "own"})

    op = TextRewrite(generate, "objective")
    p = SearchPortfolio(
        SPEC, {"a": op}, context_policy=ContextPolicy(blind=False, coordination=False)
    )
    p.tell(obs(Candidate(candidate_id="peer", text="PEER", operator="other")))
    p._broadcast_research_program("SHARED_PROGRAM")
    await op.propose(SPEC, [ROOT], 1)
    assert "PEER" in prompts[0] and "SHARED_PROGRAM" in prompts[0]


def test_aliasing_arms_and_inactive_overrides_are_rejected() -> None:
    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        raise AssertionError("not called")

    op = TextRewrite(generate, "objective")
    with pytest.raises(ValueError, match="own operator instance"):
        SearchPortfolio(SPEC, {"a": op, "b": op})
    with pytest.raises(ValueError, match="inactive operator"):
        SearchOptions(
            space={"x": [1, 2]}, operator_context={"llm-text-rewrite": ContextPolicy()}
        ).build(SPEC)


def test_resume_leases_only_pending_work_and_discard_releases() -> None:
    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        raise AssertionError("not called")

    p = SearchPortfolio(SPEC, {"a": TextRewrite(generate, "objective")})
    done = Candidate(candidate_id="done", text="done")
    pending = Candidate(candidate_id="pending", text="pending")
    p.tell(obs(done))
    p.restore_trials([obs(done).attempt.trial, obs(pending).attempt.trial])
    assert len(p._reservations) == 1
    p.discard(pending)
    assert len(p._reservations) == 0
    assert not p._pending_context


def test_optional_similarity_admission_has_no_peer_hints() -> None:
    book = ReservationBook()
    first = Candidate(candidate_id="first", text="def f(x):\n    return x + 1\n")
    same_structure = replace(first, candidate_id="second", text="def f(x):\n    return x+1\n")
    policy = ContextPolicy(similarity_threshold=0.95)
    assert book.reserve(first, policy) is True
    assert book.reserve(same_structure, policy) is False
    book.release(first)
    assert book.reserve(same_structure, policy) is True


async def test_blind_replay_preserves_exact_novelty_without_prompt_history() -> None:
    prompts: list[str] = []

    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompts.append(prompt)
        return json.dumps({"content": "archived duplicate", "rationale": "own"})

    op = TextRewrite(generate, "objective")
    p = SearchPortfolio(SPEC, {"a": op}, novelty_threshold=0.95)
    peer = Candidate(candidate_id="PRIVATE_ARCHIVED_ID", text="archived duplicate", operator="b")
    p.tell(obs(peer))
    p._arm_context("a", [])
    assert await op.propose(SPEC, [ROOT], 1) == []
    assert len(prompts) == 2
    assert "PRIVATE_ARCHIVED_ID" not in "".join(prompts)
    assert not op._recent


async def test_swarm_loop_syncs_exclusions_on_resume_and_discards_unsubmitted(
    tmp_path: Any,
) -> None:
    store = SQLiteStore(tmp_path / "blind-loop.sqlite")
    excluded_candidate = Candidate(candidate_id="bad", text="bad recipe")
    static_bad = Candidate(candidate_id="static-bad", text="forbidden")
    over_budget = Candidate(candidate_id="over-budget", text="too expensive", fidelity=1.0)
    spec = CampaignSpec(
        campaign_id="blind-loop",
        metric="loss",
        direction="minimize",
        command=("unused",),
        candidates=(),
        max_trials=5,
        max_workers=1,
        max_attempts=1,
        max_search_work=1,
        full_fidelity_work=2,
        verify={"module": "dummy"},
    )
    store.create_campaign(spec)
    store.record_verifier_rejection(
        spec.campaign_id,
        "audit",
        {
            "candidate_id": excluded_candidate.candidate_id,
            "candidate_key": candidate_key(excluded_candidate),
            "reason": "failed verifier",
            "flags": ["rejected"],
        },
    )

    class RejectStatic(StaticCandidateVerifier):
        def verify_candidate(self, candidate: Candidate) -> VerificationResult:
            if candidate.candidate_id == "static-bad":
                return VerificationResult(approved=False, reason="blocked", flags=("static",))
            return VerificationResult(approved=True, reason="ok")

    class RecordingProposer:
        def __init__(self) -> None:
            self.exclusions_log: list[tuple[str, ...]] = []
            self.discarded: list[str] = []
            self.asked = 0

        def set_context_exclusions(self, recipe_keys: Any) -> None:
            self.exclusions_log.append(tuple(recipe_keys))

        def discard(self, candidate: Candidate) -> None:
            self.discarded.append(candidate.candidate_id)

        async def ask(self, _spec: CampaignSpec, _archive: Any, _room: int) -> list[Candidate]:
            self.asked += 1
            if self.asked == 1:
                return [static_bad]
            if self.asked == 2:
                return [over_budget]
            return []

        def tell(self, _result: Result) -> None:
            return

    class DummyBackend:
        def free_slots(self, _spec: CampaignSpec) -> int:
            return 1

    proposer = RecordingProposer()
    backend: Any = DummyBackend()
    worker: Any = object()
    loop = SwarmLoop(spec, store, backend, worker, proposer=proposer, verifier=RejectStatic())
    await loop.run()
    expected_persisted = candidate_key(excluded_candidate)
    assert proposer.exclusions_log
    assert expected_persisted in proposer.exclusions_log[0]
    assert candidate_key(static_bad) in proposer.exclusions_log[-1]
    assert proposer.discarded == ["static-bad", "over-budget"]


def lease_portfolio() -> tuple[SearchPortfolio, list[float]]:
    async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        raise AssertionError("not called")

    now = [0.0]
    portfolio = SearchPortfolio(
        replace(SPEC, max_attempts=2),
        {"a": TextRewrite(generate, "objective")},
        context_policy=ContextPolicy(reservation_seconds=2.0),
    )
    portfolio._reservations = ReservationBook(clock=lambda: now[0])
    return portfolio, now


def lease_result(candidate: Candidate, *, status: str, number: int = 1) -> Result:
    result = obs(candidate, status=status)
    return replace(
        result,
        attempt=replace(
            result.attempt,
            attempt_id=f"{candidate.candidate_id}-{candidate.seed}-{number}",
            number=number,
            trial=replace(
                result.attempt.trial,
                seed=candidate.seed if candidate.seed is not None else 0,
                fidelity=candidate.fidelity if candidate.fidelity is not None else 1.0,
            ),
        ),
    )


@pytest.mark.parametrize("action", ["complete", "discard"])
def test_stale_issuance_cannot_release_newer_recipe_lease(action: str) -> None:
    p, now = lease_portfolio()
    recipe = Candidate(candidate_id="same-id", text="same recipe", operator="a", seed=1)
    first = p._reserve(recipe)
    assert first is not None
    now[0] = 2.0
    second = p._reserve(replace(recipe, seed=2))
    assert second is not None
    if action == "complete":
        p.tell(lease_result(first, status="ok"))
    else:
        p.discard(first)
    assert len(p._reservations) == 1
    assert (candidate_key(second), 2, 1.0) in p._pending_context
    assert p._reserve(replace(recipe, seed=3)) is None
    p.discard(second)
    assert len(p._reservations) == 0
    assert p._reserve(replace(recipe, seed=3)) is not None


@pytest.mark.parametrize("status", ["failed", "lost"])
@pytest.mark.parametrize("restore", [False, True])
def test_retryable_attempt_keeps_recipe_lease_until_terminal(status: str, restore: bool) -> None:
    p, _ = lease_portfolio()
    candidate = Candidate(candidate_id="retry", text="retry recipe", operator="a", seed=1)
    first = p._reserve(candidate)
    assert first is not None
    retry = lease_result(first, status=status)
    if restore:
        p, _ = lease_portfolio()
        p.tell(retry)
        p.restore_trials([retry.attempt.trial])
    else:
        p.tell(retry)
    assert len(p._reservations) == 1
    assert (candidate_key(first), 1, 1.0) in p._pending_context
    assert p._reserve(replace(candidate, seed=2)) is None
    p.tell(lease_result(first, status=status, number=2))
    assert len(p._reservations) == 0
    assert not p._pending_context
    assert p._reserve(replace(candidate, seed=2)) is not None
