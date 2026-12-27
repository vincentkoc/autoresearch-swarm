"""Exact index equivalence and deterministic work bounds on synthetic archives."""

import random
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from research_swarm.swarm.command import _incremental_archive_index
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
from research_swarm.swarm.operators.config import SearchOptions
from research_swarm.swarm.operators.llm import TextRewrite
from research_swarm.swarm.operators.novelty import Fingerprint, NoveltyFilter, _jaccard
from research_swarm.swarm.operators.portfolio import SearchPortfolio
from research_swarm.swarm.population import Population


def spec() -> CampaignSpec:
    return CampaignSpec(
        campaign_id="index",
        metric="score",
        direction="maximize",
        command=("unused",),
        max_trials=10000,
        max_workers=1,
    )


def result(
    cid: str, *, seed: int = 0, fidelity: float = 1.0, family: str = "a", score: float = 1.0
) -> Result:
    trial = Trial(
        trial_id=f"{cid}-{seed}-{fidelity}",
        campaign_id="index",
        candidate=Candidate(candidate_id=cid, family=family),
        seed=seed,
        fidelity=fidelity,
    )
    return Result(
        attempt=Attempt(
            attempt_id=trial.trial_id, trial=trial, worker_id="w", number=1, started_at=0
        ),
        status="ok",
        metrics={"score": score, "limit": 0.0},
    )


@pytest.mark.parametrize("workers,top_k", [(1, 1), (1, 3), (4, 1)])
@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_population_matches_scan_after_each_mutation_and_replay(
    workers: int, top_k: int, direction: str
) -> None:
    campaign = replace(
        spec(),
        max_workers=workers,
        top_k=top_k,
        direction=direction,  # type: ignore[arg-type]
        constraints=(MetricConstraint("limit", "<=", 1.0),),
        reference_baselines=(ReferenceBaseline(name="floor", score=1.0),),
        baseline_floor="floor",
    )
    indexed = Population(campaign, min_replicates=2)
    scanned = Population(campaign, min_replicates=2, incremental_index=False)
    rng = random.Random(71)
    observations = []
    for i in range(220):
        item = result(
            f"c{rng.randrange(12)}",
            seed=rng.randrange(3),
            fidelity=rng.choice((0.25, 1.0, 2.0)),
            family=rng.choice(("a", "b")),
            score=float(rng.randrange(4)),
        )
        if i % 9 == 0:
            item = replace(item, status="failed", metrics={})
        elif i % 13 == 0:
            item = replace(item, metrics={"limit": 2.0})  # DQ even without objective
        elif i % 17 == 0:
            item = replace(item, metrics={"score": float("nan"), "limit": 0.0})
        observations.append(item)
        indexed.add(item)
        scanned.add(item)
        for family in (None, "a", "b", "absent"):
            for floor in (False, True):
                expected = scanned.ranked(family=family, require_baseline_floor=floor)
                assert indexed.ranked(family=family, require_baseline_floor=floor) == expected
                assert (
                    list(indexed.iter_ranked(family=family, require_baseline_floor=floor))
                    == expected
                )
                assert indexed.top(family=family, require_baseline_floor=floor) == expected[:top_k]
    replay = Population(campaign, min_replicates=2)
    for item in observations:
        replay.add(item)
    for family in (None, "a", "b"):
        assert list(replay.iter_ranked(family=family)) == scanned.ranked(family=family)
        assert replay.top(family=family) == indexed.top(family=family)
    assert tuple(indexed.archive) == tuple(scanned.archive) == tuple(replay.archive)


def test_family_replacement_on_failure_moves_all_fidelities_and_invalidates_cache() -> None:
    pop = Population(spec())
    for fid in (0.5, 1.0):
        pop.add(result("z", fidelity=fid))
        pop.add(result("a", fidelity=fid))
    assert pop.top(family="a")[0].result.attempt.trial.candidate.candidate_id == "z"
    assert pop.ranked(family="b") == []
    pop.add(replace(result("z", fidelity=0.5, family="b"), status="failed"))
    assert [x.result.attempt.trial.candidate.candidate_id for x in pop.ranked(family="a")] == ["a"]
    assert pop.top(family="b")[0].result.attempt.trial.fidelity == 1.0
    pop.add(replace(result("z", family="a"), status="lost"))
    assert pop.top(family="a")[0].result.attempt.trial.candidate.candidate_id == "z"


class CountingList(list[Result]):
    visits = 0

    def __iter__(self) -> Iterator[Result]:
        for item in super().__iter__():
            self.visits += 1
            yield item


def test_archive_snapshot_is_constant_work_and_stable_after_append() -> None:
    pop = Population(spec())
    records = CountingList(result(str(i)) for i in range(1000))
    pop._archive = records
    first = pop.archive
    assert len(first) == 1000
    assert records.visits == 0
    pop.add(result("next"))
    second = pop.archive
    assert records.visits == 0
    assert len(first) == 1000 and len(second) == 1001
    assert first[-1] == records[999]
    assert first[-2:] == tuple(records[998:1000])
    assert first[::-1] == tuple(reversed(records[:1000]))
    with pytest.raises(IndexError):
        _ = first[1000]
    assert tuple(first) == tuple(records[:1000])


def test_population_does_not_scan_unrelated_groups_and_recomputes_only_changed_mean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import research_swarm.swarm.population as module

    pop = Population(spec())
    for i in range(1000):
        pop.add(result(f"old-{i}", fidelity=0.5))
    for i in range(10):
        pop.add(result(f"current-{i}"))

    class NoGroupScan(dict[tuple[float, str], dict[int, Result]]):
        def __iter__(self) -> Iterator[tuple[float, str]]:
            raise AssertionError("ranking scanned unrelated groups")

        def items(self):  # type: ignore[no-untyped-def]
            raise AssertionError("ranking scanned unrelated groups")

    pop._groups = NoGroupScan(pop._groups)
    calls = 0
    original = module.fmean

    def counted(values: Iterator[float]) -> float:
        nonlocal calls
        calls += 1
        return original(values)

    monkeypatch.setattr(module, "fmean", counted)
    assert len(pop.ranked()) == 10
    assert calls == 10
    assert len(pop.top()) == 1  # initialize heap
    pop.add(result("current-1", score=4.0))
    assert pop.top()[0].score == 4.0
    assert calls == 11
    assert len(pop.ranked()) == 10
    assert calls == 11

    # Querying a built top frontier must not iterate the membership set.
    class NoIteration(set[str]):
        def __iter__(self) -> Iterator[str]:
            raise AssertionError("top scanned all eligible candidates")

    pop._eligible_by_fidelity[1.0] = NoIteration(pop._eligible_by_fidelity[1.0])
    assert pop.top()[0].score == 4.0


def test_repeated_seed_overwrites_compact_stale_frontier() -> None:
    indexed = Population(spec())
    scanned = Population(spec(), incremental_index=False)
    for i in range(300):
        item = result("same", score=float(i % 7))
        indexed.add(item)
        scanned.add(item)
        assert indexed.top() == scanned.top()
    assert len(indexed._heaps[None, 1.0, False]) <= 67
    assert indexed.measure(1.0, "same").replicates == 1


@pytest.mark.parametrize("threshold", [0.0, 0.8, 1.0])
def test_novelty_postings_match_exact_scan_and_registration_ties(threshold: float) -> None:
    indexed = NoveltyFilter(threshold)
    scanned = NoveltyFilter(threshold, inverted_index=False)
    rng = random.Random(83)
    for i in range(160):
        fp = frozenset((str(j),) for j in rng.sample(range(30), rng.randrange(31)))
        cid = f"c{i % 31}"
        indexed._store_locked(cid, fp)
        scanned._store_locked(cid, fp)
        for query in (fp, frozenset(), frozenset({("absent",)}), frozenset({("1",), ("2",)})):
            for excluded in (None, cid, "c0"):
                eligible = [
                    (key, _jaccard(query, value))
                    for key, value in scanned._fingerprints.items()
                    if key != excluded
                ]
                expected = max(eligible, key=lambda pair: pair[1], default=(None, 0.0))
                expected_pair = (expected[1], expected[0])
                assert indexed._max_similarity_locked(query, exclude_id=excluded) == expected_pair
                assert scanned._max_similarity_locked(query, exclude_id=excluded) == expected_pair
        for shingle, posting in indexed._postings.items():
            assert posting == {
                key for key, value in indexed._fingerprints.items() if shingle in value
            }
    for text in ("", "alpha beta gamma", "alpha beta delta"):
        assert indexed.is_novel(text) == scanned.is_novel(text)
        candidate = Candidate(candidate_id="c0", text=text)
        assert indexed.check_and_register(candidate) == scanned.check_and_register(candidate)


def test_sparse_novelty_visits_only_matching_postings(monkeypatch: pytest.MonkeyPatch) -> None:
    import research_swarm.swarm.operators.novelty as module

    indexed = NoveltyFilter()
    scanned = NoveltyFilter(inverted_index=False)
    for i in range(2000):
        fp = frozenset({(str(i),)})
        indexed._store_locked(str(i), fp)
        scanned._store_locked(str(i), fp)
    calls = 0
    original = module._jaccard

    def counted(a: Fingerprint, b: Fingerprint) -> float:
        nonlocal calls
        calls += 1
        return original(a, b)

    monkeypatch.setattr(module, "_jaccard", counted)
    visits = 0

    class CountingPosting(set[str]):
        def __iter__(self) -> Iterator[str]:
            nonlocal visits
            for cid in super().__iter__():
                visits += 1
                yield cid

    indexed._postings = {key: CountingPosting(value) for key, value in indexed._postings.items()}
    query = frozenset({("1999",), ("new",)})
    assert indexed._max_similarity_locked(query) == (0.5, "1999")
    assert calls == 0
    assert visits == 1
    assert scanned._max_similarity_locked(query) == (0.5, "1999")
    assert calls == 2000


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("threshold", [0.0, 1.0])
def test_empty_archive_exclusion_and_threshold_boundaries(indexed: bool, threshold: float) -> None:
    flt = NoveltyFilter(threshold, inverted_index=indexed)
    assert flt.is_novel("") == (True, 0.0, None)
    candidate = Candidate(candidate_id="only", text="alpha beta gamma")
    assert flt.check_and_register(candidate) == (True, 0.0, None)
    assert flt.is_novel(candidate) == (False, 1.0, "only")
    assert flt.check_and_register(candidate) == (threshold > 0, 0.0, None)
    flt.register("", candidate_id="empty")
    flt.register("", candidate_id="other-empty")
    assert flt.is_novel("") == (False, 1.0, "empty")
    assert flt._max_similarity_locked(frozenset(), exclude_id="empty") == (1.0, "other-empty")


def test_baseline_floor_does_not_fall_back_to_lower_fidelity() -> None:
    campaign = replace(
        spec(),
        reference_baselines=(ReferenceBaseline(name="floor", score=2),),
        baseline_floor="floor",
    )
    for indexed in (True, False):
        pop = Population(campaign, incremental_index=indexed)
        pop.add(result("low", fidelity=0.5, score=5))
        pop.add(result("high", fidelity=1.0, score=1))
        assert pop.top(require_baseline_floor=True) == []
        assert list(pop.iter_ranked(require_baseline_floor=True)) == []
        assert pop.ranked(require_baseline_floor=True) == []


def test_swarm_loop_nominate_uses_iter_ranked_and_respects_toggle(monkeypatch: Any) -> None:
    dummy: Any = object()
    loop = SwarmLoop(spec(), dummy, dummy, dummy, incremental_index=True)
    assert loop.population.incremental_index is True
    best = replace(
        result("best", family="a", score=10.0),
        attempt=replace(
            result("best", family="a", score=10.0).attempt,
            trial=replace(
                result("best", family="a", score=10.0).attempt.trial,
                candidate=Candidate(candidate_id="best", family="a", params={"x": 1}),
            ),
        ),
    )
    second = replace(
        result("second", family="b", score=8.0),
        attempt=replace(
            result("second", family="b", score=8.0).attempt,
            trial=replace(
                result("second", family="b", score=8.0).attempt.trial,
                candidate=Candidate(candidate_id="second", family="b", params={"x": 2}),
            ),
        ),
    )
    loop.population.add(best)
    loop.population.add(second)
    loop._rejected.add(candidate_key(best.attempt.trial.candidate))

    def fail_ranked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("SwarmLoop._nominate should stream via iter_ranked")

    monkeypatch.setattr(loop.population, "ranked", fail_ranked)
    nominated = loop._nominate()
    assert nominated is not None
    assert nominated.result.attempt.trial.candidate.candidate_id == "second"

    disabled = SwarmLoop(spec(), dummy, dummy, dummy, incremental_index=False)
    assert disabled.population.incremental_index is False


def test_search_options_propagate_index_toggles() -> None:
    campaign = replace(spec(), search={"incremental_archive_index": False})
    assert _incremental_archive_index(campaign) is False
    override = replace(campaign, options={"search": {"incremental_archive_index": True}})
    assert _incremental_archive_index(override) is True
    bad = replace(spec(), search={"incremental_archive_index": "no"})
    with pytest.raises(ValueError, match="boolean"):
        _incremental_archive_index(bad)

    opts = SearchOptions.model_validate(
        {
            "novelty_threshold": 0.7,
            "novelty_inverted_index": False,
            "incremental_archive_index": False,
        }
    )
    assert opts.novelty_inverted_index is False
    assert opts.incremental_archive_index is False

    class StubLLM:
        def complete(self, *_args: Any, **_kwargs: Any) -> str:
            return "candidate text"

    op = TextRewrite(StubLLM(), objective="improve score")
    portfolio = SearchPortfolio(
        spec(),
        {"rewrite": op},
        novelty_threshold=0.7,
        novelty_inverted_index=False,
    )
    assert portfolio._managed_novelty_filters
    assert all(not flt.inverted_index for flt in portfolio._managed_novelty_filters)
