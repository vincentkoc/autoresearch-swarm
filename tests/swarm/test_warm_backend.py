from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from research_swarm.swarm.backends import WarmBackend
from research_swarm.swarm.backends.local import from_spec as local_from_spec
from research_swarm.swarm.backends.warm import from_spec as warm_from_spec
from research_swarm.swarm.command import campaign_backend
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Trial


def make_attempt(number: int = 1, x: int = 3) -> Attempt:
    trial = Trial(
        trial_id=f"trial-{number}",
        candidate=Candidate(candidate_id=f"c-{number}", params={"x": x}),
        campaign_id="test",
        seed=11,
        fidelity=1,
    )
    return Attempt(
        attempt_id=f"att-{number}",
        trial=trial,
        worker_id="worker",
        number=number,
        started_at=0,
    )


def make_spec(tmp_path: Path, program: str, *, timeout: float = 5.0) -> CampaignSpec:
    return CampaignSpec(
        campaign_id="test",
        metric="gain",
        direction="maximize",
        command=(sys.executable, "-u", "-c", program),
        task_dir=str(tmp_path),
        max_trials=10,
        max_workers=4,
        trial_timeout_seconds=timeout,
    )


async def assert_pid_stopped(pid: int) -> None:
    async with asyncio.timeout(3):
        while psutil.pid_exists(pid):
            try:
                if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                    return
            except psutil.NoSuchProcess:
                return
            await asyncio.sleep(0.01)


async def test_multiple_trials_reuse_same_persistent_pid(tmp_path: Path) -> None:
    program = """
import json, os, sys
from pathlib import Path
calls = 0
for line in sys.stdin:
    req = json.loads(line)
    calls += 1
    assert os.environ["SWARM_WARM_WORKER"] == "1"
    assert Path(os.environ["SWARM_DATA"]) == Path.cwd()
    x = req["trial"]["candidate"]["params"]["x"]
    resp = {
        "attempt_id": req["attempt_id"],
        "status": "ok",
        "metrics": {"gain": float(x * 2), "pid": float(os.getpid()), "calls": float(calls)},
        "input_tokens": 12,
        "output_tokens": 5,
        "peak_vram_mib": 128.5,
    }
    print(json.dumps(resp), flush=True)
"""
    spec = make_spec(tmp_path, program)
    async with WarmBackend(1, device="cpu", data_dir=tmp_path) as backend:
        r1 = await backend.execute(spec, make_attempt(1, x=3))
        r2 = await backend.execute(spec, make_attempt(2, x=7))
        r3 = await backend.execute(spec, make_attempt(3, x=10))
        assert r1.status == r2.status == r3.status == "ok"
        assert r1.metrics["gain"] == 6.0
        assert r2.metrics["gain"] == 14.0
        assert r3.metrics["gain"] == 20.0
        pids = {int(r.metrics["pid"]) for r in (r1, r2, r3)}
        assert len(pids) == 1
        assert [int(r.metrics["calls"]) for r in (r1, r2, r3)] == [1, 2, 3]
        assert (r1.input_tokens, r1.output_tokens, r1.peak_vram_mib) == (12, 5, 128.5)
        assert backend.free_slots(spec) == 1
        worker_pid = next(iter(pids))
    await assert_pid_stopped(worker_pid)
    assert backend.free_slots(spec) == 0


async def test_concurrent_slots_use_distinct_pids_and_reuse_pool(tmp_path: Path) -> None:
    program = """
import json, os, sys, time
from pathlib import Path
for line in sys.stdin:
    req = json.loads(line)
    flag = Path(f"entered-{req['attempt_id']}")
    flag.touch()
    if req["trial"]["candidate"]["params"]["x"] == 1:
        while not Path("release").exists():
            time.sleep(0.01)
    print(json.dumps({
        "attempt_id": req["attempt_id"],
        "metrics": {"gain": 1.0, "pid": float(os.getpid())},
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }), flush=True)
"""
    spec = make_spec(tmp_path, program)
    async with WarmBackend(2) as backend:
        t1 = asyncio.create_task(backend.execute(spec, make_attempt(1, x=1)))
        t2 = asyncio.create_task(backend.execute(spec, make_attempt(2, x=1)))
        async with asyncio.timeout(3):
            while not (
                (tmp_path / "entered-att-1").exists() and (tmp_path / "entered-att-2").exists()
            ):
                await asyncio.sleep(0.01)
        assert backend.free_slots(spec) == 0
        (tmp_path / "release").touch()
        r1, r2 = await asyncio.gather(t1, t2)
        assert r1.status == "ok" and r2.status == "ok"
        assert (r1.input_tokens, r1.output_tokens) == (3, 2)
        pool_pids = {int(r1.metrics["pid"]), int(r2.metrics["pid"])}
        assert len(pool_pids) == 2
        assert backend.free_slots(spec) == 2

        # Subsequent trials reuse the same two warm PIDs.
        r3, r4 = await asyncio.gather(
            backend.execute(spec, make_attempt(3, x=0)),
            backend.execute(spec, make_attempt(4, x=0)),
        )
        assert r3.status == "ok" and r4.status == "ok"
        assert {int(r3.metrics["pid"]), int(r4.metrics["pid"])} <= pool_pids
    for pid in pool_pids:
        await assert_pid_stopped(pid)


async def test_timeout_kills_process_group_and_respawns_cleanly(tmp_path: Path) -> None:
    program = """
import json, os, subprocess, sys, time
from pathlib import Path
for line in sys.stdin:
    req = json.loads(line)
    if req["trial"]["candidate"]["params"]["x"] == 999:
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        Path("stuck.pids").write_text(f"{os.getpid()},{child.pid}")
        time.sleep(60)
    print(json.dumps({
        "attempt_id": req["attempt_id"],
        "metrics": {"gain": 42.0, "pid": float(os.getpid())},
    }), flush=True)
"""
    spec = make_spec(tmp_path, program, timeout=0.6)
    async with WarmBackend(1, shutdown_timeout_seconds=0.2) as backend:
        timed_out = await backend.execute(spec, make_attempt(1, x=999))
        assert timed_out.status == "failed"
        assert timed_out.failure_class == "timeout"
        assert "timed out" in (timed_out.error or "")
        assert backend.free_slots(spec) == 1
        parent_pid, child_pid = (int(p) for p in (tmp_path / "stuck.pids").read_text().split(","))
        await assert_pid_stopped(parent_pid)
        await assert_pid_stopped(child_pid)

        # Next trial respawns a fresh warm child and succeeds.
        ok = await backend.execute(spec, make_attempt(2, x=1))
        assert ok.status == "ok" and ok.metrics["gain"] == 42.0
        assert int(ok.metrics["pid"]) != parent_pid


async def test_cancel_kills_process_group_and_frees_slot(tmp_path: Path) -> None:
    program = """
import json, os, subprocess, sys, time
from pathlib import Path
for line in sys.stdin:
    json.loads(line)
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    Path("cancel.pids").write_text(f"{os.getpid()},{child.pid}")
    time.sleep(60)
"""
    spec = make_spec(tmp_path, program, timeout=10.0)
    async with WarmBackend(1, shutdown_timeout_seconds=0.2) as backend:
        task = asyncio.create_task(backend.execute(spec, make_attempt(1)))
        async with asyncio.timeout(3):
            while not (tmp_path / "cancel.pids").exists():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        parent_pid, child_pid = (int(p) for p in (tmp_path / "cancel.pids").read_text().split(","))
        await assert_pid_stopped(parent_pid)
        await assert_pid_stopped(child_pid)
        assert backend.free_slots(spec) == 1


async def test_crash_mid_trial_returns_failed_and_respawns(tmp_path: Path) -> None:
    program = """
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    if req["trial"]["candidate"]["params"]["x"] < 0:
        print("boom on stderr", file=sys.stderr, flush=True)
        sys.exit(7)
    val = float(req["trial"]["candidate"]["params"]["x"])
    print(json.dumps({
        "attempt_id": req["attempt_id"],
        "metrics": {"gain": val, "pid": float(os.getpid())},
    }), flush=True)
"""
    spec = make_spec(tmp_path, program)
    async with WarmBackend(1) as backend:
        first = await backend.execute(spec, make_attempt(1, x=5))
        assert first.status == "ok"
        first_pid = int(first.metrics["pid"])

        crashed = await backend.execute(spec, make_attempt(2, x=-1))
        assert crashed.status == "failed"
        assert crashed.failure_class == "command_exit"
        assert crashed.error == "command exited with status 7"
        assert any("boom on stderr" in item for item in crashed.logs)
        await assert_pid_stopped(first_pid)

        recovered = await backend.execute(spec, make_attempt(3, x=9))
        assert recovered.status == "ok" and recovered.metrics["gain"] == 9.0
        assert int(recovered.metrics["pid"]) != first_pid


@pytest.mark.parametrize(
    ("response", "respawns"),
    [
        ("not-json-at-all", True),
        ("[1, 2, 3]", True),
        ('{"attempt_id": "wrong-id", "metrics": {"gain": 1}}', True),
        ('{"attempt_id": "att-2", "metrics": {"wrong": 1}, "input_tokens": 9}', False),
        ('{"attempt_id": "att-2", "metrics": {"gain": NaN}}', False),
        ('{"attempt_id": "att-2", "metrics": {"gain": true}}', False),
    ],
)
async def test_invalid_json_mismatched_id_and_invalid_metrics(
    tmp_path: Path, response: str, respawns: bool
) -> None:
    program = f"""
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    if req["attempt_id"] == "att-2":
        print({response!r}, flush=True)
    else:
        print(json.dumps({{
            "attempt_id": req["attempt_id"],
            "metrics": {{"gain": 1.0, "pid": float(os.getpid())}},
        }}), flush=True)
"""
    spec = make_spec(tmp_path, program)
    async with WarmBackend(1, shutdown_timeout_seconds=0.2) as backend:
        r1 = await backend.execute(spec, make_attempt(1))
        assert r1.status == "ok"
        pid1 = int(r1.metrics["pid"])

        bad = await backend.execute(spec, make_attempt(2))
        assert bad.status == "failed" and not bad.metrics
        assert bad.failure_class == "invalid_output"
        if "input_tokens" in response:
            assert bad.input_tokens == 9

        r3 = await backend.execute(spec, make_attempt(3))
        assert r3.status == "ok"
        pid3 = int(r3.metrics["pid"])
        if respawns:
            assert pid3 != pid1
            await assert_pid_stopped(pid1)
        else:
            assert pid3 == pid1


async def test_clean_reported_failure_keeps_worker_warm(tmp_path: Path) -> None:
    program = """
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    if req["attempt_id"] == "att-2":
        print(json.dumps({
            "attempt_id": req["attempt_id"],
            "status": "failed",
            "error": "diverged loss",
            "input_tokens": 4,
        }), flush=True)
    else:
        print(json.dumps({
            "attempt_id": req["attempt_id"],
            "metrics": {"gain": 2.0, "pid": float(os.getpid())},
        }), flush=True)
"""
    spec = make_spec(tmp_path, program)
    async with WarmBackend(1) as backend:
        r1 = await backend.execute(spec, make_attempt(1))
        r2 = await backend.execute(spec, make_attempt(2))
        r3 = await backend.execute(spec, make_attempt(3))
        assert r1.status == "ok" and r3.status == "ok"
        assert r2.status == "failed" and r2.error == "diverged loss"
        assert r2.failure_class == "command_exit" and r2.input_tokens == 4
        assert int(r1.metrics["pid"]) == int(r3.metrics["pid"])


async def test_for_device_isolates_device_env_and_shares_slots(tmp_path: Path) -> None:
    program = """
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    print(json.dumps({
        "attempt_id": req["attempt_id"],
        "metrics": {"gain": 1.0, "pid": float(os.getpid())},
        "logs": f"{os.environ['SWARM_DEVICE']}:{os.environ.get('CUDA_VISIBLE_DEVICES', '')}",
    }), flush=True)
"""
    spec = make_spec(tmp_path, program)
    async with WarmBackend(2) as backend:
        cpu_view = backend.for_device("cpu")
        gpu_view = backend.for_device("cuda:2")
        r_cpu = await cpu_view.execute(spec, make_attempt(1))
        r_gpu = await gpu_view.execute(spec, make_attempt(2))
        r_cpu2 = await cpu_view.execute(spec, make_attempt(3))
        assert r_cpu.logs == ("cpu:",)
        assert r_gpu.logs == ("cuda:0:2",)
        assert int(r_cpu.metrics["pid"]) != int(r_gpu.metrics["pid"])
        assert int(r_cpu.metrics["pid"]) == int(r_cpu2.metrics["pid"])


async def test_from_spec_and_local_warm_option(tmp_path: Path) -> None:
    program = """
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    print(json.dumps({
        "attempt_id": req["attempt_id"],
        "metrics": {"gain": 3.0, "pid": float(os.getpid())},
    }), flush=True)
"""
    base = make_spec(tmp_path, program)
    warm_spec = replace(
        base,
        backend="research_swarm.swarm.backends.warm:from_spec",
        options={"backend": {"slots": 2, "device": "cpu", "data_dir": str(tmp_path)}},
    )
    b1 = warm_from_spec(warm_spec)
    assert isinstance(b1, WarmBackend)
    assert b1.free_slots(warm_spec) == 2
    await b1.close()

    local_warm_spec = replace(
        base,
        options={"backend": {"warm": True, "slots": 1, "device": "cpu"}},
    )
    b2 = local_from_spec(local_warm_spec)
    assert isinstance(b2, WarmBackend)
    b3 = campaign_backend(local_warm_spec)
    assert isinstance(b3, WarmBackend)
    try:
        res = await b2.execute(local_warm_spec, make_attempt(1))
        assert res.status == "ok" and res.metrics["gain"] == 3.0
    finally:
        await b2.close()
        await b3.close()

    gpu_cpu_spec = replace(base, resource="gpu", options={"backend": {"warm": True}})
    with pytest.raises(ValueError, match="mps or cuda"):
        local_from_spec(gpu_cpu_spec)

    bad_warm_flag = replace(base, options={"backend": {"warm": "yes"}})
    with pytest.raises(ValueError, match="boolean"):
        local_from_spec(bad_warm_flag)
