"""Campaign SDK reads share the local queue and require an authenticated remote route."""

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from research_swarm import AsyncResearchClient, ResearchClient
from research_swarm.api.campaign import campaign_app
from research_swarm.swarm.interfaces import Result
from research_swarm.swarm.reader import CampaignReader
from research_swarm.swarm.store import SQLiteStore
from tests.swarm.test_store import spec


async def test_sdk_reopens_local_state_and_reads_the_same_event_page(tmp_path: Path) -> None:
    path = tmp_path / "swarm.sqlite"
    SQLiteStore(path).create_campaign(spec())
    with ResearchClient.local(tmp_path) as client:
        events = client.events(limit=1, campaign_id="test")
        budget = client.budget("test")
        campaigns = client.campaigns()
    async with AsyncResearchClient.local(tmp_path) as client_async:
        assert await client_async.events(limit=1, campaign_id="test") == events
        assert await client_async.budget("test") == budget
        assert await client_async.campaigns() == campaigns
    with pytest.raises(ValueError, match="filesystem"):
        ResearchClient.local(tmp_path, token_path=tmp_path / "missing")


def test_remote_reader_passes_credentials_only_to_its_configured_endpoint() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        ResearchClient.connect("http://remote.example.test", "synthetic")

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    with (
        httpx.Client(
            base_url="https://reader.example.test",
            transport=httpx.MockTransport(respond),
            headers={"Authorization": "Bearer synthetic"},
        ) as http,
        ResearchClient(http) as client,
    ):
        assert client.events(after=8, limit=1, campaign_id="test")["items"] == []
    (request,) = requests
    assert request.method == "GET" and request.url.path == "/v1/events"
    assert dict(request.url.params) == {"after": "8", "limit": "1", "campaign_id": "test"}
    assert request.headers["Authorization"] == "Bearer synthetic"


async def test_client_submit_candidate_and_trials_local_and_http(tmp_path: Path) -> None:
    path = tmp_path / "swarm.sqlite"
    store = SQLiteStore(path)
    store.create_campaign(spec(campaign_id="team/run", max_trials=4))

    # Local ResearchClient and AsyncResearchClient
    with ResearchClient.local(tmp_path) as local_client:
        created = local_client.submit_candidate(
            "team/run",
            {"candidate_id": "local-c1", "params": {"lr": 0.01}, "seed": 5, "fidelity": 0.5},
        )
        assert created["campaign_id"] == "team/run"
        assert created["candidate_id"] == "local-c1"
        assert created["accepted"] is True
        replay = local_client.submit_candidate(
            "team/run",
            {"candidate_id": "local-c1", "params": {"lr": 0.01}, "seed": 5, "fidelity": 0.5},
        )
        assert replay == {**created, "accepted": False}
        local_trials = local_client.trials("team/run")
        assert len(local_trials["trials"]) == 1
        assert local_trials["trials"][0]["trial_id"] == created["trial_id"]

    async with AsyncResearchClient.local(tmp_path) as async_local:
        created_async = await async_local.submit_candidate(
            "team/run",
            {"candidate_id": "async-c2", "params": {"lr": 0.02}},
        )
        assert created_async["accepted"] is True
        async_trials = await async_local.trials("team/run")
        assert len(async_trials["trials"]) == 2

    # Record an observation on the first trial to verify observed_status and score via HTTP.
    attempt = store.claim("team/run", "worker-1")
    assert attempt is not None
    assert store.report(Result(attempt=attempt, status="ok", metrics={"loss": 0.125}))

    # Remote HTTP ResearchClient wired directly to campaign_app via TestClient
    app = campaign_app(CampaignReader(path), "http-token")
    with TestClient(
        app,
        base_url="https://controller.example.test",
        headers={"Authorization": "Bearer http-token"},
    ) as http:
        client = ResearchClient(http)
        http_created = client.submit_candidate(
            "team/run",
            {"candidate_id": "http-c3", "params": {"lr": 0.05}, "parents": ["local-c1"]},
        )
        assert http_created["campaign_id"] == "team/run"
        assert http_created["candidate_id"] == "http-c3"
        assert http_created["accepted"] is True

        http_replay = client.submit_candidate(
            "team/run",
            {"candidate_id": "http-c3", "params": {"lr": 0.05}, "parents": ["local-c1"]},
        )
        assert http_replay == {**http_created, "accepted": False}

        http_trials = client.trials("team/run")
        assert http_trials["campaign_id"] == "team/run"
        assert [t["candidate_id"] for t in http_trials["trials"]] == [
            "local-c1",
            "async-c2",
            "http-c3",
        ]
        assert http_trials["trials"][0]["observed_status"] == "ok"
        assert http_trials["trials"][0]["score"] == pytest.approx(0.125)
        assert http_trials["trials"][2]["status"] == "queued"
        assert http_trials["trials"][2]["observed_status"] is None

        async_http_client = AsyncResearchClient(client)
        assert await async_http_client.trials("team/run") == http_trials
