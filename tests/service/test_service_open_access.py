"""Opt-in open access: no credential anywhere, default remains bearer-authenticated."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from research_swarm.api.campaign_ui import service_html
from research_swarm.service.app import service_app
from research_swarm.service.config import ServiceConfig
from tests.service.test_shared_service import _build_two_project_config


def _app(config: ServiceConfig) -> TestClient:
    return TestClient(service_app(config, manage_supervisor=False))


def test_auth_is_required_by_default(tmp_path: Path) -> None:
    config, *_ = _build_two_project_config(tmp_path)
    assert config.require_auth is True
    with _app(config) as http:
        assert http.get("/v1/projects").status_code == 401
        assert http.get("/v1/projects/alpha/campaigns").status_code == 401
        assert "<meta name=swarm-access" not in http.get("/").text


def test_open_access_serves_every_route_without_a_credential(tmp_path: Path) -> None:
    config, alpha_rev, *_ = _build_two_project_config(tmp_path)
    config = config.model_copy(update={"require_auth": False})
    with _app(config) as http:
        shell = http.get("/")
        assert shell.status_code == 200
        assert "<meta name=swarm-access content=open>" in shell.text
        # The marker is outside every script, so the strict CSP hashes are unchanged.
        assert shell.headers["content-security-policy"] in shell.text
        projects = http.get("/v1/projects")
        assert projects.status_code == 200
        assert [p["project_id"] for p in projects.json()["projects"]] == ["alpha", "beta"]
        assert projects.headers["cache-control"] == "no-store"
        created = http.post(
            "/v1/projects/alpha/campaigns",
            json={
                "campaign_id": "open",
                "revision": alpha_rev,
                "candidates": [{"candidate_id": "c", "params": {"x": 1.0}}],
            },
        )
        assert created.status_code in (200, 201), created.text
        listed = http.get("/v1/projects/alpha/campaigns").json()["items"]
        assert [c["campaign_id"] for c in listed] == ["open"]
        # Any presented header is ignored rather than rejected.
        assert (
            http.get(
                "/v1/projects/beta/campaigns", headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 200
        )
        assert http.get("/v1/projects/missing").status_code == 404


def test_open_access_shell_marker() -> None:
    assert "<meta name=swarm-access" not in service_html()
    page = service_html(open_access=True)
    assert page.count("<meta name=swarm-access content=open>") == 1
    assert "if (openAccess) connectOpen();" in page
    assert "Open access · no sign-in" in page


def test_open_access_config_key(tmp_path: Path) -> None:
    config, *_ = _build_two_project_config(tmp_path)
    dumped = config.model_dump(mode="json")
    assert ServiceConfig.model_validate({**dumped, "require_auth": False}).require_auth is False
