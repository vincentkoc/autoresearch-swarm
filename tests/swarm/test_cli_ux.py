"""Tests for killer CLI UX commands (run, status, diff, apply, submit) and progress formatting."""

from __future__ import annotations

import io
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient

from research_swarm.api.campaign import campaign_app
from research_swarm.cli import main
from research_swarm.client import ResearchClient
from research_swarm.swarm.canonical import strict_json_loads
from research_swarm.swarm.cli_ux import (
    apply_candidate_diff,
    apply_spec_overrides,
    campaign_status,
    candidate_diff,
    format_trial_progress,
    make_progress_printer,
    render_status,
    scaffold_campaign_yaml,
    submit_cli_candidate,
    watch_campaign,
)
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.population import Ranked
from research_swarm.swarm.report import CampaignReader
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from tests.paths import REPO_ROOT


def _cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _make_result(
    candidate_id: str,
    *,
    operator: str = "llm-code-diff",
    status: str = "ok",
    metrics: dict[str, float] | None = None,
    error: str | None = None,
    diff: str | None = None,
) -> Result:
    candidate = Candidate(candidate_id=candidate_id, operator=operator, diff=diff)
    trial = Trial(
        trial_id=f"trial-{candidate_id}",
        campaign_id="demo-camp",
        candidate=candidate,
        seed=0,
        fidelity=1.0,
    )
    attempt = Attempt(
        attempt_id=f"att-{candidate_id}",
        trial=trial,
        worker_id="w1",
        number=1,
        started_at=100.0,
    )
    return Result(
        attempt=attempt,
        status=status,  # type: ignore[arg-type]
        metrics={} if metrics is None else metrics,
        error=error,
    )


def _write_param_campaign(root: Path, *, campaign_id: str = "param-demo") -> Path:
    eval_script = root / "eval_params.py"
    eval_script.write_text(
        """
import json, os
from pathlib import Path

trial = json.loads(Path(os.environ["SWARM_TRIAL"]).read_text(encoding="utf-8"))
x = float(trial["candidate"]["params"].get("x", 0.0))
Path(os.environ["SWARM_METRICS"]).write_text(json.dumps({"score": x * 2.0}), encoding="utf-8")
""".lstrip(),
        encoding="utf-8",
    )
    spec_path = root / f"{campaign_id}.yaml"
    spec_data = {
        "campaign_id": campaign_id,
        "evaluation_mode": "smoke",
        "metric": "score",
        "direction": "maximize",
        "command": [sys.executable, str(eval_script)],
        "max_trials": 5,
        "max_workers": 2,
        "max_attempts": 1,
        "candidates": [
            {"candidate_id": "c1", "operator": "seed", "params": {"x": 1.0}},
            {"candidate_id": "c2", "operator": "param-mutate", "params": {"x": 3.5}},
            {"candidate_id": "c3", "operator": "param-mutate", "params": {"x": 2.0}},
            {"candidate_id": "c4", "operator": "crossover", "params": {"x": 5.0}},
        ],
    }
    spec_path.write_text(yaml.safe_dump(spec_data, sort_keys=False), encoding="utf-8")
    return spec_path


def _write_warm_campaign(root: Path) -> tuple[Path, Path]:
    pid_log = root / "pids.log"
    worker_script = root / "warm_worker.py"
    worker_script.write_text(
        f"""
import json, os, sys
from pathlib import Path

pid_log = Path({str(pid_log)!r})
for line in sys.stdin:
    if not line.strip():
        continue
    req = json.loads(line)
    with pid_log.open("a", encoding="utf-8") as handle:
        handle.write(f"{{os.getpid()}}\\n")
    x = float(req["trial"]["candidate"]["params"].get("x", 0.0))
    resp = {{"attempt_id": req["attempt_id"], "metrics": {{"score": x}}}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""".lstrip(),
        encoding="utf-8",
    )
    spec_path = root / "warm.yaml"
    spec_data = {
        "campaign_id": "warm-demo",
        "evaluation_mode": "smoke",
        "metric": "score",
        "direction": "maximize",
        "command": [sys.executable, str(worker_script)],
        "max_trials": 3,
        "max_workers": 1,
        "max_attempts": 1,
        "candidates": [
            {"candidate_id": "w1", "operator": "seed", "params": {"x": 1.0}},
            {"candidate_id": "w2", "operator": "seed", "params": {"x": 4.0}},
            {"candidate_id": "w3", "operator": "seed", "params": {"x": 2.0}},
        ],
    }
    spec_path.write_text(yaml.safe_dump(spec_data, sort_keys=False), encoding="utf-8")
    return spec_path, pid_log


def _populate_diff_store(
    db_path: Path,
    *,
    campaign_id: str = "diff-camp",
    select_winner: bool = True,
    diff_text: str | None = None,
) -> SQLiteStore:
    store = SQLiteStore(db_path)
    spec = CampaignSpec(
        campaign_id=campaign_id,
        metric="score",
        direction="maximize",
        command=(sys.executable, "-c", "pass"),
        max_trials=10,
        max_workers=2,
        max_attempts=1,
    )
    store.create_campaign(spec)

    sample_diff = (
        diff_text
        if diff_text is not None
        else (
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,3 +1,3 @@\n"
            " def compute(x):\n"
            "-    return x + 1\n"
            "+    return x * 10\n"
            " # end\n"
        )
    )
    alt_diff = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def compute(x):\n"
        "-    return x + 1\n"
        "+    return x + 2\n"
        " # end\n"
    )
    trials = [
        Trial(
            trial_id=f"{campaign_id}-t1",
            campaign_id=campaign_id,
            candidate=Candidate(candidate_id="baseline", operator="seed"),
            seed=0,
            fidelity=1.0,
        ),
        Trial(
            trial_id=f"{campaign_id}-t2",
            campaign_id=campaign_id,
            candidate=Candidate(candidate_id="alt-patch", operator="llm-code-diff", diff=alt_diff),
            seed=0,
            fidelity=1.0,
        ),
        Trial(
            trial_id=f"{campaign_id}-t3",
            campaign_id=campaign_id,
            candidate=Candidate(
                candidate_id="best-patch", operator="llm-code-diff", diff=sample_diff
            ),
            seed=0,
            fidelity=1.0,
        ),
        Trial(
            trial_id=f"{campaign_id}-t4",
            campaign_id=campaign_id,
            candidate=Candidate(candidate_id="broken-patch", operator="llm-code-diff"),
            seed=0,
            fidelity=1.0,
        ),
    ]
    for trial in trials:
        store.submit(trial)

    outcomes: list[tuple[str, float | None, str | None]] = [
        ("ok", 1.0, None),
        ("ok", 2.5, None),
        ("ok", 4.8249, None),
        ("failed", None, "SyntaxError: bad patch"),
    ]
    for status, score, error in outcomes:
        attempt = store.claim(campaign_id, "worker-1")
        assert attempt is not None
        store.report(
            Result(
                attempt=attempt,
                status=status,  # type: ignore[arg-type]
                metrics={"score": score} if score is not None else {},
                error=error,
            )
        )
    if select_winner:
        store.select(campaign_id, f"{campaign_id}-t3", score=4.8249, replicates=1)
    return store


def test_format_trial_progress_ok_best_and_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("research_swarm.swarm.cli_status.time.monotonic", lambda: 100.0)
    best_result = _make_result("indexed-query", metrics={"score": 4.8249})
    incumbent = Ranked(result=best_result, score=4.8249, replicates=1)

    best_line = format_trial_progress(best_result, incumbent, completed=3, max_trials=20)
    assert best_line == "[3/20] ok    score=4.8249 ★ BEST  op=llm-code-diff  id=indexed-query"

    other_result = _make_result("fix-edge-cases", metrics={"score": 1.25})
    other_line = format_trial_progress(other_result, incumbent, completed=2, max_trials=20)
    assert other_line == "[2/20] ok    score=1.2500  op=llm-code-diff  id=fix-edge-cases"
    assert "★ BEST" not in other_line

    fail_result = _make_result(
        "bad-patch",
        status="failed",
        error="SyntaxError: invalid syntax\n  on line 42",
    )
    fail_line = format_trial_progress(fail_result, incumbent, completed=4, max_trials=20)
    assert fail_line == (
        "[4/20] fail  op=llm-code-diff  id=bad-patch  error=SyntaxError: invalid syntax on line 42"
    )

    lost_result = _make_result(
        "hung-run", operator="seed", status="lost", error="Heartbeat expired"
    )
    lost_line = format_trial_progress(lost_result, incumbent, completed=5, max_trials=20)
    assert lost_line == "[5/20] lost  op=seed  id=hung-run  error=Heartbeat expired"

    assert make_progress_printer(quiet=True) is None
    buf = io.StringIO()
    printer = make_progress_printer(quiet=False, stream=buf)
    assert printer is not None
    printer(best_result, incumbent, 3, 20)
    assert (
        buf.getvalue()
        == format_trial_progress(best_result, incumbent, 3, 20, elapsed_seconds=0.0) + "\n"
    )


def test_apply_spec_overrides_does_not_mutate_original_spec() -> None:
    original = CampaignSpec(
        campaign_id="ov-test",
        metric="score",
        direction="maximize",
        command=("python", "eval.py"),
        max_trials=10,
        max_workers=4,
        options={"backend": {"slots": 4}, "search": {"provider": "ollama", "model": "qwen2.5"}},
    )
    updated = apply_spec_overrides(
        original,
        workers=2,
        trials=6,
        provider="openai",
        model="gpt-5-mini",
        warm=True,
    )
    assert updated.max_workers == 2
    assert updated.max_trials == 6
    assert updated.options["backend"] == {"slots": 2, "warm": True}
    assert updated.options["search"] == {"provider": "openai", "model": "gpt-5-mini"}
    # Original remains untouched.
    assert original.max_workers == 4
    assert original.max_trials == 10
    assert original.options["backend"] == {"slots": 4}
    assert original.options["search"] == {"provider": "ollama", "model": "qwen2.5"}

    with pytest.raises(ValueError, match="--workers"):
        apply_spec_overrides(original, workers=0)
    with pytest.raises(ValueError, match="--trials"):
        apply_spec_overrides(original, trials=0)


def test_cli_run_overrides_workers_trials_quiet_without_mutating_yaml(tmp_path: Path) -> None:
    spec_path = _write_param_campaign(tmp_path)
    original_yaml = spec_path.read_bytes()
    db_path = tmp_path / "run.sqlite"

    code, out, err = _cli(
        [
            "run",
            str(spec_path),
            "--db",
            str(db_path),
            "--workers",
            "1",
            "--trials",
            "2",
            "--quiet",
        ]
    )
    assert code == 0, err
    summary = strict_json_loads(out)
    assert summary["campaign_id"] == "param-demo"
    assert summary["trials"] == 2
    assert summary["attempts"] == 2
    assert summary["selected"]["result"]["attempt"]["trial"]["candidate"]["candidate_id"] == "c2"
    assert summary["selected"]["score"] == 7.0
    assert spec_path.read_bytes() == original_yaml

    saved = SQLiteStore(db_path).campaign_spec("param-demo")
    assert saved.max_workers == 1
    assert saved.max_trials == 2


def test_cli_run_warm_and_swarm_run_quiet(tmp_path: Path) -> None:
    spec_path, pid_log = _write_warm_campaign(tmp_path)
    db_path = tmp_path / "warm.sqlite"

    code, out, err = _cli(["run", str(spec_path), "--db", str(db_path), "--warm", "--quiet"])
    assert code == 0, err
    summary = strict_json_loads(out)
    assert summary["trials"] == 3
    assert summary["selected"]["result"]["attempt"]["trial"]["candidate"]["candidate_id"] == "w2"
    pids = [
        line.strip() for line in pid_log.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(pids) == 3
    assert len(set(pids)) == 1  # Single warm worker process reused for all 3 trials!

    # Existing swarm run also accepts --quiet cleanly.
    param_spec = _write_param_campaign(tmp_path, campaign_id="swarm-quiet")
    swarm_db = tmp_path / "swarm.sqlite"
    code2, out2, err2 = _cli(["swarm", "run", str(param_spec), "--db", str(swarm_db), "--quiet"])
    assert code2 == 0, err2
    assert strict_json_loads(out2)["trials"] == 4


def test_cli_status_human_json_auto_select_and_multi_campaign_error(tmp_path: Path) -> None:
    db_path = tmp_path / "status.sqlite"
    _populate_diff_store(db_path, campaign_id="camp-alpha", select_winner=True)

    # Auto-selects single campaign in human-readable mode.
    code, out, err = _cli(["status", "--db", str(db_path)])
    assert code == 0, err
    assert "Campaign: camp-alpha" in out
    assert "Metric:   score (maximize)" in out
    assert "ok=3, failed=1, lost=0, queued=0, running=0" in out
    assert "Selected: best-patch" in out
    assert "llm-code-diff" in out
    assert "Top candidates:" in out
    assert "★" in out

    # Canonical JSON mode.
    code_json, out_json, err_json = _cli(["status", "--db", str(db_path), "--json"])
    assert code_json == 0, err_json
    data: dict[str, Any] = strict_json_loads(out_json)
    assert data["campaign_id"] == "camp-alpha"
    assert data["counts"] == {
        "trials": 4,
        "ok": 3,
        "failed": 1,
        "lost": 0,
        "queued": 0,
        "running": 0,
        "attempts": 4,
    }
    assert data["selected"]["candidate_id"] == "best-patch"
    assert data["operators"]["llm-code-diff"] == {"ok": 2, "failed": 1, "lost": 0, "total": 3}
    assert data["operators"]["seed"] == {"ok": 1, "failed": 0, "lost": 0, "total": 1}
    assert [row["candidate_id"] for row in data["leaderboard"]] == [
        "best-patch",
        "alt-patch",
        "baseline",
    ]
    assert render_status(data) + "\n" == out

    # Works under strict ASCII terminal encoding (UTF-8 safe output for ★).
    ascii_res = subprocess.run(
        [sys.executable, "-m", "research_swarm.cli", "status", "--db", str(db_path)],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "ascii:strict"},
        timeout=30,
    )
    assert ascii_res.returncode == 0, ascii_res.stderr.decode("utf-8", errors="replace")
    assert "★" in ascii_res.stdout.decode("utf-8")

    # Add a second campaign -> omitted campaign ID must fail listing both IDs.
    _populate_diff_store(db_path, campaign_id="camp-beta", select_winner=False)
    with pytest.raises(ValueError, match="camp-alpha.*camp-beta"):
        campaign_status(db_path)

    code_ambig, out_ambig, err_ambig = _cli(["status", "--db", str(db_path)])
    assert code_ambig == 2
    assert out_ambig == ""
    err_payload = strict_json_loads(err_ambig)["error"]
    assert "camp-alpha" in err_payload["message"]
    assert "camp-beta" in err_payload["message"]

    # Explicit campaign ID succeeds even without recorded incumbent (uses best scored).
    code_beta, out_beta, err_beta = _cli(["status", "camp-beta", "--db", str(db_path), "--json"])
    assert code_beta == 0, err_beta
    beta_data = strict_json_loads(out_beta)
    assert beta_data["selected"] is None
    assert beta_data["best"]["candidate_id"] == "best-patch"


def test_cli_status_leaderboard_caps_at_top_five(tmp_path: Path) -> None:
    db_path = tmp_path / "top5.sqlite"
    store = SQLiteStore(db_path)
    spec = CampaignSpec(
        campaign_id="many-camp",
        metric="score",
        direction="maximize",
        command=(sys.executable, "-c", "pass"),
        max_trials=10,
        max_workers=2,
        max_attempts=1,
    )
    store.create_campaign(spec)
    for i in range(7):
        trial = Trial(
            trial_id=f"t-{i}",
            campaign_id="many-camp",
            candidate=Candidate(candidate_id=f"cand-{i}", operator="seed"),
            seed=0,
            fidelity=1.0,
        )
        store.submit(trial)
        attempt = store.claim("many-camp", "w1")
        assert attempt is not None
        store.report(Result(attempt=attempt, status="ok", metrics={"score": float(i)}))

    data = campaign_status(db_path)
    assert len(data["leaderboard"]) == 5
    assert [row["candidate_id"] for row in data["leaderboard"]] == [
        "cand-6",
        "cand-5",
        "cand-4",
        "cand-3",
        "cand-2",
    ]


def test_cli_diff_winner_explicit_candidate_and_missing_diff_error(tmp_path: Path) -> None:
    db_path = tmp_path / "diff.sqlite"
    _populate_diff_store(db_path, campaign_id="diff-only", select_winner=True)

    # Default resolves to selected winner.
    code, out, err = _cli(["diff", "--db", str(db_path)])
    assert code == 0, err
    assert "+    return x * 10" in out
    assert "--- a/app.py" in out

    # Explicit candidate works.
    code2, out2, err2 = _cli(["diff", "--db", str(db_path), "--candidate", "alt-patch"])
    assert code2 == 0, err2
    assert "+    return x + 2" in out2

    # Candidate without diff fails cleanly.
    with pytest.raises(ValueError, match="has no unified diff"):
        candidate_diff(db_path, candidate_id="baseline")

    code3, out3, err3 = _cli(["diff", "--db", str(db_path), "--candidate", "baseline"])
    assert code3 == 2
    assert out3 == ""
    assert "has no unified diff" in strict_json_loads(err3)["error"]["message"]

    # When no incumbent is recorded yet, defaults to best scored candidate.
    db_no_sel = tmp_path / "diff-no-sel.sqlite"
    _populate_diff_store(db_no_sel, campaign_id="no-sel", select_winner=False)
    camp, cand, diff_text = candidate_diff(db_no_sel)
    assert camp == "no-sel"
    assert cand == "best-patch"
    assert "+    return x * 10" in diff_text


def test_cli_apply_dry_run_real_apply_and_path_traversal_rejection(tmp_path: Path) -> None:
    db_path = tmp_path / "apply.sqlite"
    _populate_diff_store(db_path, campaign_id="apply-camp", select_winner=True)

    target_dir = tmp_path / "project"
    target_dir.mkdir()
    app_file = target_dir / "app.py"
    original_content = "def compute(x):\n    return x + 1\n# end\n"
    app_file.write_text(original_content, encoding="utf-8")

    # Dry-run validates and reports without touching the file.
    code_dry, out_dry, err_dry = _cli(
        ["apply", "--db", str(db_path), "--dir", str(target_dir), "--dry-run"]
    )
    assert code_dry == 0, err_dry
    dry_result = strict_json_loads(out_dry)
    assert dry_result == {
        "campaign_id": "apply-camp",
        "candidate_id": "best-patch",
        "files": ["app.py"],
        "dry_run": True,
        "applied": False,
    }
    assert app_file.read_text(encoding="utf-8") == original_content

    # Real apply updates the file cleanly.
    code_real, out_real, err_real = _cli(["apply", "--db", str(db_path), "--dir", str(target_dir)])
    assert code_real == 0, err_real
    real_result = strict_json_loads(out_real)
    assert real_result == {
        "campaign_id": "apply-camp",
        "candidate_id": "best-patch",
        "files": ["app.py"],
        "dry_run": False,
        "applied": True,
    }
    assert app_file.read_text(encoding="utf-8") == "def compute(x):\n    return x * 10\n# end\n"

    # Path traversal in diff is rejected without touching outside files.
    outside = tmp_path / "secret.txt"
    outside.write_text("safe\n", encoding="utf-8")
    evil_diff = "--- a/../secret.txt\n+++ b/../secret.txt\n@@ -1,1 +1,1 @@\n-safe\n+pwned\n"
    evil_db = tmp_path / "evil.sqlite"
    _populate_diff_store(evil_db, campaign_id="evil-camp", diff_text=evil_diff)
    with pytest.raises(ValueError, match="safe relative source path"):
        apply_candidate_diff(evil_db, directory=target_dir)
    assert outside.read_text(encoding="utf-8") == "safe\n"

    code_evil, _, err_evil = _cli(["apply", "--db", str(evil_db), "--dir", str(target_dir)])
    assert code_evil == 2
    assert "safe relative source path" in strict_json_loads(err_evil)["error"]["message"]
    assert outside.read_text(encoding="utf-8") == "safe\n"

    # Symlink target escaping directory is also rejected.
    symlink_dir = tmp_path / "symlink-proj"
    symlink_dir.mkdir()
    (symlink_dir / "app.py").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        apply_candidate_diff(db_path, directory=symlink_dir)
    assert outside.read_text(encoding="utf-8") == "safe\n"


def test_cli_submit_params_diff_and_text(tmp_path: Path) -> None:
    db_path = tmp_path / "submit.sqlite"
    _populate_diff_store(db_path, campaign_id="submit-camp", select_winner=True)

    diff_file = tmp_path / "custom.patch"
    diff_content = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def compute(x):\n"
        "-    return x + 1\n"
        "+    return x * 42\n"
        " # end\n"
    )
    diff_file.write_text(diff_content, encoding="utf-8")
    text_file = tmp_path / "prompt.txt"
    text_file.write_text("Optimize inner loop", encoding="utf-8")

    code, out, err = _cli(
        [
            "submit",
            "submit-camp",
            "--db",
            str(db_path),
            "--id",
            "manual-42",
            "--params",
            '{"scale": 42}',
            "--diff",
            str(diff_file),
            "--text",
            str(text_file),
            "--operator",
            "human-cli",
            "--seed",
            "7",
            "--fidelity",
            "0.5",
        ]
    )
    assert code == 0, err
    receipt = strict_json_loads(out)
    assert receipt["campaign_id"] == "submit-camp"
    assert receipt["candidate_id"] == "manual-42"
    assert receipt["accepted"] is True

    # Replay is idempotent and returns accepted=False.
    replay = submit_cli_candidate(
        db_path,
        "submit-camp",
        candidate_id="manual-42",
        params_json='{"scale": 42}',
        diff_file=diff_file,
        text_file=text_file,
        operator="human-cli",
        seed=7,
        fidelity=0.5,
    )
    assert replay["accepted"] is False

    # Submitted diff is immediately readable via research diff!
    code_diff, out_diff, err_diff = _cli(
        ["diff", "submit-camp", "--db", str(db_path), "--candidate", "manual-42"]
    )
    assert code_diff == 0, err_diff
    assert out_diff == diff_content

    # Stored trial preserves params, text, operator, seed, and fidelity.
    trials = [
        t
        for t in SQLiteStore(db_path).trials("submit-camp")
        if t.candidate.candidate_id == "manual-42"
    ]
    assert len(trials) == 1
    assert trials[0].candidate.params == {"scale": 42}
    assert trials[0].candidate.text == "Optimize inner loop"
    assert trials[0].candidate.operator == "human-cli"
    assert trials[0].seed == 7
    assert trials[0].fidelity == 0.5


def test_end_to_end_code_opt_run_status_diff_apply(tmp_path: Path) -> None:
    """Exercise the full README quickstart workflow: run -> status -> diff -> apply."""
    db_path = tmp_path / "code_opt.sqlite"
    spec_path = REPO_ROOT / "benchmarks" / "code_opt.yaml"

    code_run, out_run, err_run = _cli(["run", str(spec_path), "--db", str(db_path), "--quiet"])
    assert code_run == 0, err_run
    summary = strict_json_loads(out_run)
    assert (
        summary["selected"]["result"]["attempt"]["trial"]["candidate"]["candidate_id"]
        == "indexed-query"
    )

    code_status, out_status, err_status = _cli(["status", "--db", str(db_path)])
    assert code_status == 0, err_status
    assert "Campaign: code-opt-log-query" in out_status
    assert "indexed-query" in out_status

    code_diff, out_diff, err_diff = _cli(["diff", "--db", str(db_path)])
    assert code_diff == 0, err_diff
    assert "--- a/benchmarks/code_opt_target.py" in out_diff

    # Apply the winning diff onto an isolated copy of benchmarks/code_opt_target.py.
    sandbox = tmp_path / "repo-copy"
    (sandbox / "benchmarks").mkdir(parents=True)
    target_copy = sandbox / "benchmarks" / "code_opt_target.py"
    shutil.copyfile(REPO_ROOT / "benchmarks" / "code_opt_target.py", target_copy)

    code_apply, out_apply, err_apply = _cli(["apply", "--db", str(db_path), "--dir", str(sandbox)])
    assert code_apply == 0, err_apply
    applied = strict_json_loads(out_apply)
    assert applied == {
        "campaign_id": "code-opt-log-query",
        "candidate_id": "indexed-query",
        "files": ["benchmarks/code_opt_target.py"],
        "dry_run": False,
        "applied": True,
    }
    assert "by_group_tag" in target_copy.read_text(encoding="utf-8")


@contextmanager
def _controller_server(db_path: Path, token: str) -> Iterator[str]:
    app = campaign_app(CampaignReader(db_path), token)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def test_scaffold_campaign_yaml_all_templates_load_cleanly(tmp_path: Path) -> None:
    # 1. code template (default): apply_diff, metric_regex, search shorthand, zero dotted strings.
    code_yaml = scaffold_campaign_yaml(
        template="code",
        campaign_id="opt-kernel",
        target="kernel.py",
        command="python bench.py --fast",
        metric="throughput",
        direction="maximize",
        provider="openai",
        model="gpt-5-mini",
    )
    assert "research_swarm." not in code_yaml
    assert len(code_yaml.splitlines()) <= 18
    code_path = tmp_path / "code.yaml"
    code_path.write_text(code_yaml, encoding="utf-8")
    code_spec = load_spec(code_path)
    assert code_spec.campaign_id == "opt-kernel"
    assert code_spec.metric == "throughput"
    assert code_spec.direction == "maximize"
    assert code_spec.command == ("python", "bench.py", "--fast")
    assert code_spec.apply_diff is True
    assert code_spec.metric_regex == r"throughput:\s*([0-9eE.+-]+)"
    assert code_spec.proposer == "research_swarm.swarm.operators.config:from_spec"
    assert code_spec.options["search"]["provider"] == "openai"
    assert code_spec.options["search"]["model"] == "gpt-5-mini"
    assert code_spec.options["search"]["paths"] == ["kernel.py"]
    assert "Maximize throughput" in code_spec.options["search"]["objective"]

    # Also validate alternate providers (ollama, anthropic, agent) and minimize direction.
    for provider_name in ("ollama", "anthropic", "agent"):
        alt_yaml = scaffold_campaign_yaml(
            template="code",
            campaign_id=f"opt-{provider_name}",
            target="solver.py",
            metric="val_loss",
            direction="minimize",
            provider=provider_name,
        )
        alt_path = tmp_path / f"{provider_name}.yaml"
        alt_path.write_text(alt_yaml, encoding="utf-8")
        alt_spec = load_spec(alt_path)
        assert alt_spec.options["search"]["provider"] == provider_name
        assert alt_spec.direction == "minimize"

    # 2. script template: unmodified script with metric_regex and proposer: queue.
    script_yaml = scaffold_campaign_yaml(
        template="script",
        campaign_id="train-queue",
        target="train.py",
        metric="val_bpb",
        direction="minimize",
        metric_regex=r"val_bpb=([0-9.]+)",
    )
    assert "research_swarm." not in script_yaml
    script_path = tmp_path / "script.yaml"
    script_path.write_text(script_yaml, encoding="utf-8")
    script_spec = load_spec(script_path)
    assert script_spec.campaign_id == "train-queue"
    assert script_spec.proposer == "queue"
    assert script_spec.wait_for_candidates is True
    assert script_spec.metric_regex == r"val_bpb=([0-9.]+)"
    assert script_spec.command == ("python", "train.py")

    # 3. params template: search_space + search.operators=[param-mutate, crossover].
    params_yaml = scaffold_campaign_yaml(
        template="params",
        campaign_id="hp-sweep",
        command="python train_mlp.py",
        metric="accuracy",
    )
    assert "research_swarm." not in params_yaml
    params_path = tmp_path / "params.yaml"
    params_path.write_text(params_yaml, encoding="utf-8")
    params_spec = load_spec(params_path)
    assert params_spec.campaign_id == "hp-sweep"
    assert params_spec.search_space
    assert params_spec.options["search"]["operators"] == ["param-mutate", "crossover"]
    assert params_spec.proposer == "research_swarm.swarm.operators.config:from_spec"

    # Invalid inputs raise clear errors.
    with pytest.raises(ValueError, match="metric_regex"):
        scaffold_campaign_yaml(metric_regex="[unclosed")
    with pytest.raises(ValueError, match="provider"):
        scaffold_campaign_yaml(provider="unknown-llm")
    with pytest.raises(ValueError, match="command"):
        scaffold_campaign_yaml(command="   ")


def test_cli_new_templates_overwrite_refusal_and_force(tmp_path: Path) -> None:
    for tmpl in ("code", "script", "params"):
        out_path = tmp_path / f"my-{tmpl}.yaml"
        code, out, err = _cli(["new", str(out_path), "--template", tmpl])
        assert code == 0, err
        receipt = strict_json_loads(out)
        assert receipt == {
            "path": str(out_path),
            "template": tmpl,
            "campaign_id": f"my-{tmpl}",
        }
        loaded = load_spec(out_path)
        assert loaded.campaign_id == f"my-{tmpl}"

    # Refuses to overwrite existing file without --force.
    target_path = tmp_path / "my-code.yaml"
    original_bytes = target_path.read_bytes()
    code_refuse, out_refuse, err_refuse = _cli(
        ["new", str(target_path), "--template", "params", "--id", "replacement"]
    )
    assert code_refuse == 2
    assert out_refuse == ""
    assert "--force" in strict_json_loads(err_refuse)["error"]["message"]
    assert target_path.read_bytes() == original_bytes

    # Overwrites cleanly when --force is passed.
    code_force, out_force, err_force = _cli(
        [
            "new",
            str(target_path),
            "--template",
            "params",
            "--id",
            "replacement",
            "--metric",
            "f1",
            "--direction",
            "maximize",
            "--force",
        ]
    )
    assert code_force == 0, err_force
    assert strict_json_loads(out_force) == {
        "path": str(target_path),
        "template": "params",
        "campaign_id": "replacement",
    }
    replaced_spec = load_spec(target_path)
    assert replaced_spec.campaign_id == "replacement"
    assert replaced_spec.metric == "f1"
    assert replaced_spec.options["search"]["operators"] == ["param-mutate", "crossover"]


def test_watch_local_sqlite_once_and_live_rerender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "watch.sqlite"
    store = _populate_diff_store(db_path, campaign_id="watch-camp", select_winner=True)

    # CLI --once against local SQLite auto-selects the single campaign.
    code, out, err = _cli(["watch", "--db", str(db_path), "--once"])
    assert code == 0, err
    assert "Campaign: watch-camp" in out
    assert "Selected: best-patch" in out
    assert "Top candidates:" in out
    assert "★" in out

    # Strict ASCII terminal encoding still emits UTF-8 cleanly.
    ascii_res = subprocess.run(
        [sys.executable, "-m", "research_swarm.cli", "watch", "--db", str(db_path), "--once"],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "ascii:strict"},
        timeout=30,
    )
    assert ascii_res.returncode == 0, ascii_res.stderr.decode("utf-8", errors="replace")
    assert "★" in ascii_res.stdout.decode("utf-8")

    # Live loop: tick 1 no change (skip render), tick 2 new trial reported (re-render),
    # tick 3 KeyboardInterrupt (stop cleanly and return latest status).
    tick = {"count": 0}

    def fake_sleep(seconds: float) -> None:
        assert seconds == 0.25
        tick["count"] += 1
        if tick["count"] == 1:
            return  # No DB mutation -> should not re-render.
        if tick["count"] == 2:
            new_trial = Trial(
                trial_id="watch-camp-t5",
                campaign_id="watch-camp",
                candidate=Candidate(candidate_id="super-patch", operator="llm-code-diff"),
                seed=0,
                fidelity=1.0,
            )
            store.submit(new_trial)
            attempt = store.claim("watch-camp", "worker-1")
            assert attempt is not None
            store.report(Result(attempt=attempt, status="ok", metrics={"score": 9.5}))
            store.select("watch-camp", "watch-camp-t5", score=9.5, replicates=1)
            return
        raise KeyboardInterrupt

    monkeypatch.setattr("research_swarm.swarm.cli_ux.time.sleep", fake_sleep)
    stream = io.StringIO()
    final_state = watch_campaign(db_path, None, interval=0.25, once=False, stream=stream)
    rendered = stream.getvalue()
    assert rendered.count("Campaign: watch-camp") == 2
    assert "Selected: best-patch" in rendered
    assert "Selected: super-patch" in rendered
    assert final_state["counts"]["ok"] == 4
    assert final_state["selected"]["candidate_id"] == "super-patch"

    # Invalid interval fails fast.
    with pytest.raises(ValueError, match="--interval"):
        watch_campaign(db_path, None, interval=0, once=True)


def test_watch_http_controller_client_and_cli(tmp_path: Path) -> None:
    db_path = tmp_path / "remote.sqlite"
    _populate_diff_store(db_path, campaign_id="remote-camp", select_winner=True)
    token = "watch-reader-secret"

    # Direct watch_campaign with ResearchClient over FastAPI TestClient.
    app = campaign_app(CampaignReader(db_path), token)
    with TestClient(
        app,
        base_url="https://controller.example.test",
        headers={"Authorization": f"Bearer {token}"},
    ) as http:
        client = ResearchClient(http)
        buf = io.StringIO()
        state = watch_campaign(None, None, client=client, once=True, stream=buf)
        assert state["campaign_id"] == "remote-camp"
        assert state["counts"]["ok"] == 3
        assert state["counts"]["failed"] == 1
        assert state["selected"]["candidate_id"] == "best-patch"
        assert [row["candidate_id"] for row in state["leaderboard"]] == [
            "best-patch",
            "alt-patch",
            "baseline",
        ]
        output = buf.getvalue()
        assert "Campaign: remote-camp" in output
        assert "Selected: best-patch" in output
        assert "llm-code-diff" in output

    # End-to-end CLI research --controller ... --token-file ... watch --once.
    token_file = tmp_path / "reader.token"
    token_file.write_text(token + "\n", encoding="utf-8")
    token_file.chmod(0o600)
    with _controller_server(db_path, token) as base_url:
        code, out, err = _cli(
            [
                "--controller",
                base_url,
                "--token-file",
                str(token_file),
                "watch",
                "--once",
            ]
        )
        assert code == 0, err
        assert "Campaign: remote-camp" in out
        assert "Selected: best-patch" in out
        assert "4.8249" in out
