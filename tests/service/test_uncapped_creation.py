"""Project policy and client intent must agree before removing a campaign cap."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from research_swarm.service.app import service_app
from research_swarm.service.config import load_service_config
from research_swarm.swarm.store import SQLiteStore

_PROJECT = "/v1/projects/demo"
_ROUTE = f"{_PROJECT}/campaigns"
_BODY = {"campaign_id": "study", "wait_for_candidates": True}
_OPEN = {"max_trials_limit": None, "max_hours_limit": None}
_BOTH = {"unlimited_trials": True, "unlimited_hours": True}


def _client(
    tmp_path: Path, *, runner_hours: float | None = 24, **limits: int | float | None
) -> TestClient:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "eval.py").write_text("print('score=1')\n")
    token = tmp_path / "project.token"
    token.write_text("synthetic-project-token\n")
    token.chmod(0o600)
    project = {
        "workspace": "workspace",
        "token_file": "project.token",
        "allowed_runners": ["cpu"],
        "default_metric": "score",
        "default_direction": "maximize",
        "require_pinned_revision": False,
        "max_cost_limit": 10,
        **limits,
    }
    runner = {"command": ["python", "eval.py"], "max_hours": runner_hours, "price_per_hour": 1}
    path = tmp_path / "service.yaml"
    path.write_text(
        yaml.safe_dump(
            {"state_dir": "state", "projects": {"demo": project}, "runners": {"cpu": runner}}
        )
    )
    app = service_app(load_service_config(path), manage_supervisor=False)
    return TestClient(app, headers={"Authorization": "Bearer synthetic-project-token"})


@pytest.mark.parametrize(
    ("limits", "request_fields", "trials", "hours"),
    [
        ({}, {}, 100, 24),
        ({"max_trials_limit": 5, "max_hours_limit": 2}, {}, 5, 2),
        ({"max_hours_limit": 72}, {"max_hours": 72}, 100, 72),
        (_OPEN, {"max_hours": None, "max_trials": None}, 100, 24),
        (_OPEN, {"max_hours": 96, "max_trials": 500}, 500, 96),
        ({"max_trials_limit": None}, {"unlimited_trials": True}, None, 24),
        ({"max_hours_limit": None}, {"unlimited_hours": True}, 100, None),
        (_OPEN, _BOTH, None, None),
    ],
)
def test_creation_persists_resolved_caps(
    tmp_path: Path,
    limits: dict[str, int | None],
    request_fields: dict[str, object],
    trials: int | None,
    hours: float | None,
) -> None:
    with _client(tmp_path, **limits) as http:
        project = http.get(_PROJECT).json()
        assert project["max_trials_limit"] == limits.get("max_trials_limit", 100)
        assert project["max_hours_limit"] == limits.get("max_hours_limit", 24)
        created = http.post(_ROUTE, json={**_BODY, **request_fields})
        assert created.status_code == 201, created.text
    store = SQLiteStore(tmp_path / "state/campaigns/demo/study/swarm.sqlite")
    spec = store.campaign_spec("study")
    assert (spec.max_trials, spec.max_hours) == (trials, hours)
    assert spec.max_cost == 10
    assert spec.trial_timeout_seconds == 300


@pytest.mark.parametrize(("limit", "expected"), [(72, 72), (None, 24)])
def test_null_runner_hours_cannot_implicitly_uncap(
    tmp_path: Path, limit: int | None, expected: int
) -> None:
    with _client(tmp_path, runner_hours=None, max_hours_limit=limit) as http:
        created = http.post(_ROUTE, json=_BODY)
        assert created.status_code == 201, created.text
    store = SQLiteStore(tmp_path / "state/campaigns/demo/study/swarm.sqlite")
    assert store.campaign_spec("study").max_hours == expected


def test_false_flags_replay_but_opt_in_changes_request(tmp_path: Path) -> None:
    with _client(tmp_path, **_OPEN) as http:
        assert http.post(_ROUTE, json=_BODY).status_code == 201
        explicit = {**_BODY, "unlimited_hours": False, "unlimited_trials": False}
        assert http.post(_ROUTE, json=explicit).json()["idempotent_replay"] is True
        for flag in _BOTH:
            assert http.post(_ROUTE, json={**_BODY, flag: True}).status_code == 409


@pytest.mark.parametrize(
    ("limits", "request_fields", "error"),
    [
        ({}, {"max_hours": 25}, "max_hours"),
        ({}, {"max_trials": 101}, "max_trials"),
        ({"max_trials_limit": None}, _BOTH, "unlimited_hours"),
        ({"max_hours_limit": None}, _BOTH, "unlimited_trials"),
        (_OPEN, {**_BOTH, "max_hours": 72}, "conflicts with max_hours"),
        (_OPEN, {**_BOTH, "max_trials": 10}, "conflicts with max_trials"),
        (_OPEN, {**_BOTH, "max_cost": 11}, "max_cost"),
        (_OPEN, {**_BOTH, "max_workers": 5}, "max_workers"),
        (_OPEN, {**_BOTH, "max_attempts": 5}, "max_attempts"),
        (_OPEN, {**_BOTH, "trial_timeout_seconds": 3601}, "trial_timeout_seconds"),
    ],
)
def test_invalid_caps_are_rejected_before_staging(
    tmp_path: Path, limits: dict[str, int | None], request_fields: dict[str, object], error: str
) -> None:
    with _client(tmp_path, **limits) as http:
        response = http.post(_ROUTE, json={**_BODY, **request_fields})
        assert response.status_code == 400, response.text
        assert error in response.json()["detail"]
    assert not (tmp_path / "state/campaigns/demo/study").exists()


def test_only_boolean_opt_ins_are_accepted(tmp_path: Path) -> None:
    with _client(tmp_path, **_OPEN) as http:
        for flag in _BOTH:
            for value in (1, "true", None):
                assert http.post(_ROUTE, json={**_BODY, flag: value}).status_code == 422
