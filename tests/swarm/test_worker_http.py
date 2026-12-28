from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import httpx
import pytest
import uvicorn

from research_swarm.api.campaign import campaign_app
from research_swarm.api.worker import WorkerGrant
from research_swarm.swarm.files import CampaignFiles
from research_swarm.swarm.http_worker import HTTPWorkerQueue
from research_swarm.swarm.interfaces import Attempt, Result
from research_swarm.swarm.report import CampaignReader
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from tests.swarm.test_store import spec, trial


@contextmanager
def worker_http(
    path: Path,
    *,
    worker: WorkerGrant | None = None,
    workers: Sequence[WorkerGrant] = (),
) -> Iterator[httpx.Client]:
    reader = CampaignReader(path)
    if worker is None and not workers:
        worker = WorkerGrant("test", "worker-1", "test-worker-token")
    app = campaign_app(reader, "test-reader-token", worker=worker, workers=workers)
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
            with httpx.Client(
                base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", trust_env=False
            ) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


def test_scoped_worker_writes_and_replays_on_loopback(tmp_path: Path) -> None:
    path = tmp_path / "campaign.sqlite"
    store = SQLiteStore(path)
    store.create_campaign(
        spec(price_per_million_input_tokens=1_000_000, estimated_input_tokens=1, max_cost=1)
    )
    store.submit(trial(1))
    store.submit(trial(2))
    store.create_campaign(spec(campaign_id="other"))
    store.submit(trial(1, campaign_id="other"))
    worker = bearer("test-worker-token")
    with pytest.raises(ValueError, match="distinct"):
        campaign_app(CampaignReader(path), "same", worker=WorkerGrant("test", "worker", "same"))
    with worker_http(path) as http:
        claim = "/v1/worker/claim?campaign_id=test&worker_id=worker-1"
        assert http.post(claim, headers=bearer("test-reader-token")).status_code == 401
        assert http.get("/v1/campaigns", headers=worker).status_code == 401
        for campaign, identity in [("other", "worker-1"), ("test", "other-worker")]:
            refused = http.post(
                "/v1/worker/claim",
                params={"campaign_id": campaign, "worker_id": identity},
                headers=worker,
            )
            assert refused.status_code == 403
        first = http.post(claim, headers=worker).raise_for_status().json()
        assert first["attempt"]["worker_id"] == "worker-1"
        scope = "/v1/worker/" + first["attempt"]["attempt_id"]
        token = bearer(first["token"])
        assert http.post(scope + "/heartbeat", headers=worker).status_code == 401
        assert http.post(scope + "/heartbeat", headers=token).json() is True

        data = b"trial output\n"
        digest = hashlib.sha256(data).hexdigest()
        for wanted, status in [("0" * 64, 422), (digest, 200)]:
            upload = http.put(
                scope + "/artifact", content=data, headers={**token, "Content-SHA256": wanted}
            )
            assert upload.status_code == status
        destination = tmp_path / "read-back"
        CampaignFiles(path).download(upload.json()["id"], destination)
        assert destination.read_bytes() == data

        body = {"status": "ok", "metrics": {"loss": 0.25}, "input_tokens": 1}
        assert (
            http.post(scope + "/report", json={**body, "cost": 0}, headers=token).status_code == 422
        )
        assert http.post(scope + "/report", json=body, headers=token).json() is True
        assert http.post(scope + "/report", json=body, headers=token).json() is False
        assert (
            http.post(
                scope + "/report", json={**body, "status": "failed"}, headers=token
            ).status_code
            == 409
        )
        assert (
            http.put(
                scope + "/artifact", content=data, headers={**token, "Content-SHA256": digest}
            ).status_code
            == 409
        )
        assert [r.cost for r in store.results("test")] == [1]
        assert http.post(claim, headers=worker).json() is None
        assert store.queue_depth("other") == (1, 0)


def test_reclaimed_attempt_cannot_report_or_put(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    store = SQLiteStore(path)
    store.create_campaign(spec())
    store.submit(trial(1))
    with worker_http(path) as http:
        auth = bearer("test-worker-token")
        first = http.post(
            "/v1/worker/claim?campaign_id=test&worker_id=worker-1", headers=auth
        ).json()
        assert store.requeue_expired("test", time.time() + 1) == 1
        old = "/v1/worker/" + first["attempt"]["attempt_id"]
        assert (
            http.post(
                old + "/report", headers=bearer(first["token"]), json={"status": "failed"}
            ).status_code
            == 410
        )
        second = http.post(
            "/v1/worker/claim?campaign_id=test&worker_id=worker-1", headers=auth
        ).json()
        assert second["attempt"]["number"] == 2
        assert http.post(old + "/heartbeat", headers=bearer(second["token"])).status_code == 401
        assert (
            http.post(
                old + "/report", headers=bearer(first["token"]), json={"status": "failed"}
            ).status_code
            == 410
        )
        assert [r.status for r in store.results("test")] == ["lost"]


def test_remote_worker_cli_executes_local_argv_and_publishes(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    script = tmp_path / "score.py"
    script.write_text(
        "import json, os, pathlib, sys\n"
        "trial = json.loads(pathlib.Path(os.environ['SWARM_TRIAL']).read_text())\n"
        "assert sys.argv[1:] == ['one argument', 'two']\n"
        "metrics = pathlib.Path(os.environ['SWARM_METRICS'])\n"
        "metrics.write_text(json.dumps({'loss': trial['seed']}))\n"
    )
    command = [sys.executable, str(script), "one argument", "two"]
    document = {
        "campaign_id": "test",
        "metric": "loss",
        "direction": "minimize",
        "command": command,
        "task_dir": str(tmp_path),
        "max_workers": 1,
        "max_trials": 1,
        "candidates": [{"candidate_id": "candidate-1", "params": {"x": 1}}],
    }
    config = tmp_path / "campaign.yaml"
    config.write_text(json.dumps(document))
    store = SQLiteStore(path)
    store.create_campaign(load_spec(config))
    store.submit(trial(1))
    token = tmp_path / "token"
    token.write_text("test-worker-token")
    token.chmod(0o600)
    with worker_http(path) as http:
        origin = Path(__file__).resolve().parents[2] / "src"
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "research_swarm",
                "--controller",
                str(http.base_url),
                "--token-file",
                str(token),
                "swarm",
                "worker",
                str(config),
                "--worker-id",
                "worker-1",
                "--once",
            ],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(origin)},
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert process.returncode == 0, process.stderr
        assert json.loads(process.stdout) == {"worker_id": "worker-1", "ran": True}
    (result,) = store.results("test")
    assert result.status == "ok" and result.metrics == {"loss": 2.0}
    assert result.elapsed_seconds is not None and result.elapsed_seconds > 0
    with sqlite3.connect(path) as queue:
        assert queue.execute(
            "SELECT attempt_id FROM swarm_events WHERE kind='workload_started'"
        ).fetchall() == [(result.attempt.attempt_id,)]


@pytest.mark.parametrize("wildcard", [None, "*"])
def test_wildcard_worker_pool_concurrent_claims_and_isolation(
    tmp_path: Path, wildcard: str | None
) -> None:
    path = tmp_path / "pool.sqlite"
    store = SQLiteStore(path)
    store.create_campaign(spec(max_workers=4, max_trials=4, max_attempts=2))
    store.submit(trial(1))
    store.submit(trial(2))
    store.submit(trial(3))

    pool_grant = WorkerGrant("test", worker_id=wildcard, token="pool-worker-token")
    with worker_http(path, worker=pool_grant) as http:
        base_url = str(http.base_url)

        # Wrong campaign or empty worker_id is rejected even with a wildcard pool grant.
        pool_auth = bearer("pool-worker-token")
        assert (
            http.post(
                "/v1/worker/claim",
                params={"campaign_id": "other", "worker_id": "worker-a"},
                headers=pool_auth,
            ).status_code
            == 403
        )
        assert (
            http.post(
                "/v1/worker/claim",
                params={"campaign_id": "test", "worker_id": "   "},
                headers=pool_auth,
            ).status_code
            == 403
        )

        # Two HTTPWorkerQueue instances claim separate trials concurrently.
        def claim_for(worker_id: str) -> tuple[HTTPWorkerQueue, httpx.Client, Attempt | None]:
            client = httpx.Client(base_url=base_url, trust_env=False, timeout=10)
            queue = HTTPWorkerQueue(client, "pool-worker-token")
            attempt = queue.claim("test", worker_id)
            return queue, client, attempt

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(claim_for, "worker-a")
            fut_b = pool.submit(claim_for, "worker-b")
            queue_a, client_a, attempt_a = fut_a.result()
            queue_b, client_b, attempt_b = fut_b.result()

        try:
            assert attempt_a is not None and attempt_b is not None
            assert attempt_a.worker_id == "worker-a"
            assert attempt_b.worker_id == "worker-b"
            assert attempt_a.trial.trial_id != attempt_b.trial.trial_id

            token_a = queue_a.claims[attempt_a.attempt_id][0]
            token_b = queue_b.claims[attempt_b.attempt_id][0]
            assert token_a != token_b

            # Cross-worker isolation: worker B cannot heartbeat, report, or upload to A's attempt.
            scope_a = f"/v1/worker/{attempt_a.attempt_id}"
            assert http.post(scope_a + "/heartbeat", headers=bearer(token_b)).status_code == 401
            assert http.post(scope_a + "/heartbeat", headers=pool_auth).status_code == 401
            assert (
                http.post(
                    scope_a + "/report",
                    headers=bearer(token_b),
                    json={"status": "ok", "metrics": {"loss": 0.1}},
                ).status_code
                == 401
            )
            data = b"artifact-from-b"
            digest = hashlib.sha256(data).hexdigest()
            assert (
                http.put(
                    scope_a + "/artifact",
                    content=data,
                    headers={**bearer(token_b), "Content-SHA256": digest},
                ).status_code
                == 401
            )

            # Each worker can heartbeat, upload artifacts, and report its own attempt.
            assert queue_a.heartbeat(attempt_a.attempt_id) is True
            assert queue_b.heartbeat(attempt_b.attempt_id) is True
            assert (
                http.put(
                    scope_a + "/artifact",
                    content=data,
                    headers={**bearer(token_a), "Content-SHA256": digest},
                ).status_code
                == 200
            )
            assert queue_a.report(Result(attempt=attempt_a, status="ok", metrics={"loss": 0.5}))
            assert queue_b.report(Result(attempt=attempt_b, status="ok", metrics={"loss": 0.25}))

            # Expire an attempt owned by worker-a and reclaim by worker-b -> worker-a gets 410.
            attempt_a2 = queue_a.claim("test", "worker-a")
            assert attempt_a2 is not None
            stale_token_a = queue_a.claims[attempt_a2.attempt_id][0]
            assert store.requeue_expired("test", time.time() + 1) == 1
            reclaimed_b = queue_b.claim("test", "worker-b")
            assert reclaimed_b is not None
            assert reclaimed_b.trial.trial_id == attempt_a2.trial.trial_id
            assert reclaimed_b.worker_id == "worker-b"
            assert (
                http.post(
                    f"/v1/worker/{attempt_a2.attempt_id}/report",
                    headers=bearer(stale_token_a),
                    json={"status": "ok", "metrics": {"loss": 9.9}},
                ).status_code
                == 410
            )
            assert queue_b.report(Result(attempt=reclaimed_b, status="ok", metrics={"loss": 0.1}))
        finally:
            client_a.close()
            client_b.close()

    results = store.results("test")
    ok_results = [r for r in results if r.status == "ok"]
    assert len(ok_results) == 3
    assert {r.attempt.worker_id for r in ok_results} == {"worker-a", "worker-b"}


def test_multiple_distinct_worker_grants_and_validation(tmp_path: Path) -> None:
    path = tmp_path / "multi.sqlite"
    store = SQLiteStore(path)
    store.create_campaign(spec(max_workers=4, max_trials=4))
    store.submit(trial(1))
    store.submit(trial(2))
    reader = CampaignReader(path)

    # Validation checks on multi-grant setup.
    with pytest.raises(ValueError, match="distinct"):
        campaign_app(
            reader,
            "reader-tok",
            workers=[
                WorkerGrant("test", "worker-a", "dup-tok"),
                WorkerGrant("test", "worker-b", "dup-tok"),
            ],
        )
    with pytest.raises(ValueError, match="distinct"):
        campaign_app(
            reader,
            "shared-tok",
            workers=[WorkerGrant("test", "worker-a", "shared-tok")],
        )
    with pytest.raises(ValueError, match="worker identity"):
        campaign_app(reader, "reader-tok", worker=WorkerGrant("test", "", "tok-a"))

    grants = [
        WorkerGrant("test", "worker-a", "tok-worker-a"),
        WorkerGrant("test", "worker-b", "tok-worker-b"),
    ]
    with worker_http(path, workers=grants) as http:
        # Each grant only allows its own worker_id.
        assert (
            http.post(
                "/v1/worker/claim",
                params={"campaign_id": "test", "worker_id": "worker-b"},
                headers=bearer("tok-worker-a"),
            ).status_code
            == 403
        )
        assert (
            http.post(
                "/v1/worker/claim",
                params={"campaign_id": "test", "worker_id": "worker-a"},
                headers=bearer("tok-worker-b"),
            ).status_code
            == 403
        )

        with (
            httpx.Client(base_url=str(http.base_url), trust_env=False, timeout=10) as client_a,
            httpx.Client(base_url=str(http.base_url), trust_env=False, timeout=10) as client_b,
        ):
            queue_a = HTTPWorkerQueue(client_a, "tok-worker-a")
            queue_b = HTTPWorkerQueue(client_b, "tok-worker-b")
            attempt_a = queue_a.claim("test", "worker-a")
            attempt_b = queue_b.claim("test", "worker-b")
            assert attempt_a is not None and attempt_b is not None
            assert attempt_a.trial.trial_id != attempt_b.trial.trial_id

            # Cross-worker isolation between distinct grants.
            token_b = queue_b.claims[attempt_b.attempt_id][0]
            assert (
                http.post(
                    f"/v1/worker/{attempt_a.attempt_id}/heartbeat",
                    headers=bearer(token_b),
                ).status_code
                == 401
            )
            assert queue_a.report(Result(attempt=attempt_a, status="ok", metrics={"loss": 0.4}))
            assert queue_b.report(Result(attempt=attempt_b, status="ok", metrics={"loss": 0.2}))

    assert {r.attempt.worker_id for r in store.results("test")} == {"worker-a", "worker-b"}


def test_requeue_uses_the_grant_loss_timeout(tmp_path: Path) -> None:
    path = tmp_path / "campaign.sqlite"
    store = SQLiteStore(path)
    store.create_campaign(spec(max_attempts=2))
    store.submit(trial(1))
    attempt = store.claim("test", "worker-1")
    assert attempt is not None
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE swarm_attempts SET heartbeat_at=? WHERE attempt_id=?",
            (time.time() - 20, attempt.attempt_id),
        )
    token = bearer("test-worker-token")
    with worker_http(path) as http:  # default: the resident worker's 30s loss timeout
        assert http.post("/v1/worker/requeue", headers=token).json() == 0
    short = WorkerGrant("test", "worker-1", "test-worker-token", lost_after_seconds=10)
    with worker_http(path, worker=short) as http:
        assert http.post("/v1/worker/requeue", headers=token).json() == 1
    with pytest.raises(ValueError, match="heartbeat"):
        WorkerGrant("test", "worker-1", "tok", lost_after_seconds=5)
