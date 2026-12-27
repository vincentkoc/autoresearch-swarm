"""Per-attempt execution timing, persistence and rolling worker compatibility."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import sys
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import TypeAdapter

from research_swarm.swarm.backends import remote
from research_swarm.swarm.cli_status import format_trial_progress, make_progress_printer
from research_swarm.swarm.http_worker import HTTPWorkerQueue
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Result
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop
from tests.swarm.test_store import spec, trial
from tests.swarm.test_worker_http import bearer, worker_http


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=0.0)
    # Patch the worker's module reference, not asyncio's shared time module.
    monkeypatch.setattr(
        "research_swarm.swarm.worker.time",
        SimpleNamespace(monotonic=lambda: clock.now, time=time.time),
    )
    return clock


async def test_concurrent_trials_exclude_hooks_and_preserve_independent_durations(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    class Backend:
        def free_slots(self, spec: CampaignSpec) -> int:
            return 2

        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            index = attempt.trial.candidate.params["x"] - 1
            started[index].set()
            await release[index].wait()
            # Backend-supplied timing is not authoritative.
            return Result(attempt=attempt, status="ok", metrics={"loss": 1}, elapsed_seconds=999)

    campaign = spec(max_workers=2)
    store = SQLiteStore(tmp_path / "queue.db")
    store.create_campaign(campaign)
    for n in (1, 2):
        store.submit(trial(n))
    worker = WorkerLoop(store, Backend(), "w")

    async def hook(attempt: Attempt) -> None:
        clock.now += 100  # Panel/proposal bookkeeping is not backend execution.

    stream = io.StringIO()
    printer = make_progress_printer(stream=stream)
    assert printer is not None
    async with asyncio.timeout(5):
        first = asyncio.create_task(worker.run_once(campaign, before_execute=hook))
        await started[0].wait()  # first execution starts at 100
        second = asyncio.create_task(worker.run_once(campaign, before_execute=hook))
        await started[1].wait()  # second execution starts at 200
        clock.now = 203
        release[1].set()
        assert await second
        clock.now = 210
        release[0].set()
        assert await first
    second_result, first_result = SQLiteStore(store.path).results("test")
    assert second_result.attempt.trial.trial_id == "test-2"
    assert first_result.attempt.trial.trial_id == "test-1"
    assert second_result.elapsed_seconds == 3
    assert first_result.elapsed_seconds == 110
    # Delayed callback delivery and campaign resumption do not alter durations.
    clock.now = 1000
    printer(second_result, None, 1, 2)
    printer(first_result, None, 2, 2)
    assert "elapsed=3.0s" in stream.getvalue().splitlines()[0]
    assert "elapsed=110.0s" in stream.getvalue().splitlines()[1]


@pytest.mark.parametrize("outcome", ["ok", "failed", "raise", "cancel", "invalid", "hook"])
async def test_duration_on_all_outcomes_and_absent_before_execution(
    tmp_path: Path, clock: SimpleNamespace, outcome: str
) -> None:
    class Backend:
        def free_slots(self, spec: CampaignSpec) -> int:
            return 1

        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            clock.now += 2.5
            if outcome == "raise":
                raise RuntimeError("backend failed")
            if outcome == "cancel":
                raise asyncio.CancelledError
            return Result(
                attempt=attempt,
                status="failed" if outcome == "failed" else "ok",
                metrics={} if outcome == "invalid" else {"loss": 1},
            )

    async def hook(attempt: Attempt) -> None:
        clock.now += 100
        if outcome == "hook":
            raise RuntimeError("not executed")

    campaign = spec()
    store = SQLiteStore(tmp_path / "queue.db")
    store.create_campaign(campaign)
    store.submit(trial(1))
    assert await WorkerLoop(store, Backend(), "w").run_once(campaign, before_execute=hook)
    (result,) = store.results("test")
    assert result.status == (
        "ok" if outcome == "ok" else "lost" if outcome == "cancel" else "failed"
    )
    assert result.elapsed_seconds == (None if outcome == "hook" else 2.5)


async def test_owner_cancellation_records_execution_through_cleanup(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    started = asyncio.Event()

    class Backend:
        def free_slots(self, spec: CampaignSpec) -> int:
            return 1

        async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                clock.now += 0.5  # backend teardown is execution time
            raise AssertionError("unreachable")

    campaign = spec()
    store = SQLiteStore(tmp_path / "queue.db")
    store.create_campaign(campaign)
    store.submit(trial(1))
    task = asyncio.create_task(WorkerLoop(store, Backend(), "w").run_once(campaign))
    async with asyncio.timeout(5):
        await started.wait()
        clock.now = 4
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    (result,) = store.results("test")
    assert result.status == "lost" and result.failure_class == "cancelled"
    assert result.elapsed_seconds == 4.5


def test_old_stored_and_wire_results_have_no_invented_duration(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "queue.db")
    store.create_campaign(spec())
    store.submit(trial(1))
    attempt = store.claim("test", "w")
    assert attempt is not None
    result = Result(attempt=attempt, status="ok", metrics={"loss": 1})
    store.report(result)
    # Build an actual pre-field observation, rather than just a present null field.
    old = asdict(result)
    del old["elapsed_seconds"]
    assert TypeAdapter(Result).validate_python(old).elapsed_seconds is None
    del old["attempt"]
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE swarm_attempts SET observation=?", (json.dumps(old),))
    reopened = SQLiteStore(store.path)
    (loaded,) = reopened.results("test")
    assert loaded.elapsed_seconds is None
    assert "elapsed=" not in format_trial_progress(loaded, None, 1, 1)
    with reopened.worker_attempt("test", "w", attempt.attempt_id) as state:
        assert state is not None and state[1] == loaded
    store.submit(trial(2))
    assert store.claim("test", "w") is not None
    store.requeue_expired("test", time.time() + 1)
    assert store.results("test")[-1].elapsed_seconds is None


@pytest.mark.parametrize("telemetry", [False, True])
@pytest.mark.parametrize("timing", [False, True])
def test_new_worker_negotiates_optional_timing_with_old_controllers(
    tmp_path: Path, telemetry: bool, timing: bool
) -> None:
    store = SQLiteStore(tmp_path / "queue.db")
    store.create_campaign(spec())
    store.submit(trial(1))
    attempt = store.claim("test", "w")
    assert attempt is not None
    reports: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/claim"):
            data = {"attempt": asdict(attempt), "token": "synthetic"}
            if telemetry:
                data["attempt_telemetry"] = True
            if timing:
                data["execution_timing"] = True
            return httpx.Response(200, json=data)
        reports.append(json.loads(request.content))
        assert ("elapsed_seconds" in reports[-1]) is timing
        assert ("failure_class" in reports[-1]) is telemetry
        # Exercise uncertain delivery retry without regenerating timing.
        if len(reports) == 1:
            raise httpx.ReadError("synthetic lost acknowledgement")
        return httpx.Response(200, json=False)

    with httpx.Client(base_url="http://controller", transport=httpx.MockTransport(respond)) as http:
        queue = HTTPWorkerQueue(http, "synthetic")
        assert queue.claim("test", "w") == attempt
        assert not queue.report(Result(attempt=attempt, status="ok", elapsed_seconds=2.5))
    assert reports[0] == reports[1]
    if timing:
        assert reports[0]["elapsed_seconds"] == 2.5


def test_http_timing_roundtrip_and_legacy_reports(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "queue.db")
    store.create_campaign(spec())
    for n in (1, 2):
        store.submit(trial(n))
    with worker_http(store.path) as http:
        queue = HTTPWorkerQueue(http, "test-worker-token")
        attempt = queue.claim("test", "worker-1")
        assert attempt is not None
        token = bearer(queue.claims[attempt.attempt_id][0])
        route = f"/v1/worker/{attempt.attempt_id}/report"
        body = {"status": "ok", "metrics": {"loss": 1}, "elapsed_seconds": 2.5}
        for invalid in (-1, "NaN", "Infinity"):
            assert (
                http.post(
                    route, headers=token, json={**body, "elapsed_seconds": invalid}
                ).status_code
                == 422
            )
        assert queue.report(
            Result(attempt=attempt, status="ok", metrics={"loss": 1}, elapsed_seconds=2.5)
        )
        assert http.post(route, headers=token, json=body).json() is False
        assert (
            http.post(route, headers=token, json={**body, "elapsed_seconds": 3}).status_code == 409
        )
        second = queue.claim("test", "worker-1")
        assert second is not None
        old_body = {"status": "ok", "metrics": {"loss": 2}}
        response = http.post(
            f"/v1/worker/{second.attempt_id}/report",
            headers=bearer(queue.claims[second.attempt_id][0]),
            json=old_body,
        )
        assert response.json() is True
    assert [r.elapsed_seconds for r in SQLiteStore(store.path).results("test")] == [2.5, None]


@pytest.mark.parametrize("telemetry", [False, True])
async def test_new_remote_retains_old_caller_wire_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], telemetry: bool
) -> None:
    campaign = spec(
        task_dir=str(tmp_path),
        command=(
            sys.executable,
            "-c",
            "import os; from pathlib import Path; "
            "Path(os.environ['SWARM_METRICS']).write_text('{\"loss\": 1}')",
        ),
    )
    attempt = Attempt(attempt_id="a", trial=trial(1), worker_id="w", number=1, started_at=0)
    request = remote.request(campaign, attempt, str(tmp_path), "cpu")
    if not telemetry:
        del request["attempt_telemetry"]
    await remote.run(request)
    output = capsys.readouterr().out
    fields = json.loads(output.removeprefix(remote.RESULT_PREFIX))["result"]
    assert fields["status"] == "ok", fields
    # Pin the pre-timing result shape accepted by the older Result constructor.
    expected = {
        "status",
        "metrics",
        "error",
        "logs",
        "cost",
        "input_tokens",
        "output_tokens",
        "peak_vram_mib",
        "feedback",
    }
    if telemetry:
        expected.add("failure_class")
    assert set(fields) == expected
    assert remote.read_result(output, attempt).elapsed_seconds is None
