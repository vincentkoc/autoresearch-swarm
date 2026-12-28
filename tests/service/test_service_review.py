"""Bounded campaign selection and generated evidence-shell regressions."""

import base64
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_swarm.api.campaign_ui import _SERVICE_SCRIPT, service_html
from research_swarm.service.app import service_app
from research_swarm.service.registry import ServiceRegistry
from tests.api.test_workbench_prefs import assert_display_prefs_only
from tests.service.test_shared_service import _build_two_project_config


def test_newest_campaign_pages_are_scoped_and_stable(tmp_path: Path) -> None:
    config, revision, *_ = _build_two_project_config(tmp_path)
    registry = ServiceRegistry(config.state_dir / "service.sqlite")
    app = service_app(config, manage_supervisor=False)
    headers = {"Authorization": "Bearer tok-alpha-synthetic-12345"}
    with TestClient(app) as client:
        for cid in ["z-old", "a-middle", "m-new"]:
            response = client.post(
                "/v1/projects/alpha/campaigns",
                headers=headers,
                json={
                    "campaign_id": cid,
                    "revision": revision,
                    "candidates": [{"candidate_id": "baseline", "params": {"x": 1.0}}],
                },
            )
            assert response.status_code == 201, response.text
        url = "/v1/projects/alpha/campaigns"
        response = client.get(url, headers=headers, params={"order": "newest", "limit": 1})
        assert response.status_code == 200
        page = response.json()
        assert client.get(url, headers=headers, params={"order": "invalid"}).status_code == 422
        assert [x["campaign_id"] for x in page["items"]] == ["m-new"]
        cursor = page["next_cursor"]
        assert cursor
        for project, order in [("beta", "newest"), ("alpha", "id")]:
            with pytest.raises(ValueError):
                registry.list_project(project, order=order, cursor=cursor)  # type: ignore[arg-type]
        second = registry.list_project("alpha", order="newest", cursor=cursor, limit=1)
        assert [x["campaign_id"] for x in second["items"]] == ["a-middle"]
        third = registry.list_project(
            "alpha", order="newest", cursor=second["next_cursor"], limit=1
        )
        assert [x["campaign_id"] for x in third["items"]] == ["z-old"]
        assert third["next_cursor"] is None
        # Existing clients retain the original alphabetical contract.
        assert [x["campaign_id"] for x in registry.list_project("alpha")["items"]] == [
            "a-middle",
            "m-new",
            "z-old",
        ]
        invalid_timestamps = [10**400, 10**100, 2**64, float("inf"), float("nan"), -1, True]
        malformed = [
            "newest:"
            + base64.urlsafe_b64encode(
                json.dumps(
                    {"project": "alpha", "order": "newest", "at": at, "id": "m-new"}
                ).encode()
            ).decode()
            for at in invalid_timestamps
        ]
        for invalid in ["garbage", "newest:not-json", "newest:" + "x" * 3000, *malformed]:
            with pytest.raises(ValueError):
                registry.list_project("alpha", order="newest", cursor=invalid)
            response = client.get(
                url, headers=headers, params={"order": "newest", "cursor": invalid}
            )
            assert response.status_code == 400
        # Equal timestamps use the campaign ID as the deterministic tie breaker.
        with sqlite3.connect(config.state_dir / "service.sqlite") as db:
            db.execute("UPDATE service_campaigns SET created_at=100 WHERE project_id='alpha'")
        ids = []
        cursor = None
        while True:
            page = registry.list_project("alpha", order="newest", limit=1, cursor=cursor)
            ids.extend(x["campaign_id"] for x in page["items"])
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert ids == ["z-old", "m-new", "a-middle"]


def test_service_review_is_visible_private_and_scoped() -> None:
    html = service_html()
    for control in [
        "evidence-open",
        "evidence-dialog",
        "evidence-events",
        "evidence-summary",
        "evidence-more",
    ]:
        assert f"id={control}" in html or f'id="{control}"' in html
    assert "order: 'newest'" in _SERVICE_SCRIPT
    assert "owner.project === projectId" in _SERVICE_SCRIPT
    assert "owner.campaign === activeCampaignId" in _SERVICE_SCRIPT
    assert "swarm-context-change" in _SERVICE_SCRIPT
    assert "owner.generation" not in _SERVICE_SCRIPT
    assert "event.source !== frame?.contentWindow" in _SERVICE_SCRIPT
    assert "node.textContent = text" in _SERVICE_SCRIPT
    assert_display_prefs_only(_SERVICE_SCRIPT)
