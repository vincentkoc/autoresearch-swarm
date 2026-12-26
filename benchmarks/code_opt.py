"""Swarm worker entry point for the patchable code-optimization benchmark.

Supports both one-shot execution (reading SWARM_TRIAL and writing
SWARM_METRICS for LocalBackend) and persistent JSONL stdin/stdout
execution (--warm or SWARM_WARM_WORKER=1 for WarmBackend).
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import math
import os
import random
import statistics
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

from research_swarm.swarm.diff import apply_unified_diff as _apply_unified_diff

TARGET_REL_PATH = "benchmarks/code_opt_target.py"
TARGET_SHORT_PATH = "code_opt_target.py"
TARGET_FILE = Path(__file__).with_name("code_opt_target.py")


def _select_diff_key(diff_text: str) -> str:
    for line in diff_text.splitlines():
        if line.startswith("--- "):
            raw = line[4:].strip().split("\t", 1)[0]
            if raw.startswith("a/"):
                raw = raw[2:]
            if raw == TARGET_SHORT_PATH:
                return TARGET_SHORT_PATH
            break
    return TARGET_REL_PATH


def apply_candidate_diff(base_source: str, diff_text: str | None) -> str:
    """Apply an optional unified diff to the target module source."""
    if not diff_text:
        return base_source
    key = _select_diff_key(diff_text)
    patched = _apply_unified_diff({key: base_source}, diff_text)
    return patched[key]


def load_candidate_module(source: str) -> ModuleType:
    """Compile and import candidate source in an isolated temporary directory."""
    compile(source, TARGET_REL_PATH, "exec", dont_inherit=True)
    module_name = f"_code_opt_candidate_{uuid.uuid4().hex}"
    with tempfile.TemporaryDirectory(prefix="code-opt-") as temp_dir:
        module_path = Path(temp_dir) / "code_opt_target.py"
        module_path.write_text(source, encoding="utf-8")
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not build module spec for candidate source")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    for required_fn in ("deduplicate_events", "query_group_totals"):
        if not callable(getattr(module, required_fn, None)):
            raise AttributeError(f"Candidate module must define callable {required_fn!r}")
    return module


def _run_correctness_suite(
    module: ModuleType,
) -> tuple[int, int, dict[str, float], list[str]]:
    dedup: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] = module.deduplicate_events
    query_totals: Callable[[list[dict[str, Any]], list[dict[str, Any]]], list[dict[str, Any]]] = (
        module.query_group_totals
    )

    def test_basic_aggregation() -> bool:
        events = [
            {"id": "e1", "ts": 10, "group": "billing", "tags": ["fast"], "value": 12.5},
            {"id": "e2", "ts": 11, "group": "billing", "tags": ["slow"], "value": 7.5},
            {"id": "e3", "ts": 12, "group": "search", "tags": ["fast"], "value": 100.0},
        ]
        got = query_totals(events, [{"group": "billing", "required_tag": None, "min_value": 5.0}])
        return got == [{"group": "billing", "count": 2, "total": 20.0}]

    def test_dedup_latest_timestamp() -> bool:
        events = [
            {"id": "b", "ts": 5, "group": "g1", "tags": ["x"], "value": 1.0},
            {"id": "a", "ts": 2, "group": "g1", "tags": ["x"], "value": 3.0},
            {"id": "b", "ts": 9, "group": "g1", "tags": ["x"], "value": 4.5},
            {"id": "a", "ts": 1, "group": "g1", "tags": ["x"], "value": 99.0},
        ]
        got = dedup(events)
        return [item["id"] for item in got] == ["a", "b"] and [item["value"] for item in got] == [
            3.0,
            4.5,
        ]

    def test_dedup_equal_timestamp_later_wins() -> bool:
        events = [
            {"id": "e1", "ts": 10, "group": "g1", "tags": ["ok"], "value": 1.0},
            {"id": "e1", "ts": 10, "group": "g1", "tags": ["ok"], "value": 9.5},
        ]
        got = dedup(events)
        return len(got) == 1 and got[0]["value"] == 9.5

    def test_min_value_inclusive() -> bool:
        events = [
            {"id": "e1", "ts": 1, "group": "g1", "tags": ["ok"], "value": 10.0},
            {"id": "e2", "ts": 2, "group": "g1", "tags": ["ok"], "value": 9.99},
            {"id": "e3", "ts": 3, "group": "g1", "tags": ["ok"], "value": 15.0},
        ]
        got = query_totals(events, [{"group": "g1", "required_tag": None, "min_value": 10.0}])
        return got == [{"group": "g1", "count": 2, "total": 25.0}]

    def test_tag_normalization_case_and_whitespace() -> bool:
        events = [
            {"id": "e1", "ts": 1, "group": "ops", "tags": ["  Urgent ", "eu"], "value": 8.0},
            {"id": "e2", "ts": 2, "group": "ops", "tags": ["URGENT"], "value": 4.0},
            {"id": "e3", "ts": 3, "group": "ops", "tags": ["routine"], "value": 50.0},
        ]
        got = query_totals(
            events,
            [{"group": "ops", "required_tag": " urgent  ", "min_value": 0.0}],
        )
        return got == [{"group": "ops", "count": 2, "total": 12.0}]

    def test_blank_required_tag_matches_all() -> bool:
        events = [
            {"id": "e1", "ts": 1, "group": "ops", "tags": ["a"], "value": 5.0},
            {"id": "e2", "ts": 2, "group": "ops", "tags": [], "value": 6.0},
        ]
        got = query_totals(
            events,
            [
                {"group": "ops", "required_tag": "", "min_value": 0.0},
                {"group": "ops", "required_tag": "   ", "min_value": 0.0},
            ],
        )
        return got == [
            {"group": "ops", "count": 2, "total": 11.0},
            {"group": "ops", "count": 2, "total": 11.0},
        ]

    def test_missing_group_returns_zero() -> bool:
        events = [{"id": "e1", "ts": 1, "group": "ops", "tags": ["a"], "value": 5.0}]
        got = query_totals(events, [{"group": "none", "required_tag": "a", "min_value": 0.0}])
        return got == [{"group": "none", "count": 0, "total": 0.0}]

    def test_multiple_queries_order_and_rounding() -> bool:
        events = [
            {"id": "e1", "ts": 1, "group": "a", "tags": ["t1"], "value": 0.1},
            {"id": "e2", "ts": 2, "group": "a", "tags": ["t1"], "value": 0.2},
            {"id": "e3", "ts": 3, "group": "b", "tags": ["t2"], "value": -2.5},
            {"id": "e4", "ts": 4, "group": "b", "tags": ["t2"], "value": 3.75},
        ]
        got = query_totals(
            events,
            [
                {"group": "b", "required_tag": "t2", "min_value": -5.0},
                {"group": "a", "required_tag": "t1", "min_value": 0.0},
            ],
        )
        return got == [
            {"group": "b", "count": 2, "total": 1.25},
            {"group": "a", "count": 2, "total": 0.3},
        ]

    tests = (
        test_basic_aggregation,
        test_dedup_latest_timestamp,
        test_dedup_equal_timestamp_later_wins,
        test_min_value_inclusive,
        test_tag_normalization_case_and_whitespace,
        test_blank_required_tag_matches_all,
        test_missing_group_returns_zero,
        test_multiple_queries_order_and_rounding,
    )
    case_scores: dict[str, float] = {}
    failing_tests: list[str] = []
    passed = 0
    for check in tests:
        name = check.__name__
        try:
            ok = bool(check())
        except Exception:
            ok = False
        case_scores[name] = 1.0 if ok else 0.0
        if ok:
            passed += 1
        else:
            failing_tests.append(name)
    return passed, len(tests), case_scores, failing_tests


def _generate_benchmark_workload(
    seed: int, fidelity: float
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    n_events = max(120, int(round(900 * fidelity)))
    n_unique = max(60, int(n_events * 0.65))
    n_queries = max(40, int(round(300 * fidelity)))
    groups = [f"grp-{i:02d}" for i in range(12)]
    raw_tags = ["Alpha", " beta ", "GAMMA", "delta", "  Epsilon", "zeta"]

    events: list[dict[str, Any]] = []
    for _ in range(n_events):
        event_id = f"ev-{rng.randrange(n_unique):05d}"
        ts = rng.randrange(1, 50)
        group = rng.choice(groups)
        k_tags = rng.randrange(1, 4)
        tags = rng.sample(raw_tags, k=k_tags)
        value = round(rng.uniform(-10.0, 100.0), 3)
        events.append({"id": event_id, "ts": ts, "group": group, "tags": tags, "value": value})

    query_tags: list[str | None] = [
        None,
        "",
        "alpha",
        "BETA",
        " gamma ",
        "delta",
        "epsilon",
        "zeta",
    ]
    queries: list[dict[str, Any]] = []
    for _ in range(n_queries):
        queries.append(
            {
                "group": rng.choice(groups),
                "required_tag": rng.choice(query_tags),
                "min_value": round(rng.uniform(-5.0, 80.0), 2),
            }
        )
    return events, queries


def evaluate_trial_with_feedback(
    trial: dict[str, Any], *, base_source: str | None = None
) -> tuple[dict[str, float], dict[str, Any]]:
    """Patch, test, and benchmark one trial payload, returning metrics and feedback."""
    source = TARGET_FILE.read_text(encoding="utf-8") if base_source is None else base_source
    candidate = trial.get("candidate")
    if not isinstance(candidate, dict):
        raise ValueError("trial.candidate must be a JSON object")
    diff_text = candidate.get("diff")
    if diff_text is not None and not isinstance(diff_text, str):
        raise ValueError("candidate.diff must be a string or null")

    seed = int(trial.get("seed", 11))
    fidelity = float(trial.get("fidelity", 1.0))
    if not math.isfinite(fidelity) or fidelity <= 0:
        raise ValueError("trial.fidelity must be positive and finite")

    patched_source = apply_candidate_diff(source, diff_text)
    module = load_candidate_module(patched_source)

    passed, total, case_scores, failing_tests = _run_correctness_suite(module)
    pass_rate = passed / total

    events, queries = _generate_benchmark_workload(seed, fidelity)
    timings_ms: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        output = module.query_group_totals(events, queries)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not isinstance(output, list) or len(output) != len(queries):
            raise ValueError("query_group_totals returned unexpected result length")
        timings_ms.append(elapsed_ms)

    median_ms = statistics.median(timings_ms)
    if pass_rate < 1.0:
        score = pass_rate
    else:
        work_units = len(events) + len(queries)
        kops_per_sec = (work_units / max(median_ms / 1000.0, 1e-6)) / 1000.0
        score = 1.0 + math.log1p(kops_per_sec / 25.0)

    rounded_ms = round(median_ms, 4)
    metrics = {
        "score": round(score, 6),
        "pass_rate": round(pass_rate, 6),
        "elapsed_ms": rounded_ms,
    }
    if any(not math.isfinite(value) for value in metrics.values()):
        raise ValueError("computed non-finite benchmark metric")
    if failing_tests:
        summary = (
            f"Passed {passed}/{total} correctness tests; "
            f"failing: {', '.join(failing_tests)} (median {rounded_ms} ms)."
        )
    else:
        summary = f"Passed {passed}/{total} correctness tests (median {rounded_ms} ms)."
    feedback: dict[str, Any] = {
        "failing_tests": failing_tests,
        "case_scores": case_scores,
        "elapsed_ms": rounded_ms,
        "summary": summary,
    }
    return metrics, feedback


def evaluate_trial(trial: dict[str, Any], *, base_source: str | None = None) -> dict[str, float]:
    """Patch, test, and benchmark one trial payload, returning finite metrics."""
    metrics, _ = evaluate_trial_with_feedback(trial, base_source=base_source)
    return metrics


def _run_warm_loop() -> int:
    base_source = TARGET_FILE.read_text(encoding="utf-8")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        attempt_id: str | None = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("attempt_id"), str):
                raise ValueError("warm request must include string attempt_id")
            attempt_id = request["attempt_id"]
            trial = request.get("trial")
            if not isinstance(trial, dict):
                raise ValueError("warm request must include trial object")
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                metrics, feedback = evaluate_trial_with_feedback(trial, base_source=base_source)
            response: dict[str, Any] = {
                "attempt_id": attempt_id,
                "status": "ok",
                "metrics": metrics,
                "feedback": feedback,
            }
            if captured.getvalue():
                response["logs"] = [captured.getvalue()]
        except Exception as exc:
            if attempt_id is None:
                print(f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                return 1
            error_summary = f"{type(exc).__name__}: {exc}"
            response = {
                "attempt_id": attempt_id,
                "status": "failed",
                "error": error_summary,
                "feedback": {
                    "failing_tests": [],
                    "case_scores": {},
                    "elapsed_ms": 0.0,
                    "summary": error_summary,
                },
            }
        sys.stdout.write(json.dumps(response, allow_nan=False) + "\n")
        sys.stdout.flush()
    return 0


def _write_feedback_env(feedback: dict[str, Any]) -> None:
    feedback_env = os.environ.get("SWARM_FEEDBACK")
    if feedback_env:
        Path(feedback_env).write_text(json.dumps(feedback, allow_nan=False), encoding="utf-8")


def _run_one_shot() -> int:
    try:
        trial_path = Path(os.environ["SWARM_TRIAL"])
        metrics_path = Path(os.environ["SWARM_METRICS"])
        trial = json.loads(trial_path.read_text(encoding="utf-8"))
        metrics, feedback = evaluate_trial_with_feedback(trial)
        metrics_path.write_text(json.dumps(metrics, allow_nan=False), encoding="utf-8")
        _write_feedback_env(feedback)
    except Exception as exc:
        error_summary = f"{type(exc).__name__}: {exc}"
        _write_feedback_env(
            {
                "failing_tests": [],
                "case_scores": {},
                "elapsed_ms": 0.0,
                "summary": error_summary,
            }
        )
        print(error_summary, file=sys.stderr, flush=True)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--warm",
        action="store_true",
        help="Run as a persistent JSONL stdin/stdout worker for WarmBackend",
    )
    args = parser.parse_args(argv)
    warm_mode = args.warm or (
        os.environ.get("SWARM_WARM_WORKER") == "1" and "SWARM_TRIAL" not in os.environ
    )
    return _run_warm_loop() if warm_mode else _run_one_shot()


if __name__ == "__main__":
    raise SystemExit(main())
