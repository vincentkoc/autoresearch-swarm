"""Tests for SWARM_FEEDBACK side-channel and Pareto/CMP/MAP-Elites archives."""

from __future__ import annotations

import json
import math
import random
import sqlite3
import sys
from pathlib import Path

import pytest

from research_swarm.swarm.archive import (
    ArchiveRecord,
    MapElitesGrid,
    clade_metaproductivity,
    clade_statistics,
    complementary_pair,
    pareto_parents,
    records_from_results,
)
from research_swarm.swarm.backends.local import LocalBackend
from research_swarm.swarm.backends.warm import WarmBackend
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.selection import Parent, island_parents
from research_swarm.swarm.store import SQLiteStore
from tests.benchmarks.test_code_opt import GEN1_AFTER, GEN1_BEFORE
from tests.paths import REPO_ROOT
from tests.swarm.test_store import spec as store_spec
from tests.swarm.test_store import trial as store_trial
from tests.swarm.test_worker_http import bearer, worker_http


def _make_attempt(number: int = 1, candidate_id: str = "c1") -> Attempt:
    trial = Trial(
        trial_id=f"trial-{candidate_id}-{number}",
        candidate=Candidate(candidate_id=candidate_id, params={"x": number}),
        campaign_id="feedback-test",
        seed=11,
        fidelity=1.0,
    )
    return Attempt(
        attempt_id=f"att-{candidate_id}-{number}",
        trial=trial,
        worker_id="worker-1",
        number=number,
        started_at=0.0,
    )


def _make_spec(
    tmp_path: Path,
    program: str,
    *,
    timeout: float = 5.0,
    unbuffered: bool = False,
) -> CampaignSpec:
    cmd = (sys.executable, "-u", "-c", program) if unbuffered else (sys.executable, "-c", program)
    return CampaignSpec(
        campaign_id="feedback-test",
        metric="score",
        direction="maximize",
        command=cmd,
        task_dir=str(tmp_path),
        max_trials=5,
        max_workers=2,
        trial_timeout_seconds=timeout,
    )


async def test_local_backend_captures_feedback_on_ok_and_failed_trials(tmp_path: Path) -> None:
    ok_prog = """
import json, os
from pathlib import Path
Path(os.environ["SWARM_METRICS"]).write_text(json.dumps({"score": 1.5}))
fb = {"failing_tests": [], "case_scores": {"t1": 1.0, "t2": 1.0}, "summary": "all green"}
Path(os.environ["SWARM_FEEDBACK"]).write_text(json.dumps(fb))
"""
    ok_res = await LocalBackend(1).execute(_make_spec(tmp_path, ok_prog), _make_attempt(1))
    assert ok_res.status == "ok"
    assert ok_res.metrics == {"score": 1.5}
    assert ok_res.feedback == {
        "failing_tests": [],
        "case_scores": {"t1": 1.0, "t2": 1.0},
        "summary": "all green",
    }

    fail_prog = """
import json, os, sys
from pathlib import Path
fb = {"failing_tests": ["test_edge"], "case_scores": {"test_edge": 0.0}, "trace": "AssertionError"}
Path(os.environ["SWARM_FEEDBACK"]).write_text(json.dumps(fb))
sys.exit(2)
"""
    fail_res = await LocalBackend(1).execute(_make_spec(tmp_path, fail_prog), _make_attempt(2))
    assert fail_res.status == "failed"
    assert fail_res.failure_class == "command_exit"
    assert fail_res.feedback["failing_tests"] == ["test_edge"]
    assert fail_res.feedback["trace"] == "AssertionError"


@pytest.mark.parametrize(
    "raw_payload",
    [
        "not-json{{{",
        "[1, 2, 3]",
        '{"score": NaN}',
        json.dumps({"blob": "x" * (70 * 1024)}),
    ],
)
async def test_local_backend_malformed_or_oversized_feedback_is_non_fatal(
    tmp_path: Path, raw_payload: str
) -> None:
    prog = (
        "import json, os; from pathlib import Path; "
        "Path(os.environ['SWARM_METRICS']).write_text(json.dumps({'score': 2.0})); "
        f"Path(os.environ['SWARM_FEEDBACK']).write_text({raw_payload!r})"
    )
    res = await LocalBackend(1).execute(_make_spec(tmp_path, prog), _make_attempt(1))
    assert res.status == "ok"
    assert res.metrics == {"score": 2.0}
    assert "_feedback_error" in res.feedback


async def test_warm_backend_captures_feedback_on_ok_and_failed_and_caps_size(
    tmp_path: Path,
) -> None:
    program = """
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    x = req["trial"]["candidate"]["params"]["x"]
    if x == 1:
        resp = {
            "attempt_id": req["attempt_id"],
            "status": "ok",
            "metrics": {"score": 3.0},
            "feedback": {"case_scores": {"c1": 1.0, "c2": 0.5}, "summary": "warm ok"},
        }
    elif x == 2:
        resp = {
            "attempt_id": req["attempt_id"],
            "status": "failed",
            "error": "unit test failed",
            "feedback": {"failing_tests": ["c2"], "summary": "warm fail trace"},
        }
    else:
        resp = {
            "attempt_id": req["attempt_id"],
            "status": "ok",
            "metrics": {"score": 4.0},
            "feedback": {"huge": "y" * (70 * 1024)},
        }
    print(json.dumps(resp), flush=True)
"""
    spec = _make_spec(tmp_path, program, unbuffered=True)
    async with WarmBackend(1) as backend:
        r_ok = await backend.execute(spec, _make_attempt(1, "ok-1"))
        r_fail = await backend.execute(spec, _make_attempt(2, "fail-2"))
        r_huge = await backend.execute(spec, _make_attempt(3, "huge-3"))
    assert r_ok.status == "ok"
    assert r_ok.feedback == {"case_scores": {"c1": 1.0, "c2": 0.5}, "summary": "warm ok"}
    assert r_fail.status == "failed"
    assert r_fail.failure_class == "command_exit"
    assert r_fail.feedback == {"failing_tests": ["c2"], "summary": "warm fail trace"}
    assert r_huge.status == "ok"
    assert r_huge.metrics == {"score": 4.0}
    assert "_feedback_error" in r_huge.feedback


def test_sqlite_store_roundtrips_feedback_and_reads_legacy_rows(tmp_path: Path) -> None:
    db = tmp_path / "legacy.sqlite"
    store = SQLiteStore(db)
    store.create_campaign(store_spec())
    store.submit(store_trial(1))
    store.submit(store_trial(2))

    att1 = store.claim("test", "w1")
    assert att1 is not None
    assert store.report(
        Result(
            attempt=att1,
            status="ok",
            metrics={"loss": 0.2},
            feedback={"case_scores": {"a": 1.0}, "summary": "persisted"},
        )
    )

    att2 = store.claim("test", "w1")
    assert att2 is not None
    assert store.report(Result(attempt=att2, status="ok", metrics={"loss": 0.4}))
    # Simulate an older SQLite observation JSON row that predates the feedback field.
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT observation FROM swarm_attempts WHERE attempt_id=?", (att2.attempt_id,)
        ).fetchone()
        assert row is not None
        legacy_obs = json.loads(row[0])
        legacy_obs.pop("feedback", None)
        conn.execute(
            "UPDATE swarm_attempts SET observation=? WHERE attempt_id=?",
            (json.dumps(legacy_obs), att2.attempt_id),
        )
        conn.commit()

    res1, res2 = store.results("test")
    assert res1.feedback == {"case_scores": {"a": 1.0}, "summary": "persisted"}
    assert res2.feedback == {}


def test_http_worker_observation_accepts_and_validates_feedback(tmp_path: Path) -> None:
    db = tmp_path / "http_feedback.sqlite"
    store = SQLiteStore(db)
    store.create_campaign(store_spec())
    store.submit(store_trial(1))
    with worker_http(db) as http:
        claim = (
            http.post(
                "/v1/worker/claim?campaign_id=test&worker_id=worker-1",
                headers=bearer("test-worker-token"),
            )
            .raise_for_status()
            .json()
        )
        scope = "/v1/worker/" + claim["attempt"]["attempt_id"]
        token = bearer(claim["token"])
        # Oversized feedback rejected with 422.
        oversized = {
            "status": "ok",
            "metrics": {"loss": 0.3},
            "feedback": {"big": "z" * (70 * 1024)},
        }
        assert http.post(scope + "/report", json=oversized, headers=token).status_code == 422

        valid = {
            "status": "ok",
            "metrics": {"loss": 0.3},
            "feedback": {"case_scores": {"k1": 1.0}, "summary": "http ok"},
        }
        assert http.post(scope + "/report", json=valid, headers=token).json() is True
        # Idempotent replay succeeds with False.
        assert http.post(scope + "/report", json=valid, headers=token).json() is False

    (stored,) = store.results("test")
    assert stored.feedback == {"case_scores": {"k1": 1.0}, "summary": "http ok"}


async def test_code_opt_emits_structured_feedback_on_local_and_warm() -> None:
    import difflib

    target_source = (REPO_ROOT / "benchmarks/code_opt_target.py").read_text(encoding="utf-8")
    fixed_source = target_source.replace(GEN1_BEFORE, GEN1_AFTER, 1)
    fixed_diff = "".join(
        difflib.unified_diff(
            target_source.splitlines(keepends=True),
            fixed_source.splitlines(keepends=True),
            fromfile="a/benchmarks/code_opt_target.py",
            tofile="b/benchmarks/code_opt_target.py",
        )
    )
    bad_diff = (
        "--- a/benchmarks/code_opt_target.py\n"
        "+++ b/benchmarks/code_opt_target.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-nonexistent line\n"
        "+replacement\n"
    )

    def _code_opt_spec(warm: bool) -> CampaignSpec:
        cmd = (
            (sys.executable, "-m", "benchmarks.code_opt", "--warm")
            if warm
            else (sys.executable, "-m", "benchmarks.code_opt")
        )
        return CampaignSpec(
            campaign_id="code-opt-fb",
            evaluation_mode="smoke",
            metric="score",
            direction="maximize",
            task_dir=str(REPO_ROOT),
            command=cmd,
            max_trials=3,
            max_workers=1,
            max_attempts=1,
            seed=11,
        )

    def _code_opt_attempt(spec: CampaignSpec, cid: str, diff: str | None = None) -> Attempt:
        trial = Trial(
            trial_id=f"t-{cid}",
            campaign_id=spec.campaign_id,
            candidate=Candidate(candidate_id=cid, diff=diff),
            seed=spec.seed,
            fidelity=spec.fidelity,
        )
        return Attempt(attempt_id=f"a-{cid}", trial=trial, worker_id="w1", number=1, started_at=0.0)

    for warm in (False, True):
        spec = _code_opt_spec(warm)
        if warm:
            async with WarmBackend(1) as backend:
                base_res = await backend.execute(spec, _code_opt_attempt(spec, "base"))
                fix_res = await backend.execute(spec, _code_opt_attempt(spec, "fix", fixed_diff))
                bad_res = await backend.execute(spec, _code_opt_attempt(spec, "bad", bad_diff))
        else:
            local = LocalBackend(1)
            base_res = await local.execute(spec, _code_opt_attempt(spec, "base"))
            fix_res = await local.execute(spec, _code_opt_attempt(spec, "fix", fixed_diff))
            bad_res = await local.execute(spec, _code_opt_attempt(spec, "bad", bad_diff))

        assert base_res.status == "ok"
        assert len(base_res.feedback["case_scores"]) == 8
        assert len(base_res.feedback["failing_tests"]) == 4
        assert base_res.feedback["elapsed_ms"] > 0
        assert "Passed 4/8" in base_res.feedback["summary"]

        assert fix_res.status == "ok"
        assert fix_res.feedback["failing_tests"] == []
        assert all(v == 1.0 for v in fix_res.feedback["case_scores"].values())
        assert "Passed 8/8" in fix_res.feedback["summary"]

        assert bad_res.status == "failed"
        assert bad_res.feedback["summary"]
        assert bad_res.feedback["case_scores"] == {}


@pytest.mark.parametrize("minimize", [True, False])
def test_clade_metaproductivity_favors_evolvable_parent_over_dead_end(minimize: bool) -> None:
    # Orient scores so prolific (worse own score) produces strong descendants,
    # while dead_end has a better own score but zero descendants.
    if minimize:
        records = [
            ArchiveRecord("prolific", score=4.0),
            ArchiveRecord("dead_end", score=2.0),
            ArchiveRecord("child_1", score=0.5, parents=("prolific",)),
            ArchiveRecord("child_2", score=0.8, parents=("prolific",)),
            ArchiveRecord("lucky", score=4.0),
            ArchiveRecord("lucky_hit", score=0.5, parents=("lucky",)),
            ArchiveRecord("lucky_bad1", score=5.0, parents=("lucky",)),
            ArchiveRecord("lucky_bad2", score=5.2, parents=("lucky",)),
            ArchiveRecord("lucky_bad3", score=5.5, parents=("lucky",)),
        ]
    else:
        records = [
            ArchiveRecord("prolific", score=0.60),
            ArchiveRecord("dead_end", score=0.80),
            ArchiveRecord("child_1", score=0.95, parents=("prolific",)),
            ArchiveRecord("child_2", score=0.92, parents=("prolific",)),
            ArchiveRecord("lucky", score=0.60),
            ArchiveRecord("lucky_hit", score=0.95, parents=("lucky",)),
            ArchiveRecord("lucky_bad1", score=0.40, parents=("lucky",)),
            ArchiveRecord("lucky_bad2", score=0.35, parents=("lucky",)),
            ArchiveRecord("lucky_bad3", score=0.30, parents=("lucky",)),
        ]

    cmp_scores = clade_metaproductivity(records, minimize=minimize, decay=0.7)
    stats = clade_statistics(records, minimize=minimize, decay=0.7)

    assert cmp_scores["prolific"] > cmp_scores["dead_end"]
    assert cmp_scores["prolific"] > cmp_scores["lucky"]
    assert stats["prolific"].descendant_count == 2
    assert stats["prolific"].improvement_rate == pytest.approx(1.0)
    assert stats["lucky"].improvement_rate == pytest.approx(0.25)
    assert stats["dead_end"].descendant_count == 0
    assert all(0.0 <= val <= 1.0 for val in cmp_scores.values())

    # decay=0 disables descendant contribution so own score dominates.
    no_decay = clade_metaproductivity(records, minimize=minimize, decay=0.0)
    assert no_decay["dead_end"] > no_decay["prolific"]


def test_clade_metaproductivity_handles_dag_depth_and_cycles() -> None:
    records = [
        {"candidate_id": "root", "score": 0.2, "parents": ("cycle_leaf",)},
        {"candidate_id": "mid", "score": 0.4, "parents": ("root",)},
        {"candidate_id": "cycle_leaf", "score": 1.0, "parents": ("mid",)},
    ]
    cmp_scores = clade_metaproductivity(records, minimize=False, decay=0.7)
    # mid is depth-1 parent of cycle_leaf (1.0), root is depth-2 ancestor.
    assert cmp_scores["cycle_leaf"] > cmp_scores["mid"] > cmp_scores["root"] > 0.0


def test_pareto_parents_and_complementary_pair_preserve_specialists() -> None:
    # Scalar mean would rank generalist_hi (0.60) and generalist_mid (0.55) above
    # specialists A (0.50) and B (0.50), discarding the complementary pair!
    spec_a = ArchiveRecord(
        "spec_a",
        score=0.50,
        feedback={"case_scores": {f"c{i}": (1.0 if i < 4 else 0.0) for i in range(8)}},
    )
    spec_b = ArchiveRecord(
        "spec_b",
        score=0.50,
        feedback={"case_scores": {f"c{i}": (0.0 if i < 4 else 1.0) for i in range(8)}},
    )
    generalist_hi = ArchiveRecord(
        "generalist_hi",
        score=0.60,
        feedback={"case_scores": {f"c{i}": 0.60 for i in range(8)}},
    )
    generalist_mid = ArchiveRecord(
        "generalist_mid",
        score=0.55,
        feedback={"case_scores": {f"c{i}": 0.55 for i in range(8)}},
    )
    dominated_weak = ArchiveRecord(
        "dominated_weak",
        score=0.25,
        feedback={"case_scores": {f"c{i}": (0.5 if i < 4 else 0.0) for i in range(8)}},
    )
    pool = [generalist_hi, generalist_mid, dominated_weak, spec_a, spec_b]

    top2 = pareto_parents(pool, 2, minimize=False)
    assert set(top2) == {"spec_a", "spec_b"}

    top3 = pareto_parents(pool, 3, minimize=False)
    assert set(top3) == {"spec_a", "spec_b", "generalist_hi"}
    assert "dominated_weak" not in top3

    pair = complementary_pair(pool)
    assert pair is not None
    assert set(pair) == {"spec_a", "spec_b"}

    # Dominated pool with zero complementary gain returns None.
    dominated_only = [
        ArchiveRecord("all_win", score=1.0, feedback={"case_scores": {"c0": 1.0, "c1": 1.0}}),
        ArchiveRecord("partial", score=0.5, feedback={"case_scores": {"c0": 1.0, "c1": 0.0}}),
    ]
    assert complementary_pair(dominated_only) is None


def test_pareto_parents_multi_metric_objectives_honor_direction() -> None:
    records = [
        ArchiveRecord("fast_lossy", score=2.0, metrics={"loss": 2.0, "elapsed_ms": 5.0}),
        ArchiveRecord("balanced", score=1.0, metrics={"loss": 1.0, "elapsed_ms": 10.0}),
        ArchiveRecord("accurate_slow", score=0.5, metrics={"loss": 0.5, "elapsed_ms": 20.0}),
        ArchiveRecord("dominated", score=1.5, metrics={"loss": 1.5, "elapsed_ms": 15.0}),
    ]
    front = pareto_parents(records, 3, minimize=True, metrics=("loss", "elapsed_ms"))
    assert set(front) == {"fast_lossy", "balanced", "accurate_slow"}
    assert "dominated" not in front
    # Boundary extremes picked first when selecting 2 from the 3-point front.
    extremes = pareto_parents(records, 2, minimize=True, metrics=("loss", "elapsed_ms"))
    assert set(extremes) == {"fast_lossy", "accurate_slow"}


def test_map_elites_grid_binning_replacement_coverage_and_ring_migration() -> None:
    grid = MapElitesGrid(
        ("elapsed_ms", "diff_lines"),
        bins_per_axis=5,
        minimize=False,
        num_islands=3,
    )
    assert grid.coverage() == 0.0

    # Populate island 0 across opposite corners to establish adaptive bounds.
    assert grid.add("fast_small", 1.0, {"elapsed_ms": 10.0, "diff_lines": 5.0}, island=0)
    assert grid.add("slow_large", 2.0, {"elapsed_ms": 50.0, "diff_lines": 45.0}, island=0)
    assert grid.coverage(island=0) == pytest.approx(2 / 25)

    # Weaker candidate in same cell is rejected; stronger candidate replaces elite.
    assert not grid.add("fast_small_weak", 0.5, {"elapsed_ms": 10.0, "diff_lines": 5.0}, island=0)
    assert grid.add("fast_small_strong", 3.5, {"elapsed_ms": 10.0, "diff_lines": 5.0}, island=0)
    island0_ids = [e.candidate_id for e in grid.elites(island=0)]
    assert island0_ids == ["fast_small_strong", "slow_large"]

    # Populate island 2 in a third distinct cell; leave island 1 empty.
    assert grid.add("mid_mid", 2.5, {"elapsed_ms": 30.0, "diff_lines": 25.0}, island=2)
    assert grid.coverage(island=1) == 0.0
    assert grid.coverage() == pytest.approx(3 / 25)

    # Synchronous ring migration: island 0 -> 1, island 2 -> 0 (no chain-hop 0 -> 2 in 1 call).
    moved = grid.migrate(count=1)
    assert moved == 2
    assert [e.candidate_id for e in grid.elites(island=1)] == ["fast_small_strong"]
    assert "mid_mid" in [e.candidate_id for e in grid.elites(island=0)]
    assert [e.candidate_id for e in grid.elites(island=2)] == ["mid_mid"]

    # Deterministic sampling from elites.
    sample_a = grid.sample_parents(2, random.Random(42))
    sample_b = grid.sample_parents(2, random.Random(42))
    assert sample_a == sample_b
    assert len(sample_a) == 2 and len(set(sample_a)) == 2

    # Second migration propagates island 1 -> 2.
    assert grid.migrate(count=1) >= 1
    assert "fast_small_strong" in [e.candidate_id for e in grid.elites(island=2)]


def test_island_parents_blends_cmp_weight_with_quality_and_novelty() -> None:
    dead_end = Parent("dead_end", "alpha", score=0.80, features=frozenset({"f1"}))
    prolific = Parent("prolific", "alpha", score=0.60, features=frozenset({"f1"}))
    other = Parent("other", "beta", score=0.50, features=frozenset({"f2"}))
    pool = [dead_end, prolific, other]

    # Backwards-compatible default (cmp_weight=0) picks dead_end for family alpha.
    baseline = island_parents(pool, 2, minimize=False, per_family=1, novelty_weight=0.0)
    assert baseline == [dead_end, other]

    # With cmp_weight > 0 and higher CMP for prolific, prolific overtakes dead_end.
    clade_scores = {"dead_end": 0.45, "prolific": 0.95, "other": 0.30}
    upgraded = island_parents(
        pool,
        2,
        minimize=False,
        per_family=1,
        novelty_weight=0.1,
        clade_scores=clade_scores,
        cmp_weight=0.6,
    )
    assert upgraded == [prolific, other]

    with pytest.raises(ValueError, match="invalid parent selection limits"):
        island_parents(pool, 1, novelty_weight=0.6, cmp_weight=0.5)
    with pytest.raises(ValueError, match="clade scores must be finite"):
        island_parents(pool, 1, clade_scores={"dead_end": math.nan}, cmp_weight=0.5)


def test_records_from_results_converts_swarm_results() -> None:
    att1 = _make_attempt(1, "root")
    att2 = Attempt(
        attempt_id="att-child-1",
        trial=Trial(
            trial_id="t-child",
            campaign_id="feedback-test",
            candidate=Candidate(candidate_id="child", parents=("root",)),
            seed=11,
            fidelity=1.0,
        ),
        worker_id="w1",
        number=1,
        started_at=0.0,
    )
    results = [
        Result(
            attempt=att1,
            status="ok",
            metrics={"score": 0.5},
            feedback={"case_scores": {"c1": 1.0, "c2": 0.0}},
        ),
        Result(
            attempt=att2,
            status="ok",
            metrics={"score": 0.9},
            feedback={"case_scores": {"c1": 0.0, "c2": 1.0}},
        ),
        Result(attempt=att2, status="failed", error="boom"),
    ]
    records = records_from_results(results, "score", minimize=False)
    assert [r.candidate_id for r in records] == ["root", "child"]
    assert records[1].parents == ("root",)
    assert complementary_pair(records) == ("child", "root")
