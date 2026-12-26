from __future__ import annotations

import difflib
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from research_swarm.swarm.backends import remote
from research_swarm.swarm.backends.ssh_pool import PoolHost, SSHPoolBackend, from_spec
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Trial


def executable(directory: Path, name: str, body: str) -> str:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o755)
    return str(path)


def fake_ssh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    targets: tuple[str, ...] = ("demo-worker",),
) -> str:
    monkeypatch.setenv("FIXTURE", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return executable(
        tmp_path,
        "ssh",
        f"""
import asyncio, json, os, sys
from pathlib import Path
from research_swarm.swarm.backends import ssh_pool
root = Path(os.environ["FIXTURE"])
assert sys.argv[-2] in {set(targets)!r}
assert sys.argv[-1] == "python3 -m research_swarm.swarm.backends.ssh_pool run"
drop = root / "drop-next-ssh"
if drop.exists():
    drop.unlink()
    sys.exit(255)
asyncio.run(ssh_pool.run_on_host(json.load(sys.stdin)))
""",
    )


async def test_plain_ssh_host_runs_and_recovers_after_failed_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ssh = fake_ssh(tmp_path, monkeypatch, ("gpu-box-1", "gpu-box-2"))
    host1 = PoolHost(target="gpu-box-1", task_dir=str(tmp_path), device="cpu")
    host2 = PoolHost(target="gpu-box-2", task_dir=str(tmp_path), device="cpu")
    pool = SSHPoolBackend([host1, host2], ssh=ssh)
    script = """
import json, os
from pathlib import Path
Path(os.environ["SWARM_METRICS"]).write_text(json.dumps({"score": 21}))
"""
    trial = Trial(
        trial_id="plain-trial",
        campaign_id="demo",
        seed=0,
        fidelity=1,
        candidate=Candidate(candidate_id="one"),
    )
    attempt = Attempt(attempt_id="plain-1", trial=trial, worker_id="w", number=1, started_at=0)
    spec = CampaignSpec(
        campaign_id="demo",
        direction="maximize",
        metric="score",
        command=(sys.executable, "-c", script),
        max_workers=2,
        max_trials=2,
    )
    result = await pool.execute(spec, attempt)
    assert result.status == "ok" and result.metrics == {"score": 21}
    assert pool.free_slots(spec) == 2

    failed = await pool.execute(replace(spec, command=(sys.executable, "-c", "exit(4)")), attempt)
    assert failed.status == "failed"

    (tmp_path / "drop-next-ssh").touch()
    lost = await pool.execute(spec, attempt)
    assert lost.status == "lost" and lost.failure_class == "remote_dispatch"
    assert pool.free_slots(spec) == 2

    await pool.stop()
    assert pool.free_slots(spec) == 0
    assert (await pool.execute(spec, attempt)).status == "lost"


def test_pool_host_validation_and_from_spec(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unique"):
        SSHPoolBackend([PoolHost(target="dup", task_dir="."), PoolHost(target="dup", task_dir=".")])
    with pytest.raises(ValueError, match="invalid SSH target"):
        SSHPoolBackend([PoolHost(target="-oProxyCommand=bad", task_dir=".")])

    spec = CampaignSpec(
        campaign_id="demo",
        metric="score",
        direction="maximize",
        command=("true",),
        max_workers=2,
        max_trials=1,
        options={
            "backend": {
                "hosts": [
                    {"target": "mac-studio", "task_dir": str(tmp_path), "device": "mps"},
                    {"target": "hetzner-gpu", "task_dir": str(tmp_path), "device": "cuda"},
                ]
            }
        },
    )
    pool = from_spec(spec)
    assert pool.free_slots(spec) == 2


async def test_ssh_pool_forwards_apply_diff_and_metric_regex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    (project / "pkg").mkdir(parents=True)
    orig_cfg = "SCALE = 2\n"
    new_cfg = "SCALE = 5\n"
    (project / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (project / "pkg" / "config.py").write_text(orig_cfg, encoding="utf-8")
    (project / "train.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from pkg.config import SCALE\n"
        "workdir = Path(os.environ['SWARM_WORKDIR']).resolve()\n"
        "assert Path.cwd().resolve() == workdir\n"
        "Path('remote_scratch.txt').write_text('isolated', encoding='utf-8')\n"
        "print(f'val_bpb: {10.0 / SCALE:.4f}')\n",
        encoding="utf-8",
    )

    diff = "".join(
        difflib.unified_diff(
            orig_cfg.splitlines(keepends=True),
            new_cfg.splitlines(keepends=True),
            fromfile="a/pkg/config.py",
            tofile="b/pkg/config.py",
        )
    )
    ssh = fake_ssh(tmp_path, monkeypatch, ("gpu-box-1",))
    pool = SSHPoolBackend(
        [PoolHost(target="gpu-box-1", task_dir=str(project), device="cpu")],
        ssh=ssh,
    )
    spec = CampaignSpec(
        campaign_id="remote-parity",
        metric="val_bpb",
        direction="minimize",
        command=(sys.executable, "train.py"),
        task_dir=str(project),
        max_workers=1,
        max_trials=2,
        apply_diff=True,
        metric_regex=r"val_bpb:\s*([0-9.]+)",
    )

    patched_trial = Trial(
        trial_id="t-patched",
        campaign_id=spec.campaign_id,
        seed=0,
        fidelity=1.0,
        candidate=Candidate(candidate_id="c-patched", diff=diff),
    )
    patched_attempt = Attempt(
        attempt_id="a-patched", trial=patched_trial, worker_id="w1", number=1, started_at=0.0
    )
    payload = remote.request(spec, patched_attempt, str(project), "cpu")
    assert payload["spec"]["apply_diff"] is True
    assert payload["spec"]["metric_regex"] == r"val_bpb:\s*([0-9.]+)"

    patched_result = await pool.execute(spec, patched_attempt)
    assert patched_result.status == "ok", patched_result.error
    assert patched_result.metrics == {"val_bpb": pytest.approx(2.0)}
    assert (project / "pkg" / "config.py").read_text(encoding="utf-8") == orig_cfg
    assert not (project / "remote_scratch.txt").exists()

    baseline_trial = Trial(
        trial_id="t-base",
        campaign_id=spec.campaign_id,
        seed=0,
        fidelity=1.0,
        candidate=Candidate(candidate_id="c-base", diff=None),
    )
    baseline_attempt = Attempt(
        attempt_id="a-base", trial=baseline_trial, worker_id="w1", number=1, started_at=0.0
    )
    baseline_result = await pool.execute(spec, baseline_attempt)
    assert baseline_result.status == "ok", baseline_result.error
    assert baseline_result.metrics == {"val_bpb": pytest.approx(5.0)}
    assert not (project / "remote_scratch.txt").exists()


async def test_remote_run_legacy_payload_omitting_apply_diff_and_metric_regex(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = (
        "import json, os; from pathlib import Path; "
        "Path(os.environ['SWARM_METRICS']).write_text(json.dumps({'score': 42.0}))"
    )
    spec = CampaignSpec(
        campaign_id="legacy-remote",
        metric="score",
        direction="maximize",
        command=(sys.executable, "-c", script),
        task_dir=str(tmp_path),
        max_workers=1,
        max_trials=1,
    )
    trial = Trial(
        trial_id="legacy-t",
        campaign_id=spec.campaign_id,
        seed=0,
        fidelity=1.0,
        candidate=Candidate(candidate_id="legacy-c"),
    )
    attempt = Attempt(attempt_id="legacy-a", trial=trial, worker_id="w", number=1, started_at=0.0)
    payload = remote.request(spec, attempt, str(tmp_path), "cpu")
    payload["spec"].pop("apply_diff")
    payload["spec"].pop("metric_regex")

    await remote.run(payload)
    result = remote.read_result(capsys.readouterr().out, attempt)
    assert result.status == "ok", result.error
    assert result.metrics == {"score": 42.0}
