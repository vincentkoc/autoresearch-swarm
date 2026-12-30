"""Real HTTP and subprocess integration tests for opt-in shared service mode."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import psutil
import pytest
import uvicorn

import research_swarm
from research_swarm.cli import main as cli_main
from research_swarm.client import ResearchClient
from research_swarm.service.app import service_app
from research_swarm.service.config import (
    ProjectProfile,
    RunnerProfile,
    ServiceConfig,
    load_service_config,
)
from research_swarm.service.registry import ServiceRegistry
from research_swarm.service.staging import stage_campaign_workspace
from research_swarm.service.supervisor import CampaignSupervisor
from research_swarm.swarm.command import run_spec
from research_swarm.swarm.files import CampaignFiles
from research_swarm.swarm.interfaces import CampaignSpec, Candidate
from research_swarm.swarm.store import SQLiteStore

SRC_ROOT = str(Path(research_swarm.__file__).resolve().parent.parent)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_token(path: Path, value: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="ascii")
    os.chmod(path, 0o600)
    return path


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    proc = subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _init_git_fixture(repo: Path, script: str) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "eval.py").write_text(script, encoding="utf-8")
    (repo / "marker.txt").write_text("original-content\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


_FAST_EVAL_SCRIPT = r"""import json, os, pathlib
trial = json.loads(pathlib.Path(os.environ["SWARM_TRIAL"]).read_text())
x = float(trial["candidate"]["params"].get("x", 0.0))
# Attempt to mutate workspace file to verify original repo is never touched.
pathlib.Path("marker.txt").write_text("mutated-in-campaign\n")
secret_seen = "SWARM_TEST_HOST_SECRET" in os.environ
metrics = {"score": -(x - 3.0) ** 2, "secret_seen": 1.0 if secret_seen else 0.0}
pathlib.Path(os.environ["SWARM_METRICS"]).write_text(json.dumps(metrics))
"""

_SLOW_EVAL_SCRIPT = r"""import json, os, pathlib, subprocess, sys, time
trial = json.loads(pathlib.Path(os.environ["SWARM_TRIAL"]).read_text())
params = trial["candidate"]["params"]
sleep_s = float(params.get("sleep", 0.0))
pid_file = params.get("pid_file")
if pid_file:
    # Spawn a grandchild process and publish its PID atomically.
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    target = pathlib.Path(pid_file)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(str(child.pid))
    tmp.replace(target)
    try:
        time.sleep(sleep_s)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
elif sleep_s > 0:
    time.sleep(sleep_s)
x = float(params.get("x", 0.0))
pathlib.Path(os.environ["SWARM_METRICS"]).write_text(json.dumps({"score": x}))
"""


@contextmanager
def _serve(config: ServiceConfig) -> Iterator[tuple[str, CampaignSupervisor]]:
    port = _free_port()
    supervisor = CampaignSupervisor(config)
    app = service_app(config, supervisor=supervisor, manage_supervisor=True)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{url}/healthz", timeout=0.5)
            if resp.status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("Service HTTP server failed to start")
    try:
        yield url, supervisor
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _wait_for_state(
    client: ResearchClient,
    project_id: str,
    campaign_id: str,
    states: set[str],
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.campaign_status(project_id, campaign_id)
        if status["runtime_state"] in states:
            return status
        time.sleep(0.05)
    raise AssertionError(
        f"Campaign {campaign_id!r} did not reach {states} within {timeout}s "
        f"(last={client.campaign_status(project_id, campaign_id)})"
    )


def _wait_pid_file(path: Path, timeout: float = 10.0) -> psutil.Process:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text.isdigit():
                try:
                    proc = psutil.Process(int(text))
                    if proc.is_running():
                        proc.create_time()
                        return proc
                except psutil.NoSuchProcess:
                    pass
        time.sleep(0.05)
    raise AssertionError(f"Grandchild PID file {path} never appeared")


def _assert_dead(proc: psutil.Process, timeout: float = 5.0) -> None:
    try:
        created = proc.create_time()
    except psutil.NoSuchProcess:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            current = psutil.Process(proc.pid)
            if current.create_time() != created or current.status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:
            return
        time.sleep(0.05)
    raise AssertionError(f"Process {proc.pid} remained alive after {timeout}s")


def _build_two_project_config(
    tmp_path: Path,
    *,
    alpha_script: str = _FAST_EVAL_SCRIPT,
    beta_script: str = _FAST_EVAL_SCRIPT,
    max_active_global: int = 2,
    alpha_max_active: int = 1,
    alpha_cost_limit: float | None = None,
    price_per_hour: float | None = None,
) -> tuple[ServiceConfig, str, str, Path, Path, Path, Path]:
    alpha_repo = tmp_path / "repos" / "alpha"
    beta_repo = tmp_path / "repos" / "beta"
    alpha_rev = _init_git_fixture(alpha_repo, alpha_script)
    beta_rev = _init_git_fixture(beta_repo, beta_script)
    alpha_tok = _write_token(tmp_path / "tokens" / "alpha.tok", "tok-alpha-synthetic-12345")
    beta_tok = _write_token(tmp_path / "tokens" / "beta.tok", "tok-beta-synthetic-67890")
    config = ServiceConfig(
        state_dir=tmp_path / "service_state",
        max_active_campaigns=max_active_global,
        poll_interval_seconds=0.1,
        shutdown_grace_seconds=3.0,
        lease_seconds=10.0,
        runners={
            "py-cpu": RunnerProfile(
                runner_id="py-cpu",
                command=(sys.executable, "eval.py"),
                evaluation_mode="direct",
                max_workers=2,
                max_trials=20,
                max_attempts=2,
                trial_timeout_seconds=15.0,
                price_per_hour=price_per_hour,
            ),
        },
        projects={
            "alpha": ProjectProfile(
                project_id="alpha",
                workspace=alpha_repo,
                token_file=alpha_tok,
                allowed_runners=("py-cpu",),
                default_runner="py-cpu",
                max_active_campaigns=alpha_max_active,
                max_trials_limit=10,
                max_workers_limit=2,
                max_hours_limit=2.0,
                max_cost_limit=alpha_cost_limit,
                allowed_metrics=("score",),
                default_metric="score",
                default_direction="maximize",
                require_pinned_revision=True,
                require_git=True,
            ),
            "beta": ProjectProfile(
                project_id="beta",
                workspace=beta_repo,
                token_file=beta_tok,
                allowed_runners=("py-cpu",),
                default_runner="py-cpu",
                max_active_campaigns=1,
                max_trials_limit=10,
                max_workers_limit=2,
                max_hours_limit=2.0,
                allowed_metrics=("score",),
                default_metric="score",
                default_direction="maximize",
                require_pinned_revision=True,
                require_git=True,
            ),
        },
    )
    return config, alpha_rev, beta_rev, alpha_repo, beta_repo, alpha_tok, beta_tok


def test_http_campaign_lifecycle_isolation_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PYTHONPATH", SRC_ROOT)
    monkeypatch.setenv("SWARM_TEST_HOST_SECRET", "must-not-leak-to-runner")
    config, alpha_rev, beta_rev, alpha_repo, beta_repo, alpha_tok, _ = _build_two_project_config(
        tmp_path
    )
    with _serve(config) as (url, _):
        # Public health check reveals no project names or paths.
        health = httpx.get(f"{url}/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "alive", "mode": "service"}

        # Global campaign/events routes must not exist in service mode.
        assert httpx.get(f"{url}/v1/campaigns").status_code == 404
        assert httpx.get(f"{url}/v1/events").status_code == 404

        # Missing or invalid bearer token returns 401.
        assert httpx.get(f"{url}/v1/projects/alpha").status_code == 401
        assert (
            httpx.get(
                f"{url}/v1/projects/alpha", headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 401
        )

        # Cross-project token isolation returns 403.
        alpha_client = ResearchClient.connect(url, "tok-alpha-synthetic-12345")
        beta_client = ResearchClient.connect(url, "tok-beta-synthetic-67890")
        with alpha_client, beta_client:
            with pytest.raises(httpx.HTTPStatusError) as exc:
                alpha_client.project_info("beta")
            assert exc.value.response.status_code == 403

            # Reject arbitrary host command/path/import fields.
            for forbidden in ("command", "task_dir", "backend", "worker", "proposer", "options"):
                resp = httpx.post(
                    f"{url}/v1/projects/alpha/campaigns",
                    headers={"Authorization": "Bearer tok-alpha-synthetic-12345"},
                    json={
                        "campaign_id": "bad-priv",
                        "revision": alpha_rev,
                        "candidates": [{"candidate_id": "c1", "params": {"x": 1.0}}],
                        forbidden: "evil",
                    },
                )
                assert resp.status_code == 422

            # Reject out-of-budget and disallowed metric/runner requests.
            bad_req = httpx.post(
                f"{url}/v1/projects/alpha/campaigns",
                headers={"Authorization": "Bearer tok-alpha-synthetic-12345"},
                json={
                    "campaign_id": "too-big",
                    "revision": alpha_rev,
                    "max_trials": 999,
                    "candidates": [{"candidate_id": "c1", "params": {"x": 1.0}}],
                },
            )
            assert bad_req.status_code == 400
            bad_metric = httpx.post(
                f"{url}/v1/projects/alpha/campaigns",
                headers={"Authorization": "Bearer tok-alpha-synthetic-12345"},
                json={
                    "campaign_id": "bad-metric",
                    "revision": alpha_rev,
                    "metric": "not_allowed",
                    "candidates": [{"candidate_id": "c1", "params": {"x": 1.0}}],
                },
            )
            assert bad_metric.status_code == 400

            # Project info leaks no host paths or secret files.
            info = alpha_client.project_info("alpha")
            assert str(tmp_path) not in json.dumps(info)
            assert "token_file" not in info
            assert "workspace" not in info

            # Create and start same campaign_id independently in alpha and beta.
            payload = {
                "campaign_id": "shared-name",
                "revision": alpha_rev,
                "candidates": [
                    {"candidate_id": "cand-a", "params": {"x": 1.0}},
                    {"candidate_id": "cand-b", "params": {"x": 3.0}},
                ],
                "max_trials": 2,
                "max_workers": 2,
                "start": True,
            }
            created = alpha_client.create_campaign("alpha", payload, idempotency_key="key-1")
            assert created["created"] is True
            assert created["idempotent_replay"] is False
            assert str(tmp_path) not in json.dumps(created)

            # Idempotent replay returns identical record without duplicate work.
            replay = alpha_client.create_campaign("alpha", payload, idempotency_key="key-1")
            assert replay["created"] is False
            assert replay["idempotent_replay"] is True

            # Conflicting definition with same campaign_id or idempotency key returns 409.
            with pytest.raises(httpx.HTTPStatusError) as conflict:
                alpha_client.create_campaign("alpha", {**payload, "max_trials": 3})
            assert conflict.value.response.status_code == 409
            with pytest.raises(httpx.HTTPStatusError) as key_conflict:
                alpha_client.create_campaign(
                    "alpha",
                    {**payload, "campaign_id": "other-name"},
                    idempotency_key="key-1",
                )
            assert key_conflict.value.response.status_code == 409

            beta_created = beta_client.create_campaign(
                "beta",
                {
                    "campaign_id": "shared-name",
                    "revision": beta_rev,
                    "candidates": [{"candidate_id": "cand-z", "params": {"x": 0.0}}],
                    "start": False,
                },
            )
            assert beta_created["project_id"] == "beta"
            assert beta_created["runtime_state"] == "idle"

            done = _wait_for_state(alpha_client, "alpha", "shared-name", {"completed"})
            assert done["reason"] in {"exhausted", "trial_limit"}

            result = alpha_client.campaign_result("alpha", "shared-name")
            assert result["selected"]["candidate_id"] == "cand-b"
            assert result["selected"]["score"] == 0.0
            assert result["provenance"]["resolved_revision"] == alpha_rev
            assert result["provenance"]["source_kind"] == "git"
            assert str(tmp_path) not in json.dumps(result)

            # Verify host secret was stripped from child runner environment.
            trials = alpha_client.project_trials("alpha", "shared-name")
            assert len(trials["trials"]) == 2
            snap = alpha_client.project_snapshot("alpha", "shared-name")
            assert snap["recorded_selection"]["candidate_id"] == "cand-b"
            for att in snap["research"]["attempts"]["items"]:
                obs = (
                    json.loads(att["observation"])
                    if isinstance(att.get("observation"), str)
                    else att.get("observation")
                )
                if obs and "metrics" in obs:
                    assert obs["metrics"]["secret_seen"] == 0.0

            events = alpha_client.project_events("alpha", "shared-name")
            assert any(item["kind"] == "completed" for item in events["lifecycle"]["items"])

            # Beta campaign was unaffected and never started.
            assert beta_client.campaign_status("beta", "shared-name")["desired_state"] == "created"

        # Original git repos remain completely untouched.
        assert (alpha_repo / "marker.txt").read_text(encoding="utf-8") == "original-content\n"
        assert _git(alpha_repo, "status", "--porcelain") == ""
        assert _git(beta_repo, "status", "--porcelain") == ""

        # CLI remote client works against the same service.
        rc = cli_main(
            [
                "--controller",
                url,
                "--token-file",
                str(alpha_tok),
                "service",
                "result",
                "alpha",
                "shared-name",
            ]
        )
        assert rc == 0
        cli_out = json.loads(capsys.readouterr().out)
        assert cli_out["selected"]["candidate_id"] == "cand-b"


def test_local_mode_remains_independent(tmp_path: Path) -> None:
    task_dir = tmp_path / "local_task"
    task_dir.mkdir()
    (task_dir / "eval.py").write_text(_FAST_EVAL_SCRIPT, encoding="utf-8")
    (task_dir / "marker.txt").write_text("local\n", encoding="utf-8")
    db = tmp_path / "local.sqlite"
    spec = CampaignSpec(
        campaign_id="local-only",
        metric="score",
        direction="maximize",
        command=(sys.executable, "eval.py"),
        task_dir=str(task_dir),
        max_trials=2,
        max_workers=1,
        evaluation_mode="direct",
        candidates=(
            Candidate(candidate_id="c1", params={"x": 2.0}),
            Candidate(candidate_id="c2", params={"x": 3.0}),
        ),
    )
    report, code = run_spec(spec, db)
    assert code == 0
    assert report["selected"]["result"]["attempt"]["trial"]["candidate"]["candidate_id"] == "c2"
    assert not (tmp_path / "service.sqlite").exists()


def test_staging_rejects_traversal_symlinks_hardlinks_and_skips_sqlite(tmp_path: Path) -> None:
    # 1. Plain directory with symlink -> rejected.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "eval.py").write_text("print('ok')\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (plain / "escape.txt").symlink_to(outside)
    tok = _write_token(tmp_path / "tok", "tok-stage-123")
    runner = RunnerProfile(runner_id="r", command=(sys.executable, "eval.py"))
    proj_plain = ProjectProfile(
        project_id="p",
        workspace=plain,
        token_file=tok,
        allowed_runners=("r",),
        require_pinned_revision=False,
    )
    with pytest.raises(ValueError, match="symlink"):
        stage_campaign_workspace(tmp_path / "state1", proj_plain, runner, "c1", None)

    # 2. Hardlink -> rejected.
    (plain / "escape.txt").unlink()
    os.link(outside, plain / "hard.txt")
    with pytest.raises(ValueError, match="hardlink"):
        stage_campaign_workspace(tmp_path / "state2", proj_plain, runner, "c1", None)

    # 3. Live SQLite/WAL/SHM files are never copied.
    (plain / "hard.txt").unlink()
    (plain / "swarm.sqlite").write_bytes(b"sqlite-data")
    (plain / "swarm.sqlite-wal").write_bytes(b"wal-data")
    (plain / "swarm.sqlite-shm").write_bytes(b"shm-data")
    staged_dir, work_dir, prov = stage_campaign_workspace(
        tmp_path / "state3", proj_plain, runner, "c1", None
    )
    assert prov["excluded_db_files"] == 3
    assert prov["source_kind"] == "directory"
    assert not (work_dir / "swarm.sqlite").exists()
    assert not (work_dir / "swarm.sqlite-wal").exists()
    assert not (work_dir / "swarm.sqlite-shm").exists()
    assert (work_dir / "eval.py").is_file()
    assert (staged_dir / "files" / "eval.py").stat().st_mode & 0o222 == 0
    # Original still intact.
    assert (plain / "swarm.sqlite-wal").is_file()

    # 4. Git commit containing a symlink -> rejected; unpinned HEAD -> rejected.
    repo = tmp_path / "git_sym"
    repo.mkdir()
    (repo / "eval.py").write_text("print('ok')\n", encoding="utf-8")
    os.symlink("/etc/passwd", repo / "badlink")
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "sym")
    sym_sha = _git(repo, "rev-parse", "HEAD")
    proj_git = ProjectProfile(
        project_id="pg",
        workspace=repo,
        token_file=tok,
        allowed_runners=("r",),
        require_pinned_revision=True,
        require_git=True,
    )
    with pytest.raises(ValueError, match="hexadecimal"):
        stage_campaign_workspace(tmp_path / "state4", proj_git, runner, "c1", "HEAD")
    with pytest.raises(ValueError, match="Unsafe archive entry"):
        stage_campaign_workspace(tmp_path / "state4", proj_git, runner, "c1", sym_sha)


def test_pause_resume_cancel_restart_and_fencing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", SRC_ROOT)
    config, alpha_rev, _, _, _, _, _ = _build_two_project_config(
        tmp_path, alpha_script=_SLOW_EVAL_SCRIPT, max_active_global=2, alpha_max_active=2
    )
    pid_pause = tmp_path / "pause_grandchild.pid"
    pid_cancel = tmp_path / "cancel_grandchild.pid"

    # First service instance: create, start, pause, verify child dead & state preserved.
    with (
        _serve(config) as (url, _),
        ResearchClient.connect(url, "tok-alpha-synthetic-12345") as client,
    ):
        client.create_campaign(
            "alpha",
            {
                "campaign_id": "pausable",
                "revision": alpha_rev,
                "max_trials": 2,
                "max_workers": 1,
                "max_attempts": 2,
                "max_hours": 1.0,
                "candidates": [
                    {
                        "candidate_id": "slow-1",
                        "params": {"sleep": 30.0, "pid_file": str(pid_pause), "x": 1.0},
                    }
                ],
                "start": True,
            },
        )
        grandchild = _wait_pid_file(pid_pause)
        paused = client.pause_campaign("alpha", "pausable")
        assert paused["desired_state"] == "paused"
        assert paused["runtime_state"] == "paused"
        _assert_dead(grandchild)

        # Check original trial/deadline/cancelled attempt persisted.
        campaign_db = config.state_dir / "campaigns" / "alpha" / "pausable" / "swarm.sqlite"
        store = SQLiteStore(campaign_db)
        original_deadline = store.deadline("pausable")
        original_trials = [t.trial_id for t in store.trials("pausable")]
        assert len(original_trials) == 1
        original_results = store.results("pausable")
        assert any(r.status == "lost" and r.failure_class == "cancelled" for r in original_results)

    # Restart service: paused campaign must NOT silently restart.
    with (
        _serve(config) as (url, _),
        ResearchClient.connect(url, "tok-alpha-synthetic-12345") as client,
    ):
        time.sleep(0.4)
        st = client.campaign_status("alpha", "pausable")
        assert st["desired_state"] == "paused"
        assert st["runtime_state"] == "paused"

        # Cancel flow: start another slow campaign, cancel, verify terminal & no restart.
        client.create_campaign(
            "alpha",
            {
                "campaign_id": "cancellable",
                "revision": alpha_rev,
                "max_trials": 2,
                "max_workers": 1,
                "max_attempts": 2,
                "candidates": [
                    {
                        "candidate_id": "slow-c",
                        "params": {"sleep": 30.0, "pid_file": str(pid_cancel), "x": 2.0},
                    }
                ],
                "start": True,
            },
        )
        cancel_gc = _wait_pid_file(pid_cancel)
        cancelled = client.cancel_campaign("alpha", "cancellable")
        assert cancelled["desired_state"] == "cancelled"
        assert cancelled["runtime_state"] == "cancelled"
        _assert_dead(cancel_gc)

        with pytest.raises(httpx.HTTPStatusError) as exc_start:
            client.start_campaign("alpha", "cancellable")
        assert exc_start.value.response.status_code == 409
        with pytest.raises(httpx.HTTPStatusError) as exc_resume:
            client.resume_campaign("alpha", "cancellable")
        assert exc_resume.value.response.status_code == 409
        with pytest.raises(httpx.HTTPStatusError) as exc_cand:
            client.submit_project_candidate(
                "alpha", "cancellable", {"candidate_id": "late", "params": {"x": 1.0}}
            )
        assert exc_cand.value.response.status_code == 409

        # Resume paused campaign and verify preserved trial ID & deadline.
        # Use a fast candidate submitted? Wait: slow-1 sleeps 30s; we instead check
        # deadline stayed identical and trial_id stayed identical during active resume,
        # then pause cleanly.
        resumed = client.resume_campaign("alpha", "pausable")
        assert resumed["desired_state"] == "running"
        time.sleep(0.4)
        # Restart server while pausable is INTENDED running.

    # Third service instance: recovers intended running campaign & never restarts cancelled.
    with (
        _serve(config) as (url, _),
        ResearchClient.connect(url, "tok-alpha-synthetic-12345") as client,
    ):
        time.sleep(0.4)
        assert client.campaign_status("alpha", "cancellable")["desired_state"] == "cancelled"
        assert client.campaign_status("alpha", "pausable")["desired_state"] == "running"
        assert store.deadline("pausable") == original_deadline
        assert [t.trial_id for t in store.trials("pausable")] == original_trials
        client.cancel_campaign("alpha", "pausable")

    # Verify fenced lease ownership directly against ServiceRegistry.
    reg = ServiceRegistry(config.registry_db)
    rec, _ = reg.create(
        project_id="alpha",
        campaign_id="lease-test",
        idempotency_key=None,
        request_digest="abc",
        runner_id="py-cpu",
        start=True,
        campaign_db=tmp_path / "lease.sqlite",
        staged_dir=tmp_path,
        workspace_dir=tmp_path,
        provenance={"resolved_revision": alpha_rev},
        spec_dict={},
        requested={},
    )
    assert rec["desired_state"] == "running"
    claimed_a = reg.claim_next(
        "sup-a", global_max=1, project_limits={"alpha": 1}, lease_seconds=5.0
    )
    assert claimed_a is not None
    _, gen_a = claimed_a
    # Second supervisor cannot double-claim.
    assert (
        reg.claim_next("sup-b", global_max=2, project_limits={"alpha": 2}, lease_seconds=5.0)
        is None
    )
    # Wrong owner or stale generation cannot renew or complete.
    assert not reg.renew_lease("alpha", "lease-test", "sup-b", gen_a, 5.0)
    assert not reg.renew_lease("alpha", "lease-test", "sup-a", gen_a - 1, 5.0)
    assert not reg.complete_run(
        "alpha",
        "lease-test",
        "sup-b",
        gen_a,
        status="completed",
        exit_code=0,
        reason="ok",
        error=None,
        selected_trial_id=None,
        summary=None,
    )
    assert reg.renew_lease("alpha", "lease-test", "sup-a", gen_a, 5.0)


def test_budget_limit_stops_campaign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", SRC_ROOT)
    config, alpha_rev, _, _, _, _, _ = _build_two_project_config(
        tmp_path, alpha_script=_FAST_EVAL_SCRIPT, alpha_cost_limit=0.0, price_per_hour=100.0
    )
    with (
        _serve(config) as (url, _),
        ResearchClient.connect(url, "tok-alpha-synthetic-12345") as client,
    ):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            client.create_campaign(
                "alpha",
                {
                    "campaign_id": "over-budget",
                    "revision": alpha_rev,
                    "max_cost": 1.0,
                    "candidates": [{"candidate_id": "c1", "params": {"x": 1.0}}],
                },
            )
        assert exc.value.response.status_code == 400
        client.create_campaign(
            "alpha",
            {
                "campaign_id": "zero-budget",
                "revision": alpha_rev,
                "max_trials": 2,
                "max_cost": 0.0,
                "candidates": [{"candidate_id": "c1", "params": {"x": 1.0}}],
                "start": True,
            },
        )
        done = _wait_for_state(client, "alpha", "zero-budget", {"completed", "failed"})
        assert done["reason"] in {"cost_limit", "dispatch_unavailable"}
        budget = client.project_budget("alpha", "zero-budget")
        assert budget["measured_cost"] == 0.0
        assert budget["pending_estimate"] == 0.0
        assert budget["attempts"] == 0


def test_scoped_artifact_retrieval_and_isolation(tmp_path: Path) -> None:
    config, alpha_rev, beta_rev, _, _, _, _ = _build_two_project_config(tmp_path)
    with _serve(config) as (url, _):
        alpha_client = ResearchClient.connect(url, "tok-alpha-synthetic-12345")
        beta_client = ResearchClient.connect(url, "tok-beta-synthetic-67890")
        with alpha_client, beta_client:
            alpha_client.create_campaign(
                "alpha",
                {
                    "campaign_id": "art-a",
                    "revision": alpha_rev,
                    "candidates": [{"candidate_id": "c1", "params": {"x": 1.0}}],
                },
            )
            beta_client.create_campaign(
                "beta",
                {
                    "campaign_id": "art-b",
                    "revision": beta_rev,
                    "candidates": [{"candidate_id": "c1", "params": {"x": 1.0}}],
                },
            )
            alpha_db = config.state_dir / "campaigns" / "alpha" / "art-a" / "swarm.sqlite"
            beta_db = config.state_dir / "campaigns" / "beta" / "art-b" / "swarm.sqlite"
            src_a = tmp_path / "artifact-a.bin"
            src_b = tmp_path / "artifact-b.bin"
            src_a.write_bytes(b"alpha-artifact-bytes")
            src_b.write_bytes(b"beta-secret-artifact")
            ref_a = CampaignFiles(alpha_db).put(src_a, media_type="application/octet-stream")
            ref_b = CampaignFiles(beta_db).put(src_b, media_type="application/octet-stream")

            listed = alpha_client.campaign_artifacts("alpha", "art-a")
            assert [item["id"] for item in listed["items"]] == [ref_a.id]

            dest = tmp_path / "downloaded-a.bin"
            meta = alpha_client.download_campaign_artifact("alpha", "art-a", ref_a.id, dest)
            assert meta["sha256"] == hashlib.sha256(b"alpha-artifact-bytes").hexdigest()
            assert dest.read_bytes() == b"alpha-artifact-bytes"

            # Cross-campaign and cross-project artifact access denied.
            with pytest.raises(httpx.HTTPStatusError) as exc_cross:
                alpha_client.download_campaign_artifact(
                    "alpha", "art-a", ref_b.id, tmp_path / "cross.bin"
                )
            assert exc_cross.value.response.status_code == 404
            with pytest.raises(httpx.HTTPStatusError) as exc_proj:
                alpha_client.download_campaign_artifact(
                    "beta", "art-b", ref_b.id, tmp_path / "cross-p.bin"
                )
            assert exc_proj.value.response.status_code == 403


def test_supervisor_sigkill_cleans_up_grandchild_via_owner_socket(tmp_path: Path) -> None:
    config, alpha_rev, _, _, _, _, _ = _build_two_project_config(
        tmp_path, alpha_script=_SLOW_EVAL_SCRIPT
    )
    pid_file = tmp_path / "sigkill_gc.pid"
    yaml_cfg = tmp_path / "service.yaml"
    yaml_cfg.write_text(
        json.dumps(
            {
                "state_dir": str(config.state_dir),
                "poll_interval_seconds": 0.1,
                "shutdown_grace_seconds": 2.0,
                "lease_seconds": 10.0,
                "runners": {
                    "py-cpu": {
                        "command": [sys.executable, "eval.py"],
                        "evaluation_mode": "direct",
                        "max_workers": 1,
                        "max_trials": 2,
                        "max_attempts": 2,
                    }
                },
                "projects": {
                    "alpha": {
                        "workspace": str(config.projects["alpha"].workspace),
                        "token_file": str(config.projects["alpha"].token_file),
                        "allowed_runners": ["py-cpu"],
                        "default_metric": "score",
                        "default_direction": "maximize",
                        "require_pinned_revision": True,
                        "require_git": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_service_config(yaml_cfg)
    assert loaded.projects["alpha"].project_id == "alpha"

    port = _free_port()
    env = {**os.environ, "PYTHONPATH": SRC_ROOT}
    server_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "research_swarm",
            "serve",
            "--service-config",
            str(yaml_cfg),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/healthz", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            raise AssertionError("Service subprocess did not start")

        with ResearchClient.connect(url, "tok-alpha-synthetic-12345") as client:
            client.create_campaign(
                "alpha",
                {
                    "campaign_id": "crash-test",
                    "revision": alpha_rev,
                    "candidates": [
                        {
                            "candidate_id": "gc-1",
                            "params": {"sleep": 60.0, "pid_file": str(pid_file), "x": 1.0},
                        }
                    ],
                    "start": True,
                },
            )
        grandchild = _wait_pid_file(pid_file, timeout=20.0)
        # Hard-kill supervisor: _process_guard owner-socket EOF must reap the whole group.
        os.kill(server_proc.pid, signal.SIGKILL)
        server_proc.wait(timeout=10)
        _assert_dead(grandchild, timeout=10.0)
    finally:
        if server_proc.poll() is None:
            server_proc.kill()
            server_proc.wait(timeout=5)


def test_service_config_security_and_cli_flag_rejection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "eval.py").write_text("print('ok')\n", encoding="utf-8")
    tok_a = _write_token(tmp_path / "a.tok", "same-token-value")
    tok_b = _write_token(tmp_path / "b.tok", "same-token-value")
    cfg = tmp_path / "dup.yaml"
    cfg.write_text(
        json.dumps(
            {
                "state_dir": str(tmp_path / "state"),
                "runners": {"r": {"command": [sys.executable, "eval.py"]}},
                "projects": {
                    "a": {
                        "workspace": str(repo),
                        "token_file": str(tok_a),
                        "allowed_runners": ["r"],
                    },
                    "b": {
                        "workspace": str(repo),
                        "token_file": str(tok_b),
                        "allowed_runners": ["r"],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="distinct bearer tokens"):
        load_service_config(cfg)

    # Broad token file permissions (0o644) must be rejected.
    os.chmod(tok_a, 0o644)
    os.chmod(tok_b, 0o600)
    tok_b.write_text("different-token-value\n", encoding="ascii")
    with pytest.raises(Exception, match="broad permissions"):
        load_service_config(cfg)

    # Forbidden env allowlist variable rejected.
    os.chmod(tok_a, 0o600)
    with pytest.raises(ValueError, match="cannot be forwarded"):
        RunnerProfile(
            runner_id="bad-env",
            command=(sys.executable, "eval.py"),
            env_allowlist=("LD_PRELOAD",),
        )

    # Mixing --service-config with --db must fail cleanly.
    rc = cli_main(["serve", "--service-config", str(cfg), "--db", str(tmp_path / "x.sqlite")])
    assert rc == 2


def test_registry_resume_blocks_while_stopping_and_fences_same_owner_release(
    tmp_path: Path,
) -> None:
    from research_swarm.service.registry import RegistryConflict

    reg = ServiceRegistry(tmp_path / "service.sqlite")
    reg.create(
        project_id="alpha",
        campaign_id="fence-test",
        idempotency_key=None,
        request_digest="d1",
        runner_id="py-cpu",
        start=True,
        campaign_db=tmp_path / "swarm.sqlite",
        staged_dir=tmp_path / "staged",
        workspace_dir=tmp_path / "workspace",
        provenance={"resolved_revision": "abcdef1"},
        spec_dict={"campaign_id": "fence-test"},
        requested={"campaign_id": "fence-test"},
    )
    claimed = reg.claim_next("sup-a", global_max=2, project_limits={"alpha": 2}, lease_seconds=30.0)
    assert claimed is not None
    _, gen1 = claimed
    assert reg.mark_running("alpha", "fence-test", "sup-a", gen1, 1234, 30.0)

    # Pause while runner still holds a live lease -> runtime_state='stopping'.
    paused = reg.request_pause("alpha", "fence-test")
    assert paused["runtime_state"] == "stopping"
    with pytest.raises(RegistryConflict, match="still stopping"):
        reg.request_resume("alpha", "fence-test")

    # Once the runner unwinds and releases its lease, resume succeeds cleanly.
    reg.release_after_stop(
        "alpha", "fence-test", "sup-a", generation=gen1, for_shutdown=False, exit_code=0
    )
    resumed = reg.request_resume("alpha", "fence-test")
    assert resumed["desired_state"] == "running"
    claimed2 = reg.claim_next(
        "sup-a", global_max=2, project_limits={"alpha": 2}, lease_seconds=30.0
    )
    assert claimed2 is not None
    _, gen2 = claimed2
    assert gen2 > gen1
    assert reg.mark_running("alpha", "fence-test", "sup-a", gen2, 5678, 30.0)

    # Stale release from the same supervisor's earlier generation must not clear gen2.
    reg.release_after_stop(
        "alpha", "fence-test", "sup-a", generation=gen1, for_shutdown=False, exit_code=0
    )
    current = reg.get("alpha", "fence-test")
    assert current["owner_id"] == "sup-a"
    assert current["generation"] == gen2
    assert current["runtime_state"] == "running"


def test_staging_preserves_distinct_commit_revision_on_identical_tree(tmp_path: Path) -> None:
    config, rev1, _, _, _, _, _ = _build_two_project_config(tmp_path)
    repo = config.projects["alpha"].workspace
    # Create an empty commit with a different SHA but identical file tree.
    _git(repo, "commit", "--allow-empty", "-m", "empty-second-commit")
    rev2 = _git(repo, "rev-parse", "HEAD")
    assert rev2 != rev1

    project = config.projects["alpha"]
    runner = config.runners["py-cpu"]
    snap1, _, prov1 = stage_campaign_workspace(config.state_dir, project, runner, "cmp-1", rev1)
    snap2, _, prov2 = stage_campaign_workspace(config.state_dir, project, runner, "cmp-2", rev2)
    assert snap1 == snap2
    assert prov1["resolved_revision"] == rev1
    assert prov2["resolved_revision"] == rev2
    assert prov1["manifest_digest"] == prov2["manifest_digest"]


def test_admin_token_lists_and_accesses_all_projects_while_preserving_isolation(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    config, alpha_rev, beta_rev, _, _, _, _ = _build_two_project_config(tmp_path)
    admin_token = "tok-admin-synthetic-99999"
    admin_token_file = _write_token(tmp_path / "tokens" / "admin.token", admin_token)
    admin_cfg = config.model_copy(update={"admin_token_file": admin_token_file})
    app = service_app(admin_cfg, manage_supervisor=False)

    with TestClient(app) as http:
        assert http.get("/v1/projects").status_code == 401
        assert (
            http.get(
                "/v1/projects", headers={"Authorization": "Bearer tok-alpha-synthetic-12345"}
            ).status_code
            == 403
        )

        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        listed = http.get("/v1/projects", headers=admin_headers)
        assert listed.status_code == 200
        assert listed.headers["cache-control"] == "no-store"
        projects = listed.json()["projects"]
        assert [item["project_id"] for item in projects] == ["alpha", "beta"]
        assert str(tmp_path) not in listed.text
        assert admin_token not in listed.text

        assert (
            http.post(
                "/v1/projects/alpha/campaigns",
                headers={"Authorization": "Bearer tok-alpha-synthetic-12345"},
                json={
                    "campaign_id": "a-camp",
                    "revision": alpha_rev,
                    "candidates": [{"candidate_id": "seed-a", "params": {"x": 1.0}}],
                    "start": False,
                },
            ).status_code
            == 201
        )
        assert (
            http.post(
                "/v1/projects/beta/campaigns",
                headers={"Authorization": "Bearer tok-beta-synthetic-67890"},
                json={
                    "campaign_id": "b-camp",
                    "revision": beta_rev,
                    "candidates": [{"candidate_id": "seed-b", "params": {"x": 2.0}}],
                    "start": False,
                },
            ).status_code
            == 201
        )

        a_list = http.get("/v1/projects/alpha/campaigns", headers=admin_headers)
        b_list = http.get("/v1/projects/beta/campaigns", headers=admin_headers)
        assert a_list.status_code == 200
        assert [c["campaign_id"] for c in a_list.json()["items"]] == ["a-camp"]
        assert b_list.status_code == 200
        assert [c["campaign_id"] for c in b_list.json()["items"]] == ["b-camp"]
        assert http.get("/v1/projects/missing", headers=admin_headers).status_code == 404

        assert (
            http.get(
                "/v1/projects/beta/campaigns",
                headers={"Authorization": "Bearer tok-alpha-synthetic-12345"},
            ).status_code
            == 403
        )


def test_admin_token_must_be_distinct_and_optional(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    config, _, _, _, _, _, _ = _build_two_project_config(tmp_path)
    with TestClient(service_app(config, manage_supervisor=False)) as http:
        assert http.get("/v1/projects").status_code == 401
        assert (
            http.get(
                "/v1/projects", headers={"Authorization": "Bearer tok-alpha-synthetic-12345"}
            ).status_code
            == 403
        )

    dup_file = _write_token(tmp_path / "tokens" / "dup-admin.token", "tok-alpha-synthetic-12345")
    dup_cfg = config.model_copy(update={"admin_token_file": dup_file})
    with pytest.raises(ValueError, match="Admin bearer token must be distinct"):
        service_app(dup_cfg, manage_supervisor=False)

    # load_service_config resolves relative admin_token_file paths cleanly.
    admin_file = _write_token(tmp_path / "tokens" / "admin.token", "tok-admin-yaml-77777")
    cfg_yaml = tmp_path / "service.yaml"
    cfg_yaml.write_text(
        "state_dir: ./state\n"
        "admin_token_file: ./tokens/admin.token\n"
        "runners:\n"
        "  py-cpu:\n"
        "    command: ['python3', 'eval.py']\n"
        "projects:\n"
        "  alpha:\n"
        f"    workspace: {config.projects['alpha'].workspace}\n"
        f"    token_file: {config.projects['alpha'].token_file}\n"
        "    allowed_runners: ['py-cpu']\n",
        encoding="utf-8",
    )
    loaded = load_service_config(cfg_yaml)
    assert loaded.admin_token_file == admin_file.resolve()


def test_extend_reopen_after_restart_without_replaying_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", SRC_ROOT)
    config, rev, *_ = _build_two_project_config(tmp_path)
    token = "tok-alpha-synthetic-12345"
    payload = {
        "campaign_id": "climb",
        "revision": rev,
        "search_space": {"x": [1, 2, 3]},
        "max_trials": 1,
        "max_hours": 1.0,
        "max_workers": 1,
        "start": True,
    }
    with _serve(config) as (url, _), ResearchClient.connect(url, token) as client:
        client.create_campaign("alpha", payload, idempotency_key="climb-1")
        first = _wait_for_state(client, "alpha", "climb", {"completed"})
        assert first["reason"] == "trial_limit"
        store = SQLiteStore(config.state_dir / "campaigns" / "alpha" / "climb" / "swarm.sqlite")
        results = store.results("climb")
        deadline = store.deadline("climb")
        assert deadline is not None and len(results) == 1
        endpoint = f"{url}/v1/projects/alpha/campaigns/climb/extend"
        assert httpx.post(endpoint, json={"max_trials": 3}).status_code == 401
        with httpx.Client(headers={"Authorization": f"Bearer {token}"}) as http:
            for invalid, status in [
                ({}, 400),
                ({"max_trials": None}, 400),
                ({"max_hours": 2}, 409),
                ({"max_trials": 11}, 400),
                ({"unlimited_trials": True}, 400),
                ({"max_trials": 2, "unlimited_hours": True}, 400),
                ({"max_trials": 2, "unlimited_trials": True}, 400),
                ({"max_trials": 2, "max_cost": 5}, 422),
            ]:
                assert http.post(endpoint, json=invalid).status_code == status
            change = {"max_trials": 3, "max_hours": 2.0}
            staged = http.post(endpoint, json=change).raise_for_status().json()
            assert staged["runtime_state"] == "paused"
            assert staged["budget"] == change
            assert staged["generation"] == first["generation"] + 1
            assert http.post(endpoint, json=change).json() == staged
            assert http.post(endpoint, json={"max_trials": 2}).status_code == 409
        replay = client.create_campaign("alpha", payload, idempotency_key="climb-1")
        assert replay["idempotent_replay"] and replay["budget"] == change
        assert replay["request"]["max_trials"] == 1

    with _serve(config) as (url, _), ResearchClient.connect(url, token) as client:
        assert client.campaign_status("alpha", "climb")["desired_state"] == "paused"
        assert store.results("climb") == results
        client.resume_campaign("alpha", "climb")
        final = _wait_for_state(client, "alpha", "climb", {"completed", "failed"})
        assert final["reason"] == "trial_limit", final
        assert final["summary"]["trials"] == 3
        assert store.deadline("climb") == pytest.approx(deadline + 3600, abs=0.001, rel=0)
        assert len(store.results("climb")) == 3
        assert store.results("climb")[:1] == results


def test_reopen_elapsed_deadline_as_uncapped_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", SRC_ROOT)
    config, rev, *_ = _build_two_project_config(tmp_path)
    config.projects["alpha"] = config.projects["alpha"].model_copy(
        update={"max_trials_limit": None, "max_hours_limit": None}
    )
    token = "tok-alpha-synthetic-12345"
    with _serve(config) as (url, _), ResearchClient.connect(url, token) as client:
        client.create_campaign(
            "alpha",
            {
                "campaign_id": "clock",
                "revision": rev,
                "max_hours": 0.000001,
                "max_trials": 1,
                "max_workers": 1,
                "search_space": {"x": [1, 2]},
            },
        )
        client.start_campaign("alpha", "clock")
        expired = _wait_for_state(client, "alpha", "clock", {"completed", "failed"})
        assert expired["reason"] == "time_limit"
        assert expired["summary"]["trials"] == 0
        extended = client.extend_campaign(
            "alpha",
            "clock",
            {
                "unlimited_trials": True,
                "unlimited_hours": True,
            },
        )
        assert extended["budget"] == {"max_trials": None, "max_hours": None}
        client.resume_campaign("alpha", "clock")
        done = _wait_for_state(client, "alpha", "clock", {"completed", "failed"})
        assert done["reason"] == "exhausted", done
        assert done["summary"]["trials"] == 2
        with pytest.raises(httpx.HTTPStatusError) as conflict:
            client.extend_campaign("alpha", "clock", {"unlimited_hours": True})
        assert conflict.value.response.status_code == 409
