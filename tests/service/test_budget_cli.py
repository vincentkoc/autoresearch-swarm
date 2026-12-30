"""Exercise service CLI and SDK budget requests without a live controller."""

import json
from pathlib import Path

import httpx
import pytest

from research_swarm import AsyncResearchClient
from research_swarm.cli import main

CONTROLLER = "https://service.example.test"


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def respond(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        state = "paused" if request.url.path.endswith("/extend") else "running"
        return httpx.Response(200, json={"runtime_state": state})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    return sent


@pytest.fixture
def service(tmp_path: Path) -> list[str]:
    token = tmp_path / "token"
    token.write_text("synthetic\n", encoding="ascii")
    token.chmod(0o600)
    return ["--controller", CONTROLLER, "--token-file", str(token), "service"]


def test_create_merges_budget_with_request_file(
    service: list[str], requests: list[httpx.Request], tmp_path: Path
) -> None:
    request = tmp_path / "request.yaml"
    request.write_text("campaign_id: run\nmax_trials: 10\n", encoding="utf-8")
    args = [*service, "create", "alpha", "--file", str(request), "--start"]
    assert main([*args, "--max-trials", "25", "--unlimited-hours", "--idempotency-key", "a"]) == 0
    (sent,) = requests
    assert sent.method == "POST"
    assert sent.url.path == "/v1/projects/alpha/campaigns"
    assert sent.headers["Idempotency-Key"] == "a"
    assert json.loads(sent.content) == {
        "campaign_id": "run",
        "max_trials": 25,
        "unlimited_hours": True,
        "start": True,
    }


@pytest.mark.parametrize(
    ("options", "body"),
    [
        (["--max-trials", "40"], {"max_trials": 40}),
        (
            ["--max-hours", "2.5", "--unlimited-trials"],
            {"max_hours": 2.5, "unlimited_trials": True},
        ),
        (["--unlimited-hours"], {"unlimited_hours": True}),
    ],
)
def test_extend_only_sends_requested_limits_and_does_not_resume(
    service: list[str],
    requests: list[httpx.Request],
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    body: dict[str, int | float | bool],
) -> None:
    assert main([*service, "extend", "alpha", "run", *options]) == 0
    (sent,) = requests
    assert sent.method == "POST"
    assert sent.url.path == "/v1/projects/alpha/campaigns/run/extend"
    assert sent.headers["Authorization"] == "Bearer synthetic"
    assert json.loads(sent.content) == body
    assert json.loads(capsys.readouterr().out) == {"runtime_state": "paused"}


@pytest.mark.parametrize("options", [[], ["--max-trials", "0"], ["--max-hours", "nan"]])
def test_invalid_extension_never_posts(
    service: list[str], requests: list[httpx.Request], options: list[str]
) -> None:
    assert main([*service, "extend", "alpha", "run", *options]) == 2
    assert not requests


def test_conflicting_limits_never_post(
    service: list[str], requests: list[httpx.Request], tmp_path: Path
) -> None:
    request = tmp_path / "request.json"
    request.write_text('{"campaign_id":"run","max_hours":2}', encoding="utf-8")
    assert main([*service, "create", "alpha", "--file", str(request), "--unlimited-hours"]) == 2
    with pytest.raises(SystemExit) as error:
        main([*service, "extend", "alpha", "run", "--max-trials", "5", "--unlimited-trials"])
    assert error.value.code == 2
    assert not requests


async def test_async_extend_encodes_project_and_campaign(requests: list[httpx.Request]) -> None:
    body = {"unlimited_trials": True, "unlimited_hours": True}
    async with AsyncResearchClient.connect(CONTROLLER, "synthetic") as client:
        result = await client.extend_campaign("team/a", "test#1", body)
    (sent,) = requests
    assert sent.url.raw_path == b"/v1/projects/team%2Fa/campaigns/test%231/extend"
    assert json.loads(sent.content) == body
    assert result["runtime_state"] == "paused"
