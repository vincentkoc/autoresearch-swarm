"""End-to-end tests for the patchable code-optimization benchmark."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from research_swarm.swarm.backends.local import LocalBackend
from research_swarm.swarm.backends.warm import WarmBackend
from research_swarm.swarm.command import run_campaign
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.loop import SwarmLoop
from research_swarm.swarm.operators.llm import CodeDiff
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop
from tests.paths import REPO_ROOT

GEN1_BEFORE = """        elif event["ts"] > kept[matched_index]["ts"]:
            kept[matched_index] = event
    kept.sort(key=lambda item: item["id"])
    return kept


def query_group_totals(
    events: list[dict[str, Any]],
    queries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    \"\"\"Evaluate aggregate count and sum queries over deduplicated events.

    Each query has keys group, required_tag (str | None), and min_value (float).
    Matching events belong to group, satisfy value >= min_value, and when
    required_tag is non-empty after stripping whitespace contain that tag
    case-insensitively after stripping whitespace.
    \"\"\"
    unique_events = deduplicate_events(events)
    results: list[dict[str, Any]] = []
    for query in queries:
        group = query["group"]
        required_tag = query.get("required_tag")
        min_value = float(query["min_value"])
        count = 0
        total = 0.0
        for event in unique_events:
            if event["group"] != group:
                continue
            if float(event["value"]) > min_value:
                if required_tag and required_tag not in event["tags"]:
                    continue
                count += 1
                total += float(event["value"])"""

GEN1_AFTER = """        elif event["ts"] >= kept[matched_index]["ts"]:
            kept[matched_index] = event
    kept.sort(key=lambda item: item["id"])
    return kept


def query_group_totals(
    events: list[dict[str, Any]],
    queries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    \"\"\"Evaluate aggregate count and sum queries over deduplicated events.

    Each query has keys group, required_tag (str | None), and min_value (float).
    Matching events belong to group, satisfy value >= min_value, and when
    required_tag is non-empty after stripping whitespace contain that tag
    case-insensitively after stripping whitespace.
    \"\"\"
    unique_events = deduplicate_events(events)
    results: list[dict[str, Any]] = []
    for query in queries:
        group = query["group"]
        required_tag = query.get("required_tag")
        min_value = float(query["min_value"])
        count = 0
        total = 0.0
        tag_filter = required_tag.strip().lower() if required_tag else ""
        for event in unique_events:
            if event["group"] != group:
                continue
            if float(event["value"]) >= min_value:
                if tag_filter and tag_filter not in {t.strip().lower() for t in event["tags"]}:
                    continue
                count += 1
                total += float(event["value"])"""

GEN2_BEFORE = """    kept: list[dict[str, Any]] = []
    for event in events:
        event_id = event["id"]
        matched_index = -1
        for idx, existing in enumerate(kept):
            if existing["id"] == event_id:
                matched_index = idx
                break
        if matched_index == -1:
            kept.append(event)
        elif event["ts"] >= kept[matched_index]["ts"]:
            kept[matched_index] = event
    kept.sort(key=lambda item: item["id"])
    return kept


def query_group_totals(
    events: list[dict[str, Any]],
    queries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    \"\"\"Evaluate aggregate count and sum queries over deduplicated events.

    Each query has keys group, required_tag (str | None), and min_value (float).
    Matching events belong to group, satisfy value >= min_value, and when
    required_tag is non-empty after stripping whitespace contain that tag
    case-insensitively after stripping whitespace.
    \"\"\"
    unique_events = deduplicate_events(events)
    results: list[dict[str, Any]] = []
    for query in queries:
        group = query["group"]
        required_tag = query.get("required_tag")
        min_value = float(query["min_value"])
        count = 0
        total = 0.0
        tag_filter = required_tag.strip().lower() if required_tag else ""
        for event in unique_events:
            if event["group"] != group:
                continue
            if float(event["value"]) >= min_value:
                if tag_filter and tag_filter not in {t.strip().lower() for t in event["tags"]}:
                    continue
                count += 1
                total += float(event["value"])
        results.append({"group": group, "count": count, "total": round(total, 6)})
    return results"""

GEN2_AFTER = """    latest: dict[str, dict[str, Any]] = {}
    for event in events:
        event_id = event["id"]
        existing = latest.get(event_id)
        if existing is None or event["ts"] >= existing["ts"]:
            latest[event_id] = event
    return [latest[key] for key in sorted(latest)]


def query_group_totals(
    events: list[dict[str, Any]],
    queries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    \"\"\"Evaluate aggregate count and sum queries over deduplicated events.

    Each query has keys group, required_tag (str | None), and min_value (float).
    Matching events belong to group, satisfy value >= min_value, and when
    required_tag is non-empty after stripping whitespace contain that tag
    case-insensitively after stripping whitespace.
    \"\"\"
    unique_events = deduplicate_events(events)
    by_group: dict[str, list[float]] = {}
    by_group_tag: dict[tuple[str, str], list[float]] = {}
    for event in unique_events:
        group = event["group"]
        value = float(event["value"])
        by_group.setdefault(group, []).append(value)
        for tag in {t.strip().lower() for t in event["tags"]}:
            if tag:
                by_group_tag.setdefault((group, tag), []).append(value)
    results: list[dict[str, Any]] = []
    for query in queries:
        group = query["group"]
        required_tag = query.get("required_tag")
        min_value = float(query["min_value"])
        tag_filter = required_tag.strip().lower() if required_tag else ""
        bucket = (
            by_group_tag.get((group, tag_filter), ()) if tag_filter else by_group.get(group, ())
        )
        count = 0
        total = 0.0
        for value in bucket:
            if value >= min_value:
                count += 1
                total += value
        results.append({"group": group, "count": count, "total": round(total, 6)})
    return results"""


def _spec(*, command: tuple[str, ...], max_trials: int = 3, max_workers: int = 1) -> CampaignSpec:
    return CampaignSpec(
        campaign_id="code-opt-test",
        evaluation_mode="smoke",
        metric="score",
        direction="maximize",
        task_dir=str(REPO_ROOT),
        command=command,
        max_trials=max_trials,
        max_workers=max_workers,
        max_attempts=1,
        seed=11,
    )


def _attempt(spec: CampaignSpec, candidate: Candidate, number: int = 1) -> Attempt:
    trial = Trial(
        trial_id=f"{spec.campaign_id}-{candidate.candidate_id}",
        campaign_id=spec.campaign_id,
        candidate=candidate,
        seed=spec.seed,
        fidelity=spec.fidelity,
    )
    return Attempt(
        attempt_id=f"{trial.trial_id}-{number}",
        trial=trial,
        worker_id="worker-test",
        number=number,
        started_at=0.0,
    )


async def test_baseline_runs_on_local_and_warm_backends() -> None:
    baseline = Candidate(candidate_id="baseline")
    local_spec = _spec(command=(sys.executable, "-m", "benchmarks.code_opt"))
    local_result = await LocalBackend(1).execute(local_spec, _attempt(local_spec, baseline))
    assert local_result.status == "ok", local_result.error
    assert local_result.metrics["pass_rate"] == 0.5
    assert local_result.metrics["score"] == 0.5
    assert local_result.metrics["elapsed_ms"] > 0

    warm_spec = _spec(command=(sys.executable, "-m", "benchmarks.code_opt", "--warm"))
    async with WarmBackend(1) as warm:
        warm_result = await warm.execute(warm_spec, _attempt(warm_spec, baseline))
    assert warm_result.status == "ok", warm_result.error
    assert warm_result.metrics["pass_rate"] == 0.5
    assert warm_result.metrics["score"] == 0.5
    assert warm_result.metrics["elapsed_ms"] > 0


class _CumulativeCodeDiffProposer:
    """Seed baseline, then iteratively evolve the incumbent via CodeDiff."""

    def __init__(self, operator: CodeDiff) -> None:
        self._operator = operator
        self._seeded = False
        self._generations = 0

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        if k <= 0:
            return ()
        if not self._seeded:
            self._seeded = True
            return (Candidate(candidate_id="baseline"),)
        if self._generations >= 2:
            return ()
        ok_results = [r for r in archive if r.status == "ok" and spec.metric in r.metrics]
        if not ok_results:
            return ()
        best = max(ok_results, key=lambda r: r.metrics[spec.metric])
        self._generations += 1
        return await self._operator.propose(spec, [best.attempt.trial.candidate], 1)

    def tell(self, result: Result) -> None:
        self._operator.tell(result)


async def test_cumulative_two_generation_code_diff_hill_climb(tmp_path: Path) -> None:
    seen_prompts: list[dict[str, Any]] = []

    async def scripted_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        del schema, seed
        payload = json.loads(prompt)
        seen_prompts.append(payload)
        if len(seen_prompts) == 1:
            # Gen 1 sees unpatched baseline and fixes the 3 correctness bugs.
            assert payload["source"]["previous_diff"] is None
            return json.dumps(
                {
                    "before": GEN1_BEFORE,
                    "after": GEN1_AFTER,
                    "rationale": "Fix tie-break, inclusive min_value, and tag normalization.",
                }
            )
        # Gen 2 sees Gen 1 patched source and previous_diff, then eliminates quadratic scans.
        assert payload["source"]["previous_diff"] is not None
        assert "tag_filter = required_tag.strip().lower()" in payload["source"]["current_file"]
        return json.dumps(
            {
                "before": GEN2_BEFORE,
                "after": GEN2_AFTER,
                "rationale": "Use dict dedup and group/tag inverted index to remove O(N^2) loops.",
            }
        )

    operator = CodeDiff(
        scripted_generate,
        "Fix correctness bugs and optimize query throughput.",
        path="benchmarks/code_opt_target.py",
        repo_dir=REPO_ROOT,
    )
    spec = _spec(
        command=(sys.executable, "-m", "benchmarks.code_opt", "--warm"),
        max_trials=3,
        max_workers=1,
    )
    store = SQLiteStore(tmp_path / "swarm.sqlite")
    async with WarmBackend(1) as backend:
        worker = WorkerLoop(store, backend, "warm-1")
        loop = SwarmLoop(
            spec,
            store,
            backend,
            worker,
            proposer=_CumulativeCodeDiffProposer(operator),
        )
        summary = await loop.run()

    assert summary.trials == 3
    assert summary.failed == 0
    assert summary.selected is not None
    results = store.results(spec.campaign_id)
    assert len(results) == 3
    gen0, gen1, gen2 = results
    assert gen0.status == gen1.status == gen2.status == "ok"
    assert gen0.metrics["pass_rate"] == 0.5
    assert gen1.metrics["pass_rate"] == 1.0
    assert gen2.metrics["pass_rate"] == 1.0
    assert gen1.metrics["score"] > gen0.metrics["score"]
    assert gen2.metrics["score"] > gen1.metrics["score"]
    assert gen2.metrics["elapsed_ms"] < gen1.metrics["elapsed_ms"]
    assert gen1.attempt.trial.candidate.parents == ("baseline",)
    assert gen2.attempt.trial.candidate.parents == (gen1.attempt.trial.candidate.candidate_id,)
    assert summary.selected.result.attempt.trial.candidate.candidate_id == (
        gen2.attempt.trial.candidate.candidate_id
    )


async def test_invalid_diff_fails_as_data_without_crashing_loop(tmp_path: Path) -> None:
    bad_diff = (
        "--- a/benchmarks/code_opt_target.py\n"
        "+++ b/benchmarks/code_opt_target.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-this line does not exist\n"
        "+replacement\n"
    )
    syntax_error_diff = (
        "--- a/benchmarks/code_opt_target.py\n"
        "+++ b/benchmarks/code_opt_target.py\n"
        "@@ -23,3 +23,3 @@\n"
        " def deduplicate_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:\n"
        '-    """Keep the latest event per id (highest ts; later index wins ties).\n'
        "+    def broken( :::\n"
    )
    candidates = (
        Candidate(candidate_id="bad-context", diff=bad_diff),
        Candidate(candidate_id="bad-syntax", diff=syntax_error_diff),
        Candidate(candidate_id="baseline"),
    )
    for use_warm in (False, True):
        command = (
            (sys.executable, "-m", "benchmarks.code_opt", "--warm")
            if use_warm
            else (sys.executable, "-m", "benchmarks.code_opt")
        )
        spec = CampaignSpec(
            campaign_id=f"invalid-diff-{'warm' if use_warm else 'local'}",
            evaluation_mode="smoke",
            metric="score",
            direction="maximize",
            task_dir=str(REPO_ROOT),
            command=command,
            candidates=candidates,
            max_trials=3,
            max_workers=1,
            max_attempts=1,
            seed=11,
        )
        store = SQLiteStore(tmp_path / f"invalid-{'warm' if use_warm else 'local'}.sqlite")
        if use_warm:
            async with WarmBackend(1) as backend:
                worker = WorkerLoop(store, backend, "w-warm")
                summary = await SwarmLoop(spec, store, backend, worker).run()
        else:
            backend_local = LocalBackend(1)
            worker = WorkerLoop(store, backend_local, "w-local")
            summary = await SwarmLoop(spec, store, backend_local, worker).run()

        assert summary.trials == 3
        assert summary.failed == 2
        assert summary.selected is not None
        assert summary.selected.result.attempt.trial.candidate.candidate_id == "baseline"
        failed_results = [r for r in store.results(spec.campaign_id) if r.status == "failed"]
        assert len(failed_results) == 2
        assert all(r.failure_class == "command_exit" and r.error for r in failed_results)


def test_code_opt_yaml_campaign_runs_end_to_end(tmp_path: Path) -> None:
    report, code = run_campaign(
        REPO_ROOT / "benchmarks/code_opt.yaml", tmp_path / "code_opt.sqlite"
    )
    assert code == 0
    assert report["trials"] == 3
    assert report["failed"] == 0
    selected = report["selected"]
    assert selected is not None
    winner = selected["result"]["attempt"]["trial"]["candidate"]["candidate_id"]
    assert winner == "indexed-query"
    assert selected["result"]["metrics"]["pass_rate"] == 1.0
    assert selected["score"] > 2.5
