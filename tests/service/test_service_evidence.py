"""Unabridged review data, read-only pagination, and real HTTP authorization."""

from __future__ import annotations

import base64
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from research_swarm.service.app import service_app
from research_swarm.swarm.db import connection
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.names import candidate_aliases, display_candidate_id
from research_swarm.swarm.report.evidence import trial_evidence
from research_swarm.swarm.store import SQLiteStore
from tests.service.test_shared_service import _build_two_project_config, _serve

TOKEN = {"Authorization": "Bearer tok-alpha-synthetic-12345"}
CANDIDATE_ID = "5156f93686b04c25b7ef873e5fe69bbd"


def _candidate() -> Candidate:
    return Candidate(
        candidate_id=CANDIDATE_ID,
        params={"nested": {"recipe": list(range(300))}},
        parents=("parent-1", "parent-2"),
        operator="rewrite",
        text="full text\n" * 3000,
        diff="--- a/model.py\n+++ b/model.py\n" + "+full diff\n" * 3000,
        source_revision="abc123" * 7,
    )


def _submit(store: SQLiteStore, campaign: str, trial_id: str = "review-trial") -> Trial:
    trial = Trial(
        trial_id=trial_id, campaign_id=campaign, candidate=_candidate(), seed=7, fidelity=0.5
    )
    assert store.submit(trial)
    return trial


def _history(store: SQLiteStore, campaign: str) -> None:
    first = store.claim(campaign, "worker-failed", reserve_cost=1.25)
    assert first is not None
    assert store.report(
        Result(
            attempt=first,
            status="failed",
            error="full error " * 1000,
            failure_class="command_exit",
            logs=("full log\n" * 2000, "last line"),
            metrics={f"measurement-{n}": n / 10 for n in range(200)},
            feedback={
                "summary": "full summary " * 1000,
                "case_scores": {f"case-{n}": n / 100 for n in range(200)},
                "arbitrary": {"nested": [None, True, {"detail": "kept"}]},
            },
            cost=0.75,
            input_tokens=123,
            output_tokens=456,
            peak_vram_mib=8192,
            elapsed_seconds=1.5,
        )
    )
    lost = store.claim(campaign, "worker-lost")
    assert lost is not None
    assert store.requeue_expired(campaign, before=lost.started_at + 1) == 1
    success = store.claim(campaign, "worker-ok")
    assert success is not None
    assert store.report(Result(attempt=success, status="ok", metrics={"score": 99}, cost=0.5))
    # A historical producer's extra diagnostic keys must survive without revalidation.
    with connection(store.path, write=True) as db:
        raw = json.loads(
            db.execute(
                "SELECT observation FROM swarm_attempts WHERE attempt_id=?", (first.attempt_id,)
            ).fetchone()[0]
        )
        raw["producer_diagnostic"] = {"usage": {"custom_units": 12}, "unknown": ["preserved"]}
        db.execute(
            "UPDATE swarm_attempts SET observation=? WHERE attempt_id=?",
            (json.dumps(raw), first.attempt_id),
        )


@pytest.fixture
def evidence_store(tmp_path: Path) -> SQLiteStore:
    store = SQLiteStore(tmp_path / "campaign.sqlite")
    store.create_campaign(
        CampaignSpec(
            campaign_id="review",
            project_id="alpha",
            metric="score",
            direction="maximize",
            command=("synthetic-task",),
            max_trials=10,
            max_workers=1,
            max_attempts=4,
        )
    )
    _submit(store, "review")
    _history(store, "review")
    return store


def _stored(store: SQLiteStore) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with connection(store.path, read_only=True) as db:
        trial = dict(db.execute("SELECT * FROM swarm_trials").fetchone())
        attempts = []
        for row in db.execute("SELECT * FROM swarm_attempts ORDER BY number"):
            item = dict(row)
            item["observation"] = json.loads(item["observation"])
            attempts.append(item)
    return trial, attempts


def test_full_evidence_matches_storage_and_does_not_write(evidence_store: SQLiteStore) -> None:
    trial, attempts = _stored(evidence_store)
    before = evidence_store.path.read_bytes()
    page = trial_evidence(evidence_store.path, "review", "review-trial")
    assert page == {
        "campaign_id": "review",
        "trial_id": "review-trial",
        "candidate": json.loads(json.dumps(asdict(_candidate()))),
        "trial": trial,
        "attempts": attempts,
        "total": 3,
        "next_cursor": None,
    }
    assert evidence_store.path.read_bytes() == before
    assert [a["observation"]["status"] for a in page["attempts"]] == ["failed", "lost", "ok"]


def test_pagination_freezes_membership_not_live_observation(evidence_store: SQLiteStore) -> None:
    # End-to-end retries in a second trial give us an unfinished claim to read.
    _submit(evidence_store, "review", "live-trial")
    first = evidence_store.claim("review", "first")
    assert first is not None
    evidence_store.report(Result(attempt=first, status="failed"))
    second = evidence_store.claim("review", "second")
    assert second is not None
    first_page = trial_evidence(evidence_store.path, "review", "live-trial", limit=1)
    cursor = first_page["next_cursor"]
    assert cursor is not None
    assert first_page["total"] == 2
    pending = trial_evidence(evidence_store.path, "review", "live-trial", cursor=cursor)
    assert pending["attempts"][0]["observation"] is None
    evidence_store.report(Result(attempt=second, status="failed"))
    third = evidence_store.claim("review", "third")
    assert third is not None
    last = trial_evidence(evidence_store.path, "review", "live-trial", cursor=cursor, limit=100)
    assert last["total"] == 2
    assert [a["number"] for a in last["attempts"]] == [2]
    assert last["attempts"][0]["observation"]["status"] == "failed"
    assert last["next_cursor"] is None
    assert trial_evidence(evidence_store.path, "review", "live-trial")["total"] == 3
    with pytest.raises(ValueError, match="mismatched evidence cursor"):
        trial_evidence(evidence_store.path, "review", "review-trial", cursor=cursor)


@pytest.mark.parametrize("limit", [0, 101, -1, True, 1.5])
def test_invalid_page_size(evidence_store: SQLiteStore, limit: Any) -> None:
    with pytest.raises(ValueError, match="Page size"):
        trial_evidence(evidence_store.path, "review", "review-trial", limit=limit)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"v": 2},
        {"v": 1, "scope": ["alpha", "review", "review-trial"], "after": 0, "high": 2**64},
        {"v": 1, "scope": ["alpha", "review", "review-trial"], "after": True, "high": 3},
        {"v": 1, "scope": ["alpha", "review", "review-trial"], "after": 3, "high": 1},
    ],
)
def test_invalid_cursor_payloads(evidence_store: SQLiteStore, payload: Any) -> None:
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    with pytest.raises(ValueError, match="Invalid or mismatched evidence cursor"):
        trial_evidence(evidence_store.path, "review", "review-trial", cursor=cursor)


@pytest.mark.parametrize("cursor", ["", "!", "é", "a" * 2049])
def test_invalid_cursor_encoding(evidence_store: SQLiteStore, cursor: str) -> None:
    with pytest.raises(ValueError, match="Invalid or mismatched evidence cursor"):
        trial_evidence(evidence_store.path, "review", "review-trial", cursor=cursor)


@pytest.mark.parametrize("project,campaign", [("beta", "review"), ("alpha", "other")])
def test_cursor_rejects_other_project_or_campaign(
    evidence_store: SQLiteStore, tmp_path: Path, project: str, campaign: str
) -> None:
    cursor = trial_evidence(evidence_store.path, "review", "review-trial", limit=1)["next_cursor"]
    other = SQLiteStore(tmp_path / "other.sqlite")
    other.create_campaign(
        CampaignSpec(
            campaign_id=campaign,
            project_id=project,
            metric="score",
            direction="maximize",
            command=("synthetic-task",),
            max_trials=2,
            max_workers=1,
        )
    )
    _submit(other, campaign)
    with pytest.raises(ValueError, match="mismatched evidence cursor"):
        trial_evidence(other.path, campaign, "review-trial", cursor=cursor)


def test_default_page_bound_and_read_only_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite"
    with pytest.raises(ValueError, match="Cannot read"):
        trial_evidence(path, "review", "trial")
    assert not path.exists()
    store = SQLiteStore(path)
    store.create_campaign(
        CampaignSpec(
            campaign_id="review",
            metric="score",
            direction="maximize",
            command=("synthetic-task",),
            max_trials=2,
            max_workers=1,
            max_attempts=30,
        )
    )
    _submit(store, "review")
    for _ in range(26):
        attempt = store.claim("review", "retrying")
        assert attempt is not None
        assert store.report(Result(attempt=attempt, status="failed"))
    first = trial_evidence(path, "review", "review-trial")
    assert len(first["attempts"]) == 25
    assert first["total"] == 26
    second = trial_evidence(path, "review", "review-trial", cursor=first["next_cursor"])
    assert [a["number"] for a in second["attempts"]] == [26]
    assert second["next_cursor"] is None
    assert len(trial_evidence(path, "review", "review-trial", limit=100)["attempts"]) == 26


def test_unknown_and_empty_trial(evidence_store: SQLiteStore) -> None:
    with pytest.raises(ValueError, match="Unknown campaign"):
        trial_evidence(evidence_store.path, "missing", "review-trial")
    with pytest.raises(ValueError, match="Unknown trial"):
        trial_evidence(evidence_store.path, "review", "missing")
    _submit(evidence_store, "review", "queued-trial")
    page = trial_evidence(evidence_store.path, "review", "queued-trial")
    assert page["attempts"] == []
    assert page["total"] == 0
    assert page["next_cursor"] is None


def test_real_http_review_contract_and_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, alpha_rev, beta_rev, *_ = _build_two_project_config(tmp_path)
    config = config.model_copy(
        update={
            "runners": {"py-cpu": config.runners["py-cpu"].model_copy(update={"max_attempts": 4})}
        }
    )
    monkeypatch.setenv("SWARM_REVIEW_TEST_SECRET", "environment-must-not-leak")
    with _serve(config) as (url, _), httpx.Client(base_url=url) as http:
        for project, revision, token in [
            ("alpha", alpha_rev, TOKEN),
            ("beta", beta_rev, {"Authorization": "Bearer tok-beta-synthetic-67890"}),
        ]:
            created = http.post(
                f"/v1/projects/{project}/campaigns",
                headers=token,
                json={
                    "campaign_id": "review",
                    "revision": revision,
                    "start": False,
                    "max_attempts": 4,
                    "max_trials": 10,
                    "wait_for_candidates": True,
                },
            )
            assert created.status_code == 201, created.text
        store = SQLiteStore(config.state_dir / "campaigns/alpha/review/swarm.sqlite")
        _submit(store, "review")
        _history(store, "review")
        base = "/v1/projects/alpha/campaigns/review"
        candidate_url = base + "/candidate"
        evidence_url = base + "/trials/review-trial/evidence"
        aliases = candidate_aliases([CANDIDATE_ID])
        for identifier in [CANDIDATE_ID, aliases[CANDIDATE_ID]]:
            response = http.get(candidate_url, headers=TOKEN, params={"identifier": identifier})
            assert response.status_code == 200
            assert response.json() == {
                "campaign_id": "review",
                "candidate_id": CANDIDATE_ID,
                "candidate_alias": aliases[CANDIDATE_ID],
                "candidate": json.loads(json.dumps(asdict(_candidate()))),
            }
        trial, expected = _stored(store)
        all_attempts = []
        cursor = None
        for index in range(3):
            params: dict[str, Any] = {"limit": 1}
            if cursor:
                params["cursor"] = cursor
            response = http.get(evidence_url, headers=TOKEN, params=params)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            page = response.json()
            assert set(page) == {
                "campaign_id",
                "trial_id",
                "candidate",
                "trial",
                "attempts",
                "total",
                "next_cursor",
            }
            assert page["candidate"] == json.loads(json.dumps(asdict(_candidate())))
            assert page["trial"] == trial
            assert page["total"] == 3
            all_attempts.extend(page["attempts"])
            cursor = page["next_cursor"]
            assert (cursor is None) == (index == 2)
            for forbidden in [
                str(tmp_path),
                "tok-alpha-synthetic-12345",
                "tok-beta-synthetic-67890",
                "environment-must-not-leak",
            ]:
                assert forbidden not in response.text
        assert all_attempts == expected
        for endpoint in [candidate_url + "?identifier=" + CANDIDATE_ID, evidence_url]:
            assert http.get(endpoint).status_code == 401
            assert http.get(endpoint, headers={"Authorization": "Bearer wrong"}).status_code == 401
            assert (
                http.get(
                    endpoint, headers={"Authorization": "Bearer tok-beta-synthetic-67890"}
                ).status_code
                == 403
            )
            assert (
                http.get(
                    endpoint.replace("/alpha/", "/beta/"),
                    headers={"Authorization": "Bearer tok-beta-synthetic-67890"},
                ).status_code
                == 404
            )
            assert (
                http.get(endpoint.replace("/review/", "/missing/"), headers=TOKEN).status_code
                == 404
            )
        assert (
            http.get(evidence_url.replace("review-trial", "missing"), headers=TOKEN).status_code
            == 404
        )
        assert (
            http.get(candidate_url, headers=TOKEN, params={"identifier": "missing"}).status_code
            == 404
        )
        for limit in [0, 101]:
            assert http.get(evidence_url, headers=TOKEN, params={"limit": limit}).status_code == 422
        assert http.get(evidence_url, headers=TOKEN, params={"cursor": "!"}).status_code == 400
        assert http.get(evidence_url, headers=TOKEN).json()["attempts"] == expected


def test_http_alias_ambiguity_and_exact_id_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, revision, *_ = _build_two_project_config(tmp_path)
    with TestClient(service_app(config, manage_supervisor=False)) as http:
        created = http.post(
            "/v1/projects/alpha/campaigns",
            headers=TOKEN,
            json={
                "campaign_id": "aliases",
                "revision": revision,
                "start": False,
                "max_trials": 10,
                "wait_for_candidates": True,
            },
        )
        assert created.status_code == 201, created.text
        store = SQLiteStore(config.state_dir / "campaigns/alpha/aliases/swarm.sqlite")
        # Simulate a deterministic derived-alias collision, without changing resolution.
        second_id = "a" * 32
        alias = display_candidate_id(CANDIDATE_ID)
        original_display = display_candidate_id
        monkeypatch.setattr(
            "research_swarm.swarm.names.display_candidate_id",
            lambda cid: alias if cid in {CANDIDATE_ID, second_id} else original_display(cid),
        )
        for cid in [CANDIDATE_ID, second_id]:
            store.submit(
                Trial(
                    trial_id=cid,
                    campaign_id="aliases",
                    candidate=Candidate(candidate_id=cid),
                    seed=0,
                    fidelity=1.0,
                )
            )
        endpoint = "/v1/projects/alpha/campaigns/aliases/candidate"
        ambiguous = http.get(endpoint, headers=TOKEN, params={"identifier": alias})
        assert ambiguous.status_code == 400
        assert "Ambiguous candidate alias" in ambiguous.json()["detail"]
        for cid, handle in candidate_aliases([CANDIDATE_ID, second_id]).items():
            for identifier in [cid, handle]:
                response = http.get(endpoint, headers=TOKEN, params={"identifier": identifier})
                assert response.status_code == 200
                assert response.json()["candidate_id"] == cid
        store.submit(
            Trial(
                trial_id="named",
                campaign_id="aliases",
                candidate=Candidate(candidate_id=alias),
                seed=0,
                fidelity=1.0,
            )
        )
        assert (
            http.get(endpoint, headers=TOKEN, params={"identifier": alias}).json()["candidate_id"]
            == alias
        )
