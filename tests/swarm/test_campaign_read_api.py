from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp import Client, StdioServerParameters

import research_swarm
from research_swarm.api.campaign import campaign_app
from research_swarm.swarm.interfaces import Result
from research_swarm.swarm.reader import CampaignReader
from research_swarm.swarm.report import CampaignReader as ReportReader
from research_swarm.swarm.store import SQLiteStore
from tests.swarm.test_store import spec, trial


def test_missing_campaign_fails_consistently_without_selecting_a_neighbor(tmp_path: Path) -> None:
    path = tmp_path / "campaign.db"
    queue = SQLiteStore(path)
    queue.create_campaign(spec())
    queue.submit(trial(1))
    legacy, current = CampaignReader(path), ReportReader(path)
    for read in (legacy.snapshot, current.budget):
        with pytest.raises(ValueError, match="^Unknown campaign absent$"):
            read("absent")
    assert legacy.budget("test") == current.budget("test")
    assert current.budget("test")["trials"] == 1


def test_budget_and_snapshot_on_archive_without_selection_column(tmp_path: Path) -> None:
    path = tmp_path / "archive.db"
    SQLiteStore(path).create_campaign(spec())
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("ALTER TABLE swarm_campaigns DROP COLUMN selected_trial_id")
    original = path.read_bytes()
    reader = CampaignReader(path)
    assert reader.budget("test")["trials"] == 0
    with pytest.raises(
        ValueError, match="Cannot read the campaign database: no such column: selected_trial_id"
    ):
        reader.snapshot("test")
    assert path.read_bytes() == original
    assert set(tmp_path.iterdir()) == {path}


async def test_sdk_http_and_stdio_read_same_database(tmp_path: Path) -> None:
    path = tmp_path / "campaign.db"
    queue = SQLiteStore(path)
    queue.create_campaign(spec())
    queue.submit(trial(1))
    queue.create_campaign(spec(campaign_id="second"))
    reader = CampaignReader(path)
    with TestClient(campaign_app(reader, "synthetic-reader")) as http:
        for route in (
            "/v1/campaigns",
            "/v1/events",
            "/v1/campaigns/test/view",
            "/v1/campaigns/test/budget",
        ):
            assert http.get(route).status_code == 401
            assert http.get(route, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert http.get("/").status_code == 200
        http.headers["Authorization"] = "Bearer synthetic-reader"
        page = http.get("/v1/campaigns", params={"limit": 1}).json()
        assert page == reader.campaigns(limit=1)
        assert (
            http.get("/v1/campaigns", params={"cursor": page["next_cursor"]}).json()["items"][0][
                "id"
            ]
            == "test"
        )
        assert http.get("/v1/campaigns/test/budget").json() == reader.budget("test")
        assert http.get("/v1/campaigns/test/view").status_code == 200
        assert http.get("/v1/campaigns/missing/snapshot").status_code == 404
        assert http.get("/v1/events", params={"campaign_id": "test"}).json() == reader.events(
            campaign_id="test"
        )
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "research_swarm", "mcp", "--db", str(path)],
        env={"PYTHONPATH": str(Path(research_swarm.__file__).resolve().parent.parent)},
    )
    async with Client(params, read_timeout_seconds=10, cache=None) as agent:
        tools = (await agent.list_tools()).tools
        by_name = {tool.name: tool for tool in tools}
        assert set(by_name) == {
            "research_campaigns",
            "research_campaign_snapshot",
            "research_budget",
            "research_events",
            "research_trials",
            "research_submit_candidate",
        }
        for name in (
            "research_campaigns",
            "research_campaign_snapshot",
            "research_budget",
            "research_events",
            "research_trials",
        ):
            ann = by_name[name].annotations
            assert ann is not None and ann.read_only_hint is True
        write_ann = by_name["research_submit_candidate"].annotations
        assert write_ann is not None
        assert write_ann.read_only_hint is False
        assert write_ann.destructive_hint is False
        result = await agent.call_tool("research_budget", {"campaign_id": "test"})
        assert not result.is_error
        assert json.loads(result.content[0].text) == reader.budget("test")
        submitted = await agent.call_tool(
            "research_submit_candidate",
            {
                "campaign_id": "test",
                "candidate_id": "mcp-cand-1",
                "params": {"lr": 0.01},
                "parents": ["candidate-1"],
                "operator": "llm",
                "family": "prompt",
                "seed": 7,
                "fidelity": 0.5,
            },
        )
        assert not submitted.is_error
        payload = json.loads(submitted.content[0].text)
        assert payload["campaign_id"] == "test"
        assert payload["candidate_id"] == "mcp-cand-1"
        assert payload["accepted"] is True
        replay = await agent.call_tool(
            "research_submit_candidate",
            {
                "campaign_id": "test",
                "candidate_id": "mcp-cand-1",
                "params": {"lr": 0.01},
                "parents": ["candidate-1"],
                "operator": "llm",
                "family": "prompt",
                "seed": 7,
                "fidelity": 0.5,
            },
        )
        assert not replay.is_error
        replay_payload = json.loads(replay.content[0].text)
        assert replay_payload["trial_id"] == payload["trial_id"]
        assert replay_payload["accepted"] is False
        listed = await agent.call_tool("research_trials", {"campaign_id": "test"})
        assert not listed.is_error
        trials_payload = json.loads(listed.content[0].text)
        assert trials_payload == reader.trials("test")
        assert [item["candidate_id"] for item in trials_payload["trials"]] == [
            "candidate-1",
            "mcp-cand-1",
        ]
        mcp_trial = trials_payload["trials"][1]
        assert mcp_trial["trial_id"] == payload["trial_id"]
        assert mcp_trial["seed"] == 7
        assert mcp_trial["fidelity"] == 0.5
        assert mcp_trial["candidate"]["params"] == {"lr": 0.01}
        assert mcp_trial["candidate"]["parents"] == ["candidate-1"]
        assert mcp_trial["observed_status"] is None
        assert mcp_trial["score"] is None


def test_http_submit_candidate_trials_idempotency_and_limits(tmp_path: Path) -> None:
    path = tmp_path / "campaign.db"
    queue = SQLiteStore(path)
    queue.create_campaign(spec(campaign_id="team/exp", max_trials=2))
    queue.create_campaign(
        spec(
            campaign_id="work-limited",
            max_trials=10,
            max_attempts=1,
            full_fidelity_work=10,
            max_search_work=10,
        )
    )
    reader = CampaignReader(path)
    with TestClient(campaign_app(reader, "api-secret")) as http:
        assert (
            http.post(
                "/v1/campaigns/team%2Fexp/candidates",
                json={"candidate_id": "c1", "params": {"x": 1}},
            ).status_code
            == 401
        )
        assert http.get("/v1/campaigns/team%2Fexp/trials").status_code == 401
        http.headers["Authorization"] = "Bearer api-secret"

        body = {
            "candidate_id": "cand-a",
            "params": {"lr": 0.1},
            "parents": ["root"],
            "operator": "agent",
            "family": "tuned",
            "text": "try smaller lr",
            "seed": 42,
            "fidelity": 1.0,
        }
        first = http.post("/v1/campaigns/team%2Fexp/candidates", json=body)
        assert first.status_code == 200
        assert first.headers["cache-control"] == "no-store"
        first_data = first.json()
        assert first_data["campaign_id"] == "team/exp"
        assert first_data["candidate_id"] == "cand-a"
        assert first_data["accepted"] is True

        # Idempotent replay returns accepted=False with the same deterministic trial_id.
        dup = http.post("/v1/campaigns/team%2Fexp/candidates", json=body)
        assert dup.status_code == 200
        assert dup.json() == {**first_data, "accepted": False}

        # Conflicting candidate params for the same identity returns 409.
        conflict = http.post(
            "/v1/campaigns/team%2Fexp/candidates",
            json={**body, "params": {"lr": 0.9}},
        )
        assert conflict.status_code == 409

        # Finish the first trial and verify GET /trials returns latest observed status and score.
        attempt = queue.claim("team/exp", "worker-1")
        assert attempt is not None
        assert attempt.trial.trial_id == first_data["trial_id"]
        assert queue.report(Result(attempt=attempt, status="ok", metrics={"loss": 0.25}))

        second = http.post(
            "/v1/campaigns/team%2Fexp/candidates",
            json={"candidate_id": "cand-b", "params": {"lr": 0.05}},
        )
        assert second.status_code == 200
        assert second.json()["accepted"] is True

        # Trial budget (max_trials=2) is now exhausted.
        exhausted = http.post(
            "/v1/campaigns/team%2Fexp/candidates",
            json={"candidate_id": "cand-c", "params": {"lr": 0.02}},
        )
        assert exhausted.status_code == 409
        assert "budget" in exhausted.json()["detail"].lower()

        # Unknown campaign returns 404.
        assert (
            http.post(
                "/v1/campaigns/missing/candidates",
                json={"candidate_id": "cand-x"},
            ).status_code
            == 404
        )
        assert http.get("/v1/campaigns/missing/trials").status_code == 404

        # Validation failures: invalid fidelity / seed -> 400; invalid model fields -> 422.
        assert (
            http.post(
                "/v1/campaigns/team%2Fexp/candidates",
                json={"candidate_id": "bad-fid", "fidelity": 0.0},
            ).status_code
            == 400
        )
        assert (
            http.post(
                "/v1/campaigns/team%2Fexp/candidates",
                json={"candidate_id": "bad-seed", "seed": 2**60},
            ).status_code
            == 400
        )
        assert (
            http.post(
                "/v1/campaigns/team%2Fexp/candidates",
                json={"candidate_id": ""},
            ).status_code
            == 422
        )
        assert (
            http.post(
                "/v1/campaigns/team%2Fexp/candidates",
                json={"candidate_id": "x" * 129},
            ).status_code
            == 422
        )

        # Search-work limit exhaustion returns 409.
        ok_work = http.post(
            "/v1/campaigns/work-limited/candidates",
            json={"candidate_id": "w1", "fidelity": 1.0},
        )
        assert ok_work.status_code == 200
        over_work = http.post(
            "/v1/campaigns/work-limited/candidates",
            json={"candidate_id": "w2", "fidelity": 0.5},
        )
        assert over_work.status_code == 409

        # GET /trials reflects both observed and queued trials.
        listed = http.get("/v1/campaigns/team%2Fexp/trials")
        assert listed.status_code == 200
        trials_data = listed.json()
        assert trials_data["campaign_id"] == "team/exp"
        assert len(trials_data["trials"]) == 2
        first_trial, second_trial = trials_data["trials"]
        assert first_trial["trial_id"] == first_data["trial_id"]
        assert first_trial["candidate"]["candidate_id"] == "cand-a"
        assert first_trial["seed"] == 42
        assert first_trial["fidelity"] == 1.0
        assert first_trial["status"] == "ok"
        assert first_trial["observed_status"] == "ok"
        assert first_trial["score"] == pytest.approx(0.25)
        assert second_trial["candidate"]["candidate_id"] == "cand-b"
        assert second_trial["status"] == "queued"
        assert second_trial["observed_status"] is None
        assert second_trial["score"] is None
