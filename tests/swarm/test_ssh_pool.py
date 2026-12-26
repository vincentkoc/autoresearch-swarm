from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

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
