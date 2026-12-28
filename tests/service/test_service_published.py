"""Publishing locally run campaigns to the shared service as read-only campaigns."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from research_swarm.cli import main as cli_main
from research_swarm.publish import (
    PublishError,
    PublishOptions,
    backup_campaign,
    publish_loop,
    upload_copy,
)
from research_swarm.service.app import service_app
from research_swarm.service.config import ProjectProfile, ServiceConfig
from research_swarm.service.registry import ServiceRegistry
from research_swarm.swarm.cli_ux import submit_cli_candidate
from research_swarm.swarm.command import run_spec
from research_swarm.swarm.interfaces import CampaignSpec, Candidate
from research_swarm.swarm.report import CampaignReader
from tests.service.test_shared_service import _build_two_project_config, _free_port, _serve

ALPHA_TOKEN = "tok-alpha-synthetic-12345"
BETA_TOKEN = "tok-beta-synthetic-67890"
_EVAL = """\
import json, os, pathlib, time
trial = json.loads(pathlib.Path(os.environ["SWARM_TRIAL"]).read_text())
params = trial["candidate"]["params"]
time.sleep(float(params.get("sleep", 0.0)))
pathlib.Path(os.environ["SWARM_METRICS"]).write_text(json.dumps({"score": params["x"]}))
"""


def _config(tmp_path: Path, **alpha: Any) -> ServiceConfig:
    config, *_ = _build_two_project_config(tmp_path)
    projects = dict(config.projects)
    projects["alpha"] = projects["alpha"].model_copy(update={"allow_published": True, **alpha})
    return config.model_copy(update={"projects": projects})


def _task(tmp_path: Path) -> Path:
    task = tmp_path / "local_task"
    task.mkdir(exist_ok=True)
    (task / "eval.py").write_text(_EVAL, encoding="utf-8")
    return task


def _spec(
    tmp_path: Path, campaign_id: str = "mac-run", count: int = 3, extra: int = 0
) -> CampaignSpec:
    return CampaignSpec(
        campaign_id=campaign_id,
        metric="score",
        direction="maximize",
        command=(sys.executable, "eval.py"),
        task_dir=str(_task(tmp_path)),
        max_trials=count + extra,
        max_workers=1,
        evaluation_mode="direct",
        candidates=tuple(
            Candidate(candidate_id=f"c{i}", params={"x": float(i)}) for i in range(count)
        ),
    )


@pytest.fixture
def local_db(tmp_path: Path) -> Path:
    db = tmp_path / "mac" / "local.sqlite"
    db.parent.mkdir()
    _, code = run_spec(_spec(tmp_path), db)
    assert code == 0
    return db


def _auth(token: str = ALPHA_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _copy(local_db: Path, tmp_path: Path, name: str = "copy.sqlite") -> Path:
    target = tmp_path / name
    target.unlink(missing_ok=True)
    backup_campaign(local_db, "mac-run", target)
    return target


def _put(http: TestClient, path: Path | bytes, campaign: str = "mac-run", **kw: Any) -> Any:
    body = path if isinstance(path, bytes) else path.read_bytes()
    headers = kw.pop("headers", _auth())
    return http.put(
        f"/v1/projects/{kw.pop('project', 'alpha')}/published/{campaign}",
        content=body,
        params={"host_label": kw.pop("host_label", "test-mac")},
        headers=headers,
    )


@pytest.fixture
def http(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(service_app(_config(tmp_path), manage_supervisor=False)) as client:
        yield client


def test_backup_keeps_only_the_published_campaign(tmp_path: Path, local_db: Path) -> None:
    _, code = run_spec(_spec(tmp_path, "other-run", 1), local_db)
    assert code == 0
    copy = _copy(local_db, tmp_path)
    with closing(sqlite3.connect(copy)) as db:
        assert [r[0] for r in db.execute("SELECT campaign_id FROM swarm_campaigns")] == ["mac-run"]
        assert db.execute("SELECT COUNT(*) FROM swarm_trials").fetchone()[0] == 3
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    with pytest.raises(ValueError, match="Unknown campaign"):
        backup_campaign(local_db, "missing", tmp_path / "missing.sqlite")


def test_backup_strips_a_panel_study_sharing_the_queue_file(
    tmp_path: Path, local_db: Path, http: TestClient
) -> None:
    with closing(sqlite3.connect(local_db)) as db, db:
        db.executescript(
            "CREATE TABLE panel_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE panel_looks (id INTEGER PRIMARY KEY, role TEXT NOT NULL,"
            " candidate TEXT NOT NULL, seed INTEGER NOT NULL, score REAL);"
        )
        db.execute("INSERT INTO panel_state VALUES ('campaign:other-run', 'secret-binding')")
        db.execute(
            "INSERT INTO panel_looks(role, candidate, seed, score) "
            "VALUES ('confirmation', 'other-candidate', 7, 0.5)"
        )
    copy = _copy(local_db, tmp_path)
    with closing(sqlite3.connect(copy)) as db:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_schema")}
    assert not names & {"panel_state", "panel_looks"}
    raw = copy.read_bytes()
    assert b"secret-binding" not in raw and b"other-candidate" not in raw
    assert _put(http, copy).status_code == 201
    with closing(sqlite3.connect(local_db)) as db:  # the local study is untouched
        assert db.execute("SELECT COUNT(*) FROM panel_looks").fetchone()[0] == 1


def test_published_campaign_reads_match_local_and_lifecycle_is_read_only(
    tmp_path: Path, local_db: Path, http: TestClient
) -> None:
    created = _put(http, _copy(local_db, tmp_path))
    assert created.status_code == 201, created.text
    meta = created.json()
    assert meta["desired_state"] == meta["runtime_state"] == "published"
    assert meta["provenance"]["host_label"] == "test-mac"
    assert meta["provenance"]["revision"]["trials"] == 3
    assert meta["summary"]["trials"] == 3
    assert "campaign_db" not in meta

    base = "/v1/projects/alpha/campaigns/mac-run"
    listed = http.get("/v1/projects/alpha/campaigns", headers=_auth()).json()["items"]
    assert [(c["campaign_id"], c["runtime_state"]) for c in listed] == [("mac-run", "published")]
    local = CampaignReader(local_db)
    snapshot = http.get(f"{base}/snapshot", headers=_auth()).json()
    expected = local.snapshot("mac-run")
    for key in ("campaign_revision", "campaign_state", "observed_cohorts", "recorded_selection"):
        assert snapshot[key] == expected[key]
    assert http.get(f"{base}/trials", headers=_auth()).json() == local.trials("mac-run")
    events = http.get(f"{base}/events", headers=_auth()).json()
    assert events["campaign"] == local.events(campaign_id="mac-run")
    assert [item["kind"] for item in events["lifecycle"]["items"]] == ["published"]
    trial_id = local.trials("mac-run")["trials"][0]["trial_id"]
    evidence = http.get(f"{base}/trials/{trial_id}/evidence", headers=_auth())
    assert evidence.status_code == 200, evidence.text
    candidate = http.get(f"{base}/candidate", params={"identifier": "c2"}, headers=_auth())
    assert candidate.json() == local.candidate("mac-run", "c2")
    report = http.get(f"{base}/report", headers=_auth())
    assert report.status_code == 200 and "mac-run" in report.text
    result = http.get(f"{base}/result", headers=_auth()).json()
    assert result["selected"]["candidate_id"] == "c2"
    assert http.get(f"{base}/artifacts", headers=_auth()).json()["items"] == []

    for action in ("start", "pause", "resume", "cancel"):
        refused = http.post(f"{base}/{action}", headers=_auth())
        assert refused.status_code == 409, (action, refused.text)
        assert "read-only" in refused.json()["detail"]
    submitted = http.post(
        f"{base}/candidates", json={"candidate_id": "c9", "params": {"x": 9}}, headers=_auth()
    )
    assert submitted.status_code == 409
    assert http.get(base, headers=_auth()).json()["desired_state"] == "published"


def test_older_uploads_are_rejected_and_newer_ones_replace(
    tmp_path: Path, http: TestClient
) -> None:
    local_db = tmp_path / "progressing.sqlite"
    spec = _spec(tmp_path, extra=1)
    assert run_spec(spec, local_db)[1] == 0
    current = _copy(local_db, tmp_path)
    older = _copy(local_db, tmp_path, "older.sqlite")
    with closing(sqlite3.connect(older)) as db, db:
        db.execute("DELETE FROM swarm_events WHERE id=(SELECT MAX(id) FROM swarm_events)")
    assert _put(http, current).status_code == 201
    assert _put(http, current).status_code == 200  # identical revision is idempotent
    stale = _put(http, older)
    assert stale.status_code == 409
    assert "older" in stale.json()["detail"]

    submit_cli_candidate(local_db, "mac-run", candidate_id="late", params_json='{"x": 9.0}')
    assert run_spec(spec, local_db)[1] == 0
    assert len(CampaignReader(local_db).trials("mac-run")["trials"]) == 4
    newer = _copy(local_db, tmp_path, "newer.sqlite")
    advanced = _put(http, newer, host_label="second-mac")
    assert advanced.status_code == 200, advanced.text
    assert advanced.json()["provenance"]["host_label"] == "second-mac"
    trials = http.get("/v1/projects/alpha/campaigns/mac-run/trials", headers=_auth()).json()
    assert trials == CampaignReader(local_db).trials("mac-run")
    assert _put(http, current).status_code == 409


def test_invalid_uploads_are_rejected(tmp_path: Path, local_db: Path, http: TestClient) -> None:
    good = _copy(local_db, tmp_path)
    assert _put(http, b"not a database at all" * 10).status_code == 400
    assert _put(http, b"").status_code == 400
    truncated = good.read_bytes()
    corrupt = truncated[:4096] + os.urandom(len(truncated) - 4096)
    assert _put(http, corrupt).status_code == 400
    wal = _put(http, local_db)  # raw WAL-mode file, not a publish copy
    assert wal.status_code == 400 and "rollback journal" in wal.json()["detail"]
    wrong = _put(http, good, campaign="someone-else")
    assert wrong.status_code == 400 and "exactly campaign" in wrong.json()["detail"]

    for statement in (
        "CREATE VIEW sneaky AS SELECT 1",
        "CREATE TRIGGER sneaky AFTER INSERT ON swarm_events BEGIN SELECT 1; END",
        "CREATE TABLE extra (x)",
        "CREATE TABLE panel_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ):
        tampered = _copy(local_db, tmp_path, "tampered.sqlite")
        with closing(sqlite3.connect(tampered)) as db, db:
            db.execute(statement)
        assert _put(http, tampered).status_code == 400, statement
    assert http.get("/v1/projects/alpha/campaigns", headers=_auth()).json()["items"] == []
    leftovers = list((tmp_path / "service_state" / "published" / "alpha").rglob("*"))
    assert all(not p.name.startswith(".upload-") for p in leftovers)


def test_publish_auth_opt_in_size_and_service_campaign_conflict(
    tmp_path: Path, local_db: Path
) -> None:
    config = _config(tmp_path, max_published_bytes=64 * 1024)
    good = _copy(local_db, tmp_path)
    with TestClient(service_app(config, manage_supervisor=False)) as http:
        assert _put(http, good, headers={}).status_code == 401
        assert _put(http, good, headers=_auth(BETA_TOKEN)).status_code == 403
        assert _put(http, good, project="beta", headers=_auth(BETA_TOKEN)).status_code == 403
        too_big = b"x" * (64 * 1024 + 1)
        assert _put(http, too_big).status_code == 413

        def chunks() -> Iterator[bytes]:
            for _ in range(65):
                yield b"y" * 1024

        streamed = http.put(
            "/v1/projects/alpha/published/mac-run", content=chunks(), headers=_auth()
        )
        assert streamed.status_code == 413

    registry = ServiceRegistry(config.registry_db)
    registry.create(
        project_id="alpha",
        campaign_id="mac-run",
        idempotency_key=None,
        request_digest="d",
        runner_id="py-cpu",
        start=False,
        campaign_db=tmp_path / "unused.sqlite",
        staged_dir=tmp_path,
        workspace_dir=tmp_path,
        provenance={"resolved_revision": "r"},
        spec_dict={},
        requested={},
    )
    projects = dict(config.projects)
    projects["alpha"] = projects["alpha"].model_copy(update={"max_published_bytes": 1 << 28})
    roomy = config.model_copy(update={"projects": projects})
    with TestClient(service_app(roomy, manage_supervisor=False)) as http:
        clash = _put(http, good)
        assert clash.status_code == 409 and "managed by this service" in clash.json()["detail"]


def test_project_opt_in_defaults_off() -> None:
    assert ProjectProfile.model_fields["allow_published"].default is False


def test_publish_retries_while_service_is_down(tmp_path: Path, local_db: Path) -> None:
    calls: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(len(request.content))
        if len(calls) < 3:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json={"campaign_id": "mac-run"})

    options = PublishOptions(
        database=local_db,
        campaign_id="mac-run",
        service="http://service.invalid",
        project_id="alpha",
        max_backoff=0.01,
    )
    with httpx.Client(transport=httpx.MockTransport(flaky)) as client:
        result = publish_loop(options, client=client)
    assert (result.uploads, result.failures, result.exit_reason) == (1, 2, "published")
    assert calls[-1] > 0

    unreachable = PublishOptions(
        database=local_db,
        campaign_id="mac-run",
        service=f"http://127.0.0.1:{_free_port()}",
        project_id="alpha",
        retries=2,
        max_backoff=0.01,
        timeout=2.0,
    )
    result = publish_loop(unreachable)
    assert (result.uploads, result.failures, result.exit_reason) == (0, 3, "unreachable")
    assert CampaignReader(local_db).snapshot("mac-run")["campaign_state"] == "completed"


def test_permanent_rejection_raises(tmp_path: Path, local_db: Path) -> None:
    options = PublishOptions(
        database=local_db, campaign_id="mac-run", service="http://svc", project_id="alpha"
    )
    rejected = httpx.MockTransport(lambda r: httpx.Response(409, json={"detail": "older"}))
    with httpx.Client(transport=rejected) as client, pytest.raises(PublishError, match="409"):
        upload_copy(client, options, _copy(local_db, tmp_path))


def test_run_and_publish_cli_against_live_service(tmp_path: Path) -> None:
    config = _config(tmp_path)
    task = _task(tmp_path)
    spec = tmp_path / "mac" / "spec.yaml"
    spec.parent.mkdir()
    spec.write_text(
        yaml.safe_dump(
            {
                "campaign_id": "mac-live",
                "metric": "score",
                "direction": "maximize",
                "command": [sys.executable, "eval.py"],
                "task_dir": str(task),
                "max_trials": 5,
                "max_workers": 1,
                "evaluation_mode": "direct",
                "candidates": [
                    {"candidate_id": f"c{i}", "params": {"x": float(i), "sleep": 0.3}}
                    for i in range(5)
                ],
            }
        ),
        encoding="utf-8",
    )
    db = spec.parent / "local.sqlite"
    token = tmp_path / "tokens" / "alpha.tok"
    with _serve(config) as (url, _supervisor):
        code = cli_main(
            [
                "run",
                str(spec),
                "--db",
                str(db),
                "--quiet",
                "--publish",
                url,
                "--project",
                "alpha",
                "--publish-token-file",
                str(token),
                "--publish-every",
                "0.2",
                "--host-label",
                "mac-mini",
            ]
        )
        assert code == 0
        local = CampaignReader(db)
        status = httpx.get(f"{url}/v1/projects/alpha/campaigns/mac-live", headers=_auth()).json()
        assert status["runtime_state"] == "published"
        assert status["provenance"]["host_label"] == "mac-mini"
        assert status["generation"] >= 2  # published repeatedly while it progressed
        remote = httpx.get(
            f"{url}/v1/projects/alpha/campaigns/mac-live/trials", headers=_auth()
        ).json()
        assert remote == local.trials("mac-live")
        assert len(remote["trials"]) == 5

        # A standalone publish of the finished campaign is an idempotent replay.
        code = cli_main(
            [
                "publish",
                "--db",
                str(db),
                "--campaign",
                "mac-live",
                "--service",
                url,
                "--project",
                "alpha",
                "--token-file",
                str(token),
                "--every",
                "0.1",
            ]
        )
        assert code == 0
        snapshot = httpx.get(
            f"{url}/v1/projects/alpha/campaigns/mac-live/snapshot", headers=_auth()
        ).json()
        assert snapshot["campaign_revision"] == local.snapshot("mac-live")["campaign_revision"]
        assert snapshot["campaign_state"] == "completed"


def test_run_without_service_still_completes(tmp_path: Path, capsys: Any) -> None:
    spec = tmp_path / "spec.yaml"
    spec.write_text(
        json.dumps(
            {
                "campaign_id": "offline",
                "metric": "score",
                "direction": "maximize",
                "command": [sys.executable, "eval.py"],
                "task_dir": str(_task(tmp_path)),
                "max_trials": 2,
                "max_workers": 1,
                "evaluation_mode": "direct",
                "candidates": [{"candidate_id": "a", "params": {"x": 1.0}}],
            }
        ),
        encoding="utf-8",
    )
    code = cli_main(
        [
            "run",
            str(spec),
            "--db",
            str(tmp_path / "offline.sqlite"),
            "--quiet",
            "--publish",
            f"http://127.0.0.1:{_free_port()}",
            "--project",
            "alpha",
            "--publish-every",
            "0.1",
        ]
    )
    assert code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["publish"]["uploads"] == 0
    assert output["publish"]["exit_reason"] == "stopped_unpublished"


def test_concurrent_publishers_never_regress(tmp_path: Path, local_db: Path) -> None:
    config = _config(tmp_path)
    copies = [_copy(local_db, tmp_path, f"c{i}.sqlite") for i in range(4)]
    with TestClient(service_app(config, manage_supervisor=False)) as http:
        statuses: list[int] = []

        def send(path: Path) -> None:
            statuses.append(_put(http, path).status_code)

        threads = [threading.Thread(target=send, args=(path,)) for path in copies]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(statuses) == [200, 200, 200, 201]
