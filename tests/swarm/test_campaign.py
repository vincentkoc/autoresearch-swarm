"""Exercise the installed CLI with eight overlapping CPU bigram processes."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from research_swarm.swarm.interfaces import Candidate, Trial
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from tests.paths import REPO_ROOT

BIGRAM = REPO_ROOT / "examples" / "cpu_bigram"


def test_run_reports_held_out_score_without_another_panel_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research_swarm.swarm.command import run_campaign

    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(REPO_ROOT), os.getenv("PYTHONPATH", "")]))
    spec = yaml.safe_load((REPO_ROOT / "benchmarks" / "program.yaml").read_text())
    spec.update(
        task_dir=".",
        command=[sys.executable, "-m", "benchmarks.trial", "program", "--protocol", "v2"],
        max_workers=1,
    )
    spec["candidates"] = [
        {
            "candidate_id": "partial",
            "params": {
                "line1": "identity",
                "line2": "strip",
                "line3": "lower",
                "line4": "hyphenate",
            },
        }
    ]
    spec_path, queue = tmp_path / "campaign.yaml", tmp_path / "queue.sqlite"
    spec_path.write_text(yaml.safe_dump(spec))
    report, code = run_campaign(spec_path, queue)
    assert code == 0 and report["selected"]["score"] == 20 / 48
    assert report["confirmed_score"] == 14 / 48
    panel_db = next((tmp_path / ".research" / "panels").glob("*.sqlite"))
    with sqlite3.connect(panel_db) as db:
        looks = db.execute("SELECT count(*) FROM panel_looks").fetchone()
        assert run_campaign(spec_path, queue) == (report, code)
        assert db.execute("SELECT count(*) FROM panel_looks").fetchone() == looks


@pytest.mark.parametrize("device", ["cpu", "mps"])
def test_cuda_benchmark_refuses_incompatible_local_worker_before_calibration(
    tmp_path: Path, device: str
) -> None:
    from research_swarm.swarm.command import run_campaign

    spec = yaml.safe_load((REPO_ROOT / "benchmarks" / "nanogpt-cuda.yaml").read_text())
    spec.update(resource="cpu", task_dir=".", max_trials=1)
    spec["options"]["backend"]["device"] = device
    spec_path, queue = tmp_path / "campaign.yaml", tmp_path / "queue.sqlite"
    spec_path.write_text(yaml.safe_dump(spec))
    with pytest.raises(ValueError, match="CUDA benchmark cannot run on a .*bound worker"):
        run_campaign(spec_path, queue)

    with sqlite3.connect(queue) as db:
        assert db.execute("SELECT COUNT(*) FROM swarm_trials").fetchone() == (0,)
    assert not (tmp_path / ".research" / "panels").exists()


@pytest.mark.parametrize("existing", [False, True])
def test_refused_backend_leaves_queue_untouched(tmp_path: Path, existing: bool) -> None:
    from research_swarm.swarm.command import run_campaign

    spec = yaml.safe_load((BIGRAM / "swarm.yaml").read_text())
    spec.update(task_dir=str(BIGRAM), options={"backend": {"data_dir": str(tmp_path / "missing")}})
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump(spec))
    queue = tmp_path / "state" / "queue.sqlite"
    if existing:
        queue.parent.mkdir()
        with sqlite3.connect(queue) as db:
            db.execute("CREATE TABLE swarm_projects (project_id TEXT PRIMARY KEY)")
        prior = queue.read_bytes()

    with pytest.raises(FileNotFoundError):
        run_campaign(path, queue)

    if existing:
        assert queue.read_bytes() == prior
    else:
        assert not queue.parent.exists()


def test_eight_processes_overlap_one_crashes_and_winner_survives_resume(tmp_path: Path) -> None:
    barrier = tmp_path / "barrier.py"
    barrier.write_text(
        """import os, sys, time
from pathlib import Path

gate, workload = sys.argv[1:]
gate = Path(gate)
(gate / f"{os.getpid()}.ready").touch()
end = time.monotonic() + 20
while len(list(gate.glob("*.ready"))) < 8:
    if time.monotonic() >= end:
        raise TimeoutError("eight child processes did not reach the barrier")
    time.sleep(0.01)
os.execv(sys.executable, [sys.executable, workload])
""",
        encoding="utf-8",
    )
    spec = yaml.safe_load((BIGRAM / "swarm.yaml").read_text())
    spec["command"] = [sys.executable, str(barrier), str(tmp_path), str(BIGRAM / "swarm_trial.py")]
    spec["trial_timeout_seconds"] = 30
    yaml_file = tmp_path / "campaign.yaml"
    yaml_file.write_text(yaml.safe_dump(spec))
    db = tmp_path / "swarm.db"
    args = ["research", "swarm", "run", str(yaml_file), "--db", str(db)]
    # Use the active interpreter's entry point, also when pytest was launched by absolute path.
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    run = subprocess.run(args, capture_output=True, text=True, timeout=45, env=env)
    assert run.returncode == 0, run.stderr + run.stdout
    summary = json.loads(run.stdout)
    assert summary["confirmed_score"] is None
    assert len(list(tmp_path.glob("*.ready"))) == 8
    assert (summary["trials"], summary["attempts"], summary["failed"], summary["lost"]) == (
        8,
        8,
        1,
        0,
    )
    assert len(summary["top"]) == 3
    winner = summary["selected"]
    assert winner["result"]["attempt"]["trial"]["candidate"]["params"]["alpha"] == 0.01
    with sqlite3.connect(db) as conn:
        results = [
            json.loads(row[0]) for row in conn.execute("SELECT observation FROM swarm_attempts")
        ]
        (crash,) = (r for r in results if r["status"] == "failed")
        assert "status 1" in crash["error"] and "Smoothing alpha" in "".join(crash["logs"])
        assert winner["score"] == min(
            r["metrics"]["bits_per_byte"] for r in results if r["status"] == "ok"
        )
        (selected,) = conn.execute("SELECT selected_trial_id FROM swarm_campaigns").fetchone()
        assert selected == winner["result"]["attempt"]["trial"]["trial_id"]
        assert conn.execute(
            "SELECT trial_id,score,replicates FROM swarm_events WHERE kind='selected' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone() == (selected, winner["score"], winner["replicates"])
        events = conn.execute("SELECT count(*) FROM swarm_events").fetchone()
        # Queues written before explicit evaluation modes still resume as direct-metric smoke runs.
        conn.execute(
            "UPDATE swarm_campaigns SET spec=json_remove(spec,'$.evaluation_mode','$.max_hours',"
            "'$.full_fidelity_work','$.max_search_work')"
        )
    replay = subprocess.run(args, capture_output=True, text=True, timeout=30, env=env, check=True)
    assert json.loads(replay.stdout) == summary
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM swarm_events").fetchone() == events


def test_yaml_rejects_unknown_fields_and_wrong_types(tmp_path: Path) -> None:
    spec = yaml.safe_load((BIGRAM / "swarm.yaml").read_text())
    path = tmp_path / "bad.yaml"
    path.write_text(
        yaml.safe_dump({**spec, "full_fidelity_work": 4, "max_search_work": 8, "max_attempts": 1})
    )
    loaded = load_spec(path)
    assert (loaded.full_fidelity_work, loaded.max_search_work) == (4, 8)
    for change in (
        {"max_trials": True},
        {"full_fidelity_work": 4},
        {"max_search_work": 8},
        {"full_fidelity_work": 4, "max_search_work": 8, "max_attempts": 2},
        {"full_fidelity_work": 0, "max_search_work": 8, "max_attempts": 1},
        {"full_fidelity_work": 4, "max_search_work": True, "max_attempts": 1},
        {"max_worker": 9},
        {"max_workers": 0},
        {"max_hours": -0.1},
        {"max_hours": float("inf")},
        {"search_space": {"x": []}},
        {"candidates": [{"candidate_id": "x", "parms": {}}]},
    ):
        path.write_text(yaml.safe_dump({**spec, **change}))
        with pytest.raises(ValueError):
            load_spec(path)


def test_default_worker_honors_permanent_token_denial(tmp_path: Path) -> None:
    from research_swarm.swarm.command import run_campaign

    data = yaml.safe_load((BIGRAM / "swarm.yaml").read_text())
    data.update(
        resource="llm",
        estimated_input_tokens=11,
        max_workers=1,
        task_dir=str(BIGRAM),
        options={"resources": {"llm": 1, "tokens_per_minute": 10}},
    )
    path = tmp_path / "quota.yaml"
    path.write_text(yaml.safe_dump(data))
    result, code = run_campaign(path, tmp_path / "quota.db")
    assert code == 3 and result["reason"] == "dispatch_unavailable" and result["attempts"] == 0


def test_local_gpu_campaign_binds_device_from_yaml(tmp_path: Path) -> None:
    import pytest

    from research_swarm.swarm.command import run_campaign

    data = yaml.safe_load((BIGRAM / "swarm.yaml").read_text())
    data.update(
        resource="gpu",
        command=[
            sys.executable,
            "-c",
            "import os, json; from pathlib import Path; "
            "assert os.environ['SWARM_DEVICE'] == 'mps'; "
            "Path(os.environ['SWARM_METRICS']).write_text(json.dumps({'loss': 1.0}))",
        ],
        metric="loss",
        task_dir=".",
        max_trials=1,
    )
    path = tmp_path / "gpu.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="options.backend.device"):
        run_campaign(path, tmp_path / "queue.sqlite")
    path.write_text(yaml.safe_dump({**data, "options": {"backend": {"device": "mps"}}}))
    result, code = run_campaign(path, tmp_path / "queue.sqlite")
    assert code == 0 and result["selected"]["score"] == 1.0


def test_cli_resumes_expired_campaign_without_claiming_queued_work(tmp_path: Path) -> None:
    data = yaml.safe_load((BIGRAM / "swarm.yaml").read_text())
    data.update(max_hours=1, max_workers=1, target=100, task_dir=str(BIGRAM))
    path = tmp_path / "deadline.yaml"
    path.write_text(yaml.safe_dump(data))
    db = tmp_path / "deadline.db"
    args = ["research", "swarm", "run", str(path), "--db", str(db)]
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    first = subprocess.run(args, capture_output=True, text=True, timeout=30, env=env, check=True)
    initial = json.loads(first.stdout)
    assert initial["reason"] == "target" and initial["attempts"] == 1

    store = SQLiteStore(db)
    spec = load_spec(path)
    store.submit(
        Trial(
            trial_id="waiting",
            campaign_id=spec.campaign_id,
            candidate=Candidate(candidate_id="waiting", params={"alpha": 2}),
            seed=0,
            fidelity=1,
        )
    )
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE swarm_events SET at=at-7200 WHERE kind='created'")
        events = conn.execute("SELECT count(*) FROM swarm_events").fetchone()
    replay = subprocess.run(args, capture_output=True, text=True, timeout=30, env=env, check=True)
    expired = json.loads(replay.stdout)
    assert expired["reason"] == "time_limit"
    assert expired["attempts"] == 1 and expired["selected"] == initial["selected"]
    assert store.queue_depth(spec.campaign_id) == (1, 0)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM swarm_events").fetchone() == events
