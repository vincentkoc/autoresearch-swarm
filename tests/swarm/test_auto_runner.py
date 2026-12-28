"""Tests for zero-ceremony runner: apply_diff, metric_regex, search, queue, on_result."""

from __future__ import annotations

import asyncio
import difflib
import sqlite3
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from research_swarm.swarm.backends.local import LocalBackend, _prepare_workspace
from research_swarm.swarm.backends.local import from_spec as local_from_spec
from research_swarm.swarm.backends.warm import WarmBackend
from research_swarm.swarm.command import run_campaign
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.loop import QueueProposer, SwarmLoop
from research_swarm.swarm.population import Ranked
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop


def _make_attempt(
    candidate: Candidate,
    *,
    campaign_id: str = "auto-test",
    trial_id: str = "trial-1",
    number: int = 1,
) -> Attempt:
    trial = Trial(
        trial_id=trial_id,
        campaign_id=campaign_id,
        candidate=candidate,
        seed=7,
        fidelity=1.0,
    )
    return Attempt(
        attempt_id=f"{trial_id}-attempt-{number}",
        trial=trial,
        worker_id="worker-1",
        number=number,
        started_at=0.0,
    )


def _unified_diff(rel_path: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    )


# ---------------------------------------------------------------------------
# 1. Auto-apply candidate.diff in an isolated workspace
# ---------------------------------------------------------------------------


async def test_apply_diff_patches_multifile_project_in_isolation(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "pkg").mkdir(parents=True)
    # Ignored directories that must not be copied into the isolated workspace.
    for ignored in (".git", ".venv", "node_modules", ".research", "__pycache__", ".openclaw"):
        d = project / ignored
        d.mkdir()
        (d / "sentinel.txt").write_text("skip-me", encoding="utf-8")

    orig_cfg = "SCALE = 2\nOFFSET = 1\n"
    orig_train = (
        "import os\n"
        "from pathlib import Path\n"
        "from pkg.config import OFFSET, SCALE\n"
        "workdir = Path(os.environ['SWARM_WORKDIR']).resolve()\n"
        "assert Path.cwd().resolve() == workdir\n"
        "for name in ('.git', '.venv', 'node_modules', '.research', '__pycache__', '.openclaw'):\n"
        "    assert not (workdir / name).exists(), f'unexpected copied dir: {name}'\n"
        "Path('dirty_artifact.txt').write_text('trial-write', encoding='utf-8')\n"
        "val = 10.0 / (SCALE + OFFSET)\n"
        "print(f'val_bpb: {val:.6f}')\n"
    )
    (project / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (project / "pkg" / "config.py").write_text(orig_cfg, encoding="utf-8")
    (project / "train.py").write_text(orig_train, encoding="utf-8")

    new_cfg = "SCALE = 4\nOFFSET = 1\n"
    new_train = orig_train.replace("val = 10.0 / (SCALE + OFFSET)", "val = 5.0 / (SCALE + OFFSET)")
    multi_diff = _unified_diff("pkg/config.py", orig_cfg, new_cfg) + _unified_diff(
        "train.py", orig_train, new_train
    )

    spec = CampaignSpec(
        campaign_id="auto-diff",
        metric="val_bpb",
        direction="minimize",
        command=(sys.executable, "train.py"),
        task_dir=str(project),
        max_trials=4,
        max_workers=1,
        apply_diff=True,
        metric_regex=r"val_bpb:\s*([0-9.]+)",
        trial_timeout_seconds=10,
    )
    backend = LocalBackend(1)

    # Patched candidate runs against modified files in an isolated temp workspace.
    patched_attempt = _make_attempt(
        Candidate(candidate_id="patched", diff=multi_diff),
        campaign_id=spec.campaign_id,
        trial_id="t-patched",
    )
    patched_result = await backend.execute(spec, patched_attempt)
    assert patched_result.status == "ok", patched_result.error
    assert patched_result.metrics == {"val_bpb": pytest.approx(1.0)}

    # Source project must remain completely clean and untouched.
    assert (project / "pkg" / "config.py").read_text(encoding="utf-8") == orig_cfg
    assert (project / "train.py").read_text(encoding="utf-8") == orig_train
    assert not (project / "dirty_artifact.txt").exists()

    # Baseline candidate (diff=None) also runs in an isolated copy of task_dir.
    baseline_attempt = _make_attempt(
        Candidate(candidate_id="baseline", diff=None),
        campaign_id=spec.campaign_id,
        trial_id="t-baseline",
    )
    baseline_result = await backend.execute(spec, baseline_attempt)
    assert baseline_result.status == "ok", baseline_result.error
    assert baseline_result.metrics == {"val_bpb": pytest.approx(10.0 / 3.0)}
    assert not (project / "dirty_artifact.txt").exists()


@pytest.mark.parametrize("enable_via", ["spec", "options", "backend"])
async def test_unchanged_resolved_evaluator_observes_candidate(
    tmp_path: Path, enable_via: str
) -> None:
    project = tmp_path / "project"
    (project / "harness").mkdir(parents=True)
    (project / "pkg").mkdir()
    original = "VALUE = 1\n"
    (project / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (project / "pkg" / "target.py").write_text(original, encoding="utf-8")
    helper = (
        "from pathlib import Path\n"
        "def read_target():\n"
        "    root = Path(__file__).resolve().parent\n"
        "    return int((root / 'target.py').read_text().split('=')[1])\n"
    )
    (project / "pkg" / "helper.py").write_text(helper, encoding="utf-8")
    evaluator = (
        "from pathlib import Path\n"
        "import sys\n"
        "root = Path(__file__).resolve().parents[1]\n"
        "sys.path.insert(0, str(root))\n"
        "from pkg.target import VALUE\n"
        "from pkg.helper import read_target\n"
        "print(f'score={VALUE + read_target()}')\n"
    )
    (project / "harness" / "eval.py").write_text(evaluator, encoding="utf-8")
    spec = CampaignSpec(
        campaign_id="resolved-evaluator",
        metric="score",
        direction="maximize",
        command=(sys.executable, "harness/eval.py"),
        task_dir=str(project),
        max_trials=3,
        max_workers=3,
        apply_diff=enable_via == "spec",
        options={"backend": {"apply_diff": True}} if enable_via == "options" else {},
        metric_regex=r"score=([0-9]+)",
        trial_timeout_seconds=10,
    )
    backend = LocalBackend(3, apply_diff=enable_via == "backend")
    candidates = [
        Candidate(candidate_id="baseline"),
        Candidate(candidate_id="two", diff=_unified_diff("pkg/target.py", original, "VALUE = 2\n")),
        Candidate(
            candidate_id="three", diff=_unified_diff("pkg/target.py", original, "VALUE = 3\n")
        ),
    ]
    results = await asyncio.gather(
        *(
            backend.execute(
                spec,
                _make_attempt(
                    candidate, campaign_id=spec.campaign_id, trial_id=candidate.candidate_id
                ),
            )
            for candidate in candidates
        )
    )
    assert [result.status for result in results] == ["ok", "ok", "ok"]
    assert [result.metrics for result in results] == [
        {"score": 2.0},
        {"score": 4.0},
        {"score": 6.0},
    ]
    assert (project / "pkg" / "target.py").read_text(encoding="utf-8") == original
    assert (project / "pkg" / "helper.py").read_text(encoding="utf-8") == helper
    assert (project / "harness" / "eval.py").read_text(encoding="utf-8") == evaluator


async def test_symlink_overlay_workspace_preserves_symlinks_and_isolates_patches(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    (project / "datasets").mkdir(parents=True)
    (project / "datasets" / "weights.bin").write_bytes(b"large-checkpoint-bytes")
    (project / "README.md").write_text("docs\n", encoding="utf-8")
    (project / ".git").mkdir()
    (project / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    (project / "pkg" / "sub").mkdir(parents=True)
    (project / "pkg" / "untouched_sub").mkdir(parents=True)
    (project / "pkg" / "untouched_sub" / "meta.txt").write_text("untouched\n", encoding="utf-8")
    (project / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (project / "pkg" / "helper.py").write_text("HELPER = 10\n", encoding="utf-8")
    (project / "pkg" / "sub" / "__init__.py").write_text("", encoding="utf-8")
    orig_deep = "FACTOR = 2\n"
    new_deep = "FACTOR = 5\n"
    (project / "pkg" / "sub" / "deep.py").write_text(orig_deep, encoding="utf-8")
    (project / "train.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from pkg.helper import HELPER\n"
        "from pkg.sub.deep import FACTOR\n"
        "assert os.path.islink('datasets')\n"
        "assert os.path.islink('README.md')\n"
        "assert os.path.islink('train.py')\n"
        "assert not os.path.islink('pkg')\n"
        "assert os.path.islink('pkg/helper.py')\n"
        "assert os.path.islink('pkg/untouched_sub')\n"
        "assert not os.path.islink('pkg/sub/deep.py')\n"
        "assert Path('datasets/weights.bin').read_bytes() == b'large-checkpoint-bytes'\n"
        "Path('trial_output.txt').write_text('isolated', encoding='utf-8')\n"
        "print(f'score: {HELPER * FACTOR}')\n",
        encoding="utf-8",
    )

    deep_diff = _unified_diff("pkg/sub/deep.py", orig_deep, new_deep)

    # 1. Baseline workspace (diff_text=None): top-level entries are symlinks, ignored skipped.
    ws_base_parent = tmp_path / "ws-base"
    ws_base_parent.mkdir()
    ws_base = _prepare_workspace(project, ws_base_parent / "workspace", None)
    assert ws_base.is_dir() and not ws_base.is_symlink()
    for name in ("datasets", "README.md", "pkg", "train.py"):
        assert (ws_base / name).is_symlink()
        assert (ws_base / name).resolve() == (project / name).resolve()
    assert not (ws_base / ".git").exists()
    (ws_base / "ephemeral.txt").write_text("ok", encoding="utf-8")
    assert not (project / "ephemeral.txt").exists()

    # 2. Patched workspace: untouched siblings symlinked, ancestor dirs materialized, target copied.
    ws_patch_parent = tmp_path / "ws-patch"
    ws_patch_parent.mkdir()
    ws_patch = _prepare_workspace(project, ws_patch_parent / "workspace", deep_diff)
    assert (ws_patch / "datasets").is_symlink()
    assert (ws_patch / "README.md").is_symlink()
    assert (ws_patch / "train.py").is_symlink()
    assert (ws_patch / "pkg").is_dir() and not (ws_patch / "pkg").is_symlink()
    assert (ws_patch / "pkg" / "helper.py").is_symlink()
    assert (ws_patch / "pkg" / "untouched_sub").is_symlink()
    assert (ws_patch / "pkg" / "sub").is_dir() and not (ws_patch / "pkg" / "sub").is_symlink()
    assert (ws_patch / "pkg" / "sub" / "__init__.py").is_symlink()
    patched_target = ws_patch / "pkg" / "sub" / "deep.py"
    assert patched_target.is_file() and not patched_target.is_symlink()
    assert patched_target.read_text(encoding="utf-8") == new_deep
    assert (project / "pkg" / "sub" / "deep.py").read_text(encoding="utf-8") == orig_deep

    # 3. Execute this explicitly prepared overlay; the diff backend now uses full copies.
    spec = CampaignSpec(
        campaign_id="overlay-e2e",
        metric="score",
        direction="maximize",
        command=(
            sys.executable,
            "-c",
            "import runpy; runpy.run_path('train.py', run_name='__main__')",
        ),
        task_dir=str(ws_patch),
        max_trials=2,
        max_workers=1,
        metric_regex=r"score:\s*([0-9.]+)",
    )
    res = await LocalBackend(1).execute(spec, _make_attempt(Candidate(candidate_id="overlay-c1")))
    assert res.status == "ok", res.error
    assert res.metrics == {"score": 50.0}
    assert (project / "pkg" / "sub" / "deep.py").read_text(encoding="utf-8") == orig_deep
    assert not (project / "trial_output.txt").exists()

    # 4. Escaping symlinks inside task_dir are rejected without touching external files.
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    (project / "escape_link.py").symlink_to(outside)
    escape_diff = _unified_diff("escape_link.py", "SECRET = 1\n", "SECRET = 2\n")
    ws_esc_parent = tmp_path / "ws-esc"
    ws_esc_parent.mkdir()
    with pytest.raises(ValueError, match="escapes workspace"):
        _prepare_workspace(project, ws_esc_parent / "workspace", escape_diff)
    assert outside.read_text(encoding="utf-8") == "SECRET = 1\n"
    (project / "escape_link.py").unlink()

    # 5. Optional copy_all=True fallback copies entries as real files/directories.
    ws_full_parent = tmp_path / "ws-full"
    ws_full_parent.mkdir()
    ws_full = _prepare_workspace(project, ws_full_parent / "workspace", deep_diff, copy_all=True)
    assert not (ws_full / "datasets").is_symlink()
    assert not (ws_full / "README.md").is_symlink()
    assert (ws_full / "pkg" / "sub" / "deep.py").read_text(encoding="utf-8") == new_deep
    assert (project / "pkg" / "sub" / "deep.py").read_text(encoding="utf-8") == orig_deep


@pytest.mark.parametrize(
    "alias_kind", ["absolute-directory", "relative-directory", "absolute-file"]
)
async def test_copied_workspace_never_patches_source_through_symlinks(
    tmp_path: Path, alias_kind: str
) -> None:
    project = tmp_path / "project"
    (project / "pkg").mkdir(parents=True)
    original = "VALUE = 1\n"
    source_target = project / "pkg" / "target.py"
    source_target.write_text(original, encoding="utf-8")
    if alias_kind == "absolute-file":
        (project / "alias.py").symlink_to(source_target)
        relative_target = "alias.py"
    else:
        (project / "alias").symlink_to(
            project / "pkg" if alias_kind == "absolute-directory" else "pkg",
            target_is_directory=True,
        )
        relative_target = "alias/target.py"
    spec = CampaignSpec(
        campaign_id="copied-symlinks",
        metric="score",
        direction="maximize",
        command=(
            sys.executable,
            "-c",
            f"exec(open({relative_target!r}).read()); print(f'score={{VALUE}}')",
        ),
        task_dir=str(project),
        max_trials=1,
        max_workers=1,
        apply_diff=True,
        metric_regex=r"score=([0-9]+)",
    )
    result = await LocalBackend(1).execute(
        spec,
        _make_attempt(
            Candidate(
                candidate_id="patched", diff=_unified_diff(relative_target, original, "VALUE = 2\n")
            )
        ),
    )
    if alias_kind == "absolute-directory":
        assert result.status == "failed"
        assert result.failure_class == "backend_setup"
        assert result.error is not None and "escapes copied workspace" in result.error
    else:
        assert result.status == "ok", result.error
        assert result.metrics == {"score": 2.0}
    assert source_target.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("copy_all", [False, True])
def test_workspace_excludes_open_database_and_journals(tmp_path: Path, copy_all: bool) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "target.py").write_text("VALUE = 1\n", encoding="utf-8")
    for name in ("other.db", "other.db-journal", "state.sqlite3", "state.WAL", "state.SHM"):
        (project / name).write_bytes(b"database-state")
    connection = sqlite3.connect(project / "campaign.sqlite")
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE evidence (value INTEGER)")
        connection.execute("INSERT INTO evidence VALUES (1)")
        connection.commit()
        assert (project / "campaign.sqlite-wal").exists()
        workspace = _prepare_workspace(project, tmp_path / "workspace", None, copy_all=copy_all)
        assert sorted(path.name for path in workspace.iterdir()) == ["target.py"]
        assert connection.execute("SELECT value FROM evidence").fetchall() == [(1,)]
        with pytest.raises(ValueError, match="does not exist in workspace"):
            _prepare_workspace(
                project,
                tmp_path / "rejected",
                _unified_diff("campaign.sqlite", "old\n", "new\n"),
                copy_all=copy_all,
            )
    finally:
        connection.close()


@pytest.mark.parametrize("copy_all", [False, True])
def test_workspace_preserves_directories_with_database_suffixes(
    tmp_path: Path, copy_all: bool
) -> None:
    project = tmp_path / "project"
    fixtures_dir = project / "fixtures.db"
    fixtures_dir.mkdir(parents=True)
    original = "VALUE = 1\n"
    (fixtures_dir / "eval.py").write_text(original, encoding="utf-8")
    (fixtures_dir / "ignored.db").write_bytes(b"database-state")
    workspace = _prepare_workspace(
        project,
        tmp_path / "workspace",
        _unified_diff("fixtures.db/eval.py", original, "VALUE = 2\n"),
        copy_all=copy_all,
    )
    assert (workspace / "fixtures.db" / "eval.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert not (workspace / "fixtures.db" / "ignored.db").exists()
    assert (fixtures_dir / "eval.py").read_text(encoding="utf-8") == original


async def test_apply_diff_enabled_via_backend_options(tmp_path: Path) -> None:
    (tmp_path / "script.py").write_text("VALUE = 1\nprint(f'score={VALUE}')\n", encoding="utf-8")
    diff = _unified_diff(
        "script.py",
        "VALUE = 1\nprint(f'score={VALUE}')\n",
        "VALUE = 9\nprint(f'score={VALUE}')\n",
    )
    spec = CampaignSpec(
        campaign_id="opt-diff",
        metric="score",
        direction="maximize",
        command=(sys.executable, "script.py"),
        task_dir=str(tmp_path),
        max_trials=2,
        max_workers=1,
        metric_regex=r"score=([0-9]+)",
        options={"backend": {"apply_diff": True}},
    )
    backend = local_from_spec(spec)
    result = await backend.execute(spec, _make_attempt(Candidate(candidate_id="c1", diff=diff)))
    assert result.status == "ok", result.error
    assert result.metrics == {"score": 9.0}


@pytest.mark.parametrize(
    ("bad_diff", "expected_fragment"),
    [
        (
            "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-does_not_exist = 1\n+x = 2\n",
            "does not match base file",
        ),
        (
            "--- a/missing.py\n+++ b/missing.py\n@@ -1,1 +1,1 @@\n-a\n+b\n",
            "does not exist in workspace",
        ),
        (
            "--- a/../escape.py\n+++ b/../escape.py\n@@ -1,1 +1,1 @@\n-a\n+b\n",
            "safe relative source path",
        ),
        ("not a valid unified diff", "malformed unified diff header"),
    ],
)
async def test_apply_diff_invalid_patch_fails_cleanly(
    tmp_path: Path, bad_diff: str, expected_fragment: str
) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    spec = CampaignSpec(
        campaign_id="bad-diff",
        metric="score",
        direction="maximize",
        command=(sys.executable, "app.py"),
        task_dir=str(tmp_path),
        max_trials=1,
        max_workers=1,
        apply_diff=True,
        metric_regex=r"([0-9.]+)",
    )
    result = await LocalBackend(1).execute(
        spec, _make_attempt(Candidate(candidate_id="bad", diff=bad_diff))
    )
    assert result.status == "failed"
    assert result.failure_class == "backend_setup"
    assert result.error is not None and expected_fragment in result.error


def test_warm_backend_rejects_apply_diff(tmp_path: Path) -> None:
    spec = CampaignSpec(
        campaign_id="warm-diff",
        metric="score",
        direction="maximize",
        command=(sys.executable, "-c", "pass"),
        task_dir=str(tmp_path),
        max_trials=1,
        max_workers=1,
        apply_diff=True,
        options={"backend": {"warm": True}},
    )
    with pytest.raises(ValueError, match="WarmBackend does not support apply_diff"):
        local_from_spec(spec)


# ---------------------------------------------------------------------------
# 2. First-class metric_regex parsing (LocalBackend & WarmBackend)
# ---------------------------------------------------------------------------


async def test_metric_regex_last_match_stdout_and_stderr_and_group0(tmp_path: Path) -> None:
    # Capturing group: last match across stdout + stderr wins.
    program = (
        "import sys\n"
        "print('step 1 val_bpb: 1.4500')\n"
        "print('step 2 val_bpb: 1.1200')\n"
        "print('final val_bpb: 0.997900', file=sys.stderr)\n"
    )
    spec = CampaignSpec(
        campaign_id="regex-cap",
        metric="val_bpb",
        direction="minimize",
        command=(sys.executable, "-c", program),
        task_dir=str(tmp_path),
        max_trials=1,
        max_workers=1,
        metric_regex=r"val_bpb:\s*([0-9.eE+-]+)",
    )
    res = await LocalBackend(1).execute(spec, _make_attempt(Candidate(candidate_id="c1")))
    assert res.status == "ok", res.error
    assert res.metrics == {"val_bpb": pytest.approx(0.9979)}

    # Whole match (no capturing group -> group 0).
    spec_group0 = replace(
        spec,
        command=(sys.executable, "-c", "print('0.5'); print('1.25e-1')"),
        metric_regex=r"[0-9]+\.[0-9]+(?:e[+-]?[0-9]+)?",
    )
    res0 = await LocalBackend(1).execute(spec_group0, _make_attempt(Candidate(candidate_id="c2")))
    assert res0.status == "ok", res0.error
    assert res0.metrics == {"val_bpb": pytest.approx(0.125)}


@pytest.mark.parametrize(
    ("stdout_code", "pattern", "expected_error"),
    [
        ("print('no metric here')", r"val_bpb:\s*([0-9.]+)", "did not match"),
        ("print('val_bpb: nan')", r"val_bpb:\s*(\S+)", "non-finite"),
        ("print('val_bpb: inf')", r"val_bpb:\s*(\S+)", "non-finite"),
        ("print('val_bpb: abc')", r"val_bpb:\s*(\S+)", "not a valid float"),
    ],
)
async def test_metric_regex_missing_or_non_finite_fails_cleanly(
    tmp_path: Path, stdout_code: str, pattern: str, expected_error: str
) -> None:
    spec = CampaignSpec(
        campaign_id="regex-fail",
        metric="val_bpb",
        direction="minimize",
        command=(sys.executable, "-c", stdout_code),
        task_dir=str(tmp_path),
        max_trials=1,
        max_workers=1,
        metric_regex=pattern,
    )
    res = await LocalBackend(1).execute(spec, _make_attempt(Candidate(candidate_id="c1")))
    assert res.status == "failed"
    assert res.failure_class == "invalid_output"
    assert res.error is not None and expected_error in res.error


def test_invalid_metric_regex_rejected_early(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid metric_regex"):
        CampaignSpec(
            campaign_id="bad-regex",
            metric="loss",
            direction="minimize",
            command=("echo", "1"),
            max_trials=1,
            max_workers=1,
            metric_regex="[unclosed",
        )

    yaml_path = tmp_path / "bad.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "campaign_id": "bad-regex",
                "metric": "loss",
                "direction": "minimize",
                "command": ["echo", "1"],
                "max_trials": 1,
                "max_workers": 1,
                "candidates": [{"candidate_id": "s0"}],
                "metric_regex": "(unclosed",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid metric_regex"):
        load_spec(yaml_path)


async def test_warm_backend_metric_regex_fallback(tmp_path: Path) -> None:
    worker_script = tmp_path / "warm_regex_worker.py"
    worker_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    print('final val_bpb: 0.75', file=sys.stderr, flush=True)\n"
        "    resp = {'attempt_id': req['attempt_id'], 'status': 'ok',\n"
        "            'logs': ['step 1 val_bpb: 2.0']}\n"
        "    print(json.dumps(resp), flush=True)\n",
        encoding="utf-8",
    )
    spec = CampaignSpec(
        campaign_id="warm-regex",
        metric="val_bpb",
        direction="minimize",
        command=(sys.executable, str(worker_script)),
        task_dir=str(tmp_path),
        max_trials=1,
        max_workers=1,
        metric_regex=r"val_bpb:\s*([0-9.]+)",
    )
    async with WarmBackend(1) as backend:
        result = await backend.execute(spec, _make_attempt(Candidate(candidate_id="w1")))
    assert result.status == "ok", result.error
    assert result.metrics == {"val_bpb": pytest.approx(0.75)}


# ---------------------------------------------------------------------------
# 3. Top-level search: shorthand in YAML
# ---------------------------------------------------------------------------


def test_top_level_search_shorthand_autowires_portfolio_without_proposer(tmp_path: Path) -> None:
    eval_script = tmp_path / "eval.py"
    eval_script.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "trial = json.loads(Path(os.environ['SWARM_TRIAL']).read_text())\n"
        "x = float(trial['candidate']['params']['x'])\n"
        "score = -(x - 3.0) ** 2 + 10.0\n"
        "print(f'score: {score:.6f}')\n",
        encoding="utf-8",
    )
    spec_path = tmp_path / "campaign.yaml"
    spec_path.write_text(
        yaml.safe_dump(
            {
                "campaign_id": "search-shorthand",
                "evaluation_mode": "smoke",
                "metric": "score",
                "direction": "maximize",
                "command": [sys.executable, str(eval_script)],
                "max_trials": 5,
                "max_workers": 2,
                "metric_regex": r"score:\s*([0-9.eE+-]+)",
                "search": {
                    "space": {"x": {"low": 0.0, "high": 6.0}},
                    "operators": ["param-mutate"],
                    "replicate": False,
                },
            }
        ),
        encoding="utf-8",
    )

    loaded = load_spec(spec_path)
    assert loaded.proposer == "research_swarm.swarm.operators.config:from_spec"
    assert loaded.options["search"]["operators"] == ["param-mutate"]
    assert loaded.options["search"]["replicate"] is False

    report, code = run_campaign(spec_path, tmp_path / "queue.sqlite")
    assert code == 0
    assert report["trials"] == 5
    assert report["failed"] == 0
    assert report["selected"] is not None


def test_search_shorthand_merges_without_clobbering_options_search_and_validates(
    tmp_path: Path,
) -> None:
    spec_path = tmp_path / "merge.yaml"
    spec_path.write_text(
        yaml.safe_dump(
            {
                "campaign_id": "search-merge",
                "metric": "loss",
                "direction": "minimize",
                "command": ["echo", "1"],
                "max_trials": 2,
                "max_workers": 1,
                "search": {
                    "space": {"lr": {"low": 0.001, "high": 0.1}},
                    "replicate": True,
                },
                "options": {
                    "search": {
                        "replicate": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_spec(spec_path)
    assert loaded.options["search"]["replicate"] is False
    assert "lr" in loaded.options["search"]["space"]

    bad_path = tmp_path / "bad_search.yaml"
    bad_path.write_text(
        yaml.safe_dump(
            {
                "campaign_id": "bad-search",
                "metric": "loss",
                "direction": "minimize",
                "command": ["echo", "1"],
                "max_trials": 2,
                "max_workers": 1,
                "search": {"nonexistent_key": 42},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_spec(bad_path)


# ---------------------------------------------------------------------------
# 4. Live external-agent queue mode + 5. on_result callback hook
# ---------------------------------------------------------------------------


async def test_wait_for_candidates_picks_up_external_sqlite_submissions_until_max_trials(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "queue.sqlite"
    script = (
        "import json, os\n"
        "from pathlib import Path\n"
        "trial = json.loads(Path(os.environ['SWARM_TRIAL']).read_text())\n"
        "x = trial['candidate']['params']['x']\n"
        "print(f'score={x}')\n"
    )
    spec = CampaignSpec(
        campaign_id="live-queue",
        evaluation_mode="smoke",
        metric="score",
        direction="maximize",
        command=(sys.executable, "-c", script),
        task_dir=str(tmp_path),
        max_trials=2,
        max_workers=1,
        proposer="queue",
        wait_for_candidates=True,
        poll_interval_seconds=0.05,
        metric_regex=r"score=([0-9.]+)",
    )
    store = SQLiteStore(db_path)
    backend = LocalBackend(1)
    worker = WorkerLoop(store, backend, "w-1")

    observed_events: list[tuple[str, float | None, int, int]] = []

    def on_result(
        result: Result, incumbent: Ranked | None, completed: int, max_trials: int
    ) -> None:
        observed_events.append(
            (
                result.attempt.trial.candidate.candidate_id,
                incumbent.score if incumbent else None,
                completed,
                max_trials,
            )
        )

    loop = SwarmLoop(spec, store, backend, worker, proposer=QueueProposer(), on_result=on_result)

    async def external_agent() -> None:
        # Submit from an independent SQLiteStore connection after the loop is already polling.
        await asyncio.sleep(0.12)
        ext_store = SQLiteStore(db_path)
        ext_store.submit(
            Trial(
                trial_id="ext-1",
                campaign_id=spec.campaign_id,
                candidate=Candidate(candidate_id="ext-c1", params={"x": 3}, operator="external"),
                seed=0,
                fidelity=1.0,
            )
        )
        await asyncio.sleep(0.12)
        ext_store.submit(
            Trial(
                trial_id="ext-2",
                campaign_id=spec.campaign_id,
                candidate=Candidate(candidate_id="ext-c2", params={"x": 8}, operator="external"),
                seed=0,
                fidelity=1.0,
            )
        )

    run_task = asyncio.create_task(loop.run())
    agent_task = asyncio.create_task(external_agent())
    summary = await asyncio.wait_for(run_task, timeout=10.0)
    await agent_task

    assert summary.reason == "trial_limit"
    assert summary.trials == 2
    assert summary.attempts == 2
    assert summary.selected is not None
    assert summary.selected.score == pytest.approx(8.0)
    assert observed_events == [
        ("ext-c1", 3.0, 1, 2),
        ("ext-c2", 8.0, 2, 2),
    ]


def test_proposer_queue_shorthand_via_run_campaign_stops_at_target_and_fires_on_result(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "campaign.sqlite"
    script = (
        "import json, os\n"
        "from pathlib import Path\n"
        "trial = json.loads(Path(os.environ['SWARM_TRIAL']).read_text())\n"
        "loss = trial['candidate']['params']['loss']\n"
        "print(f'val_loss: {loss}')\n"
    )
    spec_path = tmp_path / "queue_campaign.yaml"
    spec_path.write_text(
        yaml.safe_dump(
            {
                "campaign_id": "queue-target",
                "evaluation_mode": "smoke",
                "metric": "val_loss",
                "direction": "minimize",
                "command": [sys.executable, "-c", script],
                "max_trials": 5,
                "max_workers": 1,
                "proposer": "queue",
                "poll_interval_seconds": 0.05,
                "target": 0.5,
                "metric_regex": r"val_loss:\s*([0-9.]+)",
            }
        ),
        encoding="utf-8",
    )

    callbacks: list[dict[str, Any]] = []

    def on_result(
        result: Result, incumbent: Ranked | None, completed: int, max_trials: int
    ) -> None:
        callbacks.append(
            {
                "candidate_id": result.attempt.trial.candidate.candidate_id,
                "score": result.metrics.get("val_loss"),
                "incumbent": incumbent.score if incumbent else None,
                "completed": completed,
                "max_trials": max_trials,
            }
        )

    def submit_from_second_connection() -> None:
        # Wait until campaign is created in SQLite by run_campaign.
        deadline = time.monotonic() + 5.0
        while not db_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        ext_store = SQLiteStore(db_path)
        for trial_id, cid, loss in (("q-1", "cand-1", 1.2), ("q-2", "cand-2", 0.4)):
            # Wait briefly so campaign registration has definitely committed.
            for _ in range(50):
                try:
                    ext_store.submit(
                        Trial(
                            trial_id=trial_id,
                            campaign_id="queue-target",
                            candidate=Candidate(candidate_id=cid, params={"loss": loss}),
                            seed=0,
                            fidelity=1.0,
                        )
                    )
                    break
                except Exception:
                    time.sleep(0.02)
            time.sleep(0.15)

    feeder = threading.Thread(target=submit_from_second_connection, daemon=True)
    feeder.start()
    report, code = run_campaign(spec_path, db_path, on_result=on_result)
    feeder.join(timeout=5.0)

    assert code == 0
    assert report["reason"] == "target"
    assert report["trials"] == 2
    assert report["selected"]["score"] == pytest.approx(0.4)
    assert callbacks == [
        {
            "candidate_id": "cand-1",
            "score": 1.2,
            "incumbent": 1.2,
            "completed": 1,
            "max_trials": 5,
        },
        {
            "candidate_id": "cand-2",
            "score": 0.4,
            "incumbent": 0.4,
            "completed": 2,
            "max_trials": 5,
        },
    ]


async def test_wait_for_candidates_exits_cleanly_on_time_limit(tmp_path: Path) -> None:
    db_path = tmp_path / "timeout.sqlite"
    spec = CampaignSpec(
        campaign_id="queue-timeout",
        evaluation_mode="smoke",
        metric="score",
        direction="maximize",
        command=(sys.executable, "-c", "print(1)"),
        task_dir=str(tmp_path),
        max_trials=3,
        max_workers=1,
        proposer="queue",
        wait_for_candidates=True,
        poll_interval_seconds=0.03,
        max_hours=0.15 / 3600.0,
        metric_regex=r"([0-9]+)",
    )
    store = SQLiteStore(db_path)
    backend = LocalBackend(1)
    worker = WorkerLoop(store, backend, "w-timeout")
    summary = await asyncio.wait_for(SwarmLoop(spec, store, backend, worker).run(), timeout=5.0)
    assert summary.reason == "time_limit"
    assert summary.trials == 0


async def test_on_result_fires_only_for_newly_observed_results_on_resume(tmp_path: Path) -> None:
    db_path = tmp_path / "resume.sqlite"
    script = (
        "import json, os\n"
        "from pathlib import Path\n"
        "trial = json.loads(Path(os.environ['SWARM_TRIAL']).read_text())\n"
        "print(f\"score={trial['candidate']['params']['v']}\")\n"
    )
    spec = CampaignSpec(
        campaign_id="resume-cb",
        evaluation_mode="smoke",
        metric="score",
        direction="maximize",
        command=(sys.executable, "-c", script),
        task_dir=str(tmp_path),
        max_trials=2,
        max_workers=1,
        candidates=(Candidate(candidate_id="first", params={"v": 5}),),
        metric_regex=r"score=([0-9.]+)",
    )
    store = SQLiteStore(db_path)
    backend = LocalBackend(1)
    worker = WorkerLoop(store, backend, "w-resume")

    first_seen: list[tuple[str, int, int]] = []
    summary1 = await SwarmLoop(
        spec,
        store,
        backend,
        worker,
        on_result=lambda r, _inc, done, total: first_seen.append(
            (r.attempt.trial.candidate.candidate_id, done, total)
        ),
    ).run()
    assert summary1.trials == 1
    assert first_seen == [("first", 1, 2)]

    # Re-run with an externally queued second trial: callback must only fire for the new trial.
    store.submit(
        Trial(
            trial_id="second-trial",
            campaign_id=spec.campaign_id,
            candidate=Candidate(candidate_id="second", params={"v": 9}),
            seed=0,
            fidelity=1.0,
        )
    )
    second_seen: list[tuple[str, float | None, int, int]] = []
    summary2 = await SwarmLoop(
        spec,
        store,
        backend,
        worker,
        on_result=lambda r, inc, done, total: second_seen.append(
            (r.attempt.trial.candidate.candidate_id, inc.score if inc else None, done, total)
        ),
    ).run(retry_exhausted=True)
    assert summary2.trials == 2
    assert second_seen == [("second", 9.0, 2, 2)]
