"""Synthetic scale contracts: SQL scalar scans allowed, Python/DOM payloads bounded."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from research_swarm.api.campaign import campaign_app
from research_swarm.api.campaign_ui import _SCRIPT
from research_swarm.swarm.records import MetricDefinition
from research_swarm.swarm.report import CampaignReader, capture
from research_swarm.swarm.report.plot import project_hill_climb
from research_swarm.swarm.report.view import render_report_html
from research_swarm.swarm.store import SQLiteStore
from tests.swarm.test_store import spec


def fixture(path: Path, count: int, campaign: str = "test") -> None:
    SQLiteStore(path).create_campaign(spec(campaign_id=campaign, max_trials=count + 10))
    origin = time.time() - count - 100
    with sqlite3.connect(path) as db:
        db.execute("UPDATE swarm_events SET at=? WHERE campaign_id=?", (origin, campaign))
        for i in range(count):
            cid, tid, aid = (
                f"candidate-{i:05}",
                f"{campaign}-trial-{i:05}",
                f"{campaign}-attempt-{i}",
            )
            parents = [f"candidate-{i - 1:05}"] if i else ["missing-root"]
            candidate = {
                "candidate_id": cid,
                "parents": parents,
                "operator": "seed",
                "params": {"x": i},
                "diff": "--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n+b",
            }
            fidelity = 0.5 if i % 2 else 1.0
            score = -10 if i == 2 else i + 1
            db.execute(
                "INSERT INTO swarm_candidates VALUES (?,?,?)",
                (campaign, cid, json.dumps(candidate)),
            )
            db.execute(
                "INSERT INTO swarm_trials VALUES (?,?,?,?,?,?,?)",
                (tid, campaign, cid, 0, fidelity, "ok", 1),
            )
            db.execute(
                "INSERT INTO swarm_attempts VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    tid,
                    1,
                    "synthetic",
                    origin + i,
                    origin + i,
                    0,
                    0,
                    json.dumps({"status": "ok", "metrics": {"loss": score}}),
                ),
            )
            db.execute(
                "INSERT INTO swarm_events (campaign_id,kind,at,trial_id,attempt_id) "
                "VALUES (?,'finished',?,?,?)",
                (campaign, origin + i + 1, tid, aid),
            )
    if count:
        SQLiteStore(path).select(campaign, f"{campaign}-trial-00000", score=1, replicates=1)


@pytest.mark.parametrize("count", [0, 1, 100, 10000])
def test_bounded_projection_and_pages(tmp_path: Path, count: int) -> None:
    path = tmp_path / "scale.db"
    fixture(path, count)
    reader = CampaignReader(path)
    real_loads = json.loads
    with patch("research_swarm.swarm.report.json.loads", wraps=real_loads) as loads:
        snapshot = reader.snapshot("test")
        assert loads.call_count < 250  # independent of history length
    assert len(snapshot["recent_evaluations"]) <= 50
    assert len(snapshot["research"]["candidates"]["items"]) <= 50
    assert snapshot["research"]["candidates"]["total"] == count
    assert snapshot["evaluation_window"]["omitted"] == count - len(snapshot["recent_evaluations"])
    assert len(json.dumps(snapshot)) < 200_000
    if count:
        ids = {r["data"]["candidate_id"] for r in snapshot["recent_evaluations"]}
        assert "candidate-00000" in ids
        assert snapshot["recorded_selection"]["candidate_id"] == "candidate-00000"
        metric = MetricDefinition(name="loss", unit="unspecified", direction="minimize")
        (run,) = project_hill_climb([snapshot], comparison_digest="campaign:test", metric=metric)
        assert run.baseline and run.baseline.candidate_id == "candidate-00000"
        if count > 2:
            assert "candidate-00002" in ids
            assert min(p.value for p in run.points) == -10
        html = render_report_html([snapshot], comparison_digest="campaign:test", metric=metric)
        assert len(html) < 1_500_000
        assert "Offline capture · " in html and "data-trials-table" in html
        assert "not a full ancestry claim" in html
    cursor = None
    found = []
    while True:
        page = reader.trials("test", cursor=cursor, limit=100)
        assert len(page["trials"]) <= 100 and page["total"] == count
        found.extend(t["trial_id"] for t in page["trials"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert found == [f"test-trial-{i:05}" for i in range(count)]


def test_cursor_scope_search_and_concurrent_insert(tmp_path: Path) -> None:
    path = tmp_path / "pages.db"
    fixture(path, 100)
    fixture(path, 1, "other")
    reader = CampaignReader(path)
    first = reader.trials("test", limit=9, q="candidate-000")
    cursor = first["next_cursor"]
    assert cursor
    for kwargs in ({"campaign_id": "other"}, {"q": "00001"}, {"status": "ok"}, {"fidelity": 1.0}):
        args = {"campaign_id": "test", "q": "candidate-000", "limit": 9, "cursor": cursor, **kwargs}
        with pytest.raises(ValueError, match="cursor"):
            reader.trials(**args)
    # Independent connection inserts below the lexical ID tail but above the rowid watermark.
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO swarm_trials VALUES ('aaa-new','test','candidate-00000',2,1,'queued',0)"
        )
    found = [x["trial_id"] for x in first["trials"]]
    while cursor:
        page = reader.trials("test", limit=9, q="candidate-000", cursor=cursor)
        found.extend(x["trial_id"] for x in page["trials"])
        cursor = page["next_cursor"]
    assert len(found) == len(set(found)) == 100 and "aaa-new" not in found
    assert reader.trials("test", limit=1)["total"] == 101
    assert reader.trials("test", limit=5, q="AAA-new")["trials"][0]["trial_id"] == "aaa-new"
    assert reader.trials("test", limit=5, q="%")["trials"] == []  # literal, not SQL LIKE
    assert reader.trials("test", limit=5, fidelity=0.5)["total"] == 50
    with TestClient(campaign_app(reader, "scaling-test-token")) as http:
        assert http.get("/v1/campaigns/test/trials?limit=5").status_code == 401
        http.headers["Authorization"] = "Bearer scaling-test-token"
        assert http.get("/v1/campaigns/test/trials?limit=101").status_code == 422
        page = http.get("/v1/campaigns/test/trials?limit=5&q=00001").json()
        assert len(page["trials"]) == 1 and page["total"] == 1
        assert len(http.get("/v1/campaigns/test/trials").json()["trials"]) == 101  # legacy
        view = http.get(
            "/v1/campaigns/test/view?comparison_digest=campaign:test"
            "&focus_candidate=candidate-00075"
        ).text
        assert "Focus: candidate-00075" in view
        assert "scaling-test-token" not in view


def test_deep_ancestry_cycle_and_missing(tmp_path: Path) -> None:
    path = tmp_path / "ancestry.db"
    fixture(path, 10000)
    snapshot = capture(path, "test", focus_candidate="candidate-07000")
    candidates = snapshot["research"]["candidates"]["items"]
    assert "candidate-07000" in {c["id"] for c in candidates}
    assert "candidate-06999" in {c["id"] for c in candidates}
    assert snapshot["projection"]["ancestry_checks"] <= 100
    assert snapshot["projection"]["ancestry_pending"] > 0
    assert "missing-root" in snapshot["projection"]["known_missing_ancestors"]
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE swarm_candidates SET payload=json_set(payload,'$.parents',"
            "json('[\"candidate-07000\"]')) WHERE candidate_id='candidate-06999'"
        )
    again = capture(path, "test", focus_candidate="candidate-07000")
    assert len(again["research"]["candidates"]["items"]) == 50
    html = render_report_html(
        [again],
        comparison_digest="campaign:test",
        metric=MetricDefinition(name="loss", unit="unspecified", direction="minimize"),
    )
    assert "Cyclic captured lineage" in html


def test_refresh_is_counter_only_and_bridge_is_scoped() -> None:
    poll = _SCRIPT.split("async function pollOnce(force = false)", 1)[1]
    poll = poll.split("login.addEventListener", 1)[0]
    assert "/trials" not in poll and "snapshot.meter.trials" in poll
    # Frame requests are honoured only from the shell's visible or preloading report.
    assert "const owner = frameFor(event.source);" in _SCRIPT
    assert "if (!owner || !token || !picker.value" in _SCRIPT
    assert "current === generation" in _SCRIPT
    assert "do {" not in _SCRIPT  # campaign picker does not load every run at login


def test_ten_thousand_campaigns_are_paged(tmp_path: Path) -> None:
    path = tmp_path / "campaigns.db"
    fixture(path, 0)
    with sqlite3.connect(path) as db:
        project, raw = db.execute("SELECT project_id,spec FROM swarm_campaigns").fetchone()
        db.executemany(
            "INSERT INTO swarm_campaigns (campaign_id,project_id,spec) VALUES (?,?,?)",
            ((f"run-{i:05}", project, raw) for i in range(10000)),
        )
    reader = CampaignReader(path)
    found = []
    cursor = None
    while True:
        page = reader.campaigns(cursor, 100)
        assert len(page["items"]) <= 100
        found.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(found) == len(set(found)) == 10001
    assert found == sorted(found)


def test_browser_search_does_not_require_sandbox_forms() -> None:
    from research_swarm.swarm.records import MetricDefinition
    from research_swarm.swarm.report.view import _SCRIPT, _trials_table

    table_html = _trials_table(
        {},
        metric=MetricDefinition(name="loss", unit="unspecified", direction="minimize"),
        metric_label="Loss",
        reference=None,
        reference_kind="first",
        captured=0,
    )
    assert "<form" not in table_html
    assert "type=search data-table-q maxlength=200" in table_html
    assert "placeholder='ID, alias or trial'" in table_html
    # Search runs as the reader types: on the captured rows offline, on the service live.
    assert "t.q.addEventListener('input', () => {" in _SCRIPT
    assert "liveSearch = setTimeout(() => { t.wantPages = 1; liveLoad(t); }, 300);" in _SCRIPT


def test_paginated_trials_search_matches_campaign_aliases_before_limit(tmp_path: Path) -> None:
    from research_swarm.swarm.names import candidate_aliases

    path = tmp_path / "aliases.db"
    fixture(path, 12)
    # Add hex candidates beyond page 1 so alias search must match before LIMIT.
    hex_a = "test-candidate-111111111111"
    hex_b = "test-candidate-222222222222"
    with sqlite3.connect(path) as db:
        for idx, cid in enumerate((hex_a, hex_b), start=100):
            payload = json.dumps(
                {
                    "candidate_id": cid,
                    "recipe": {},
                    "parents": [],
                    "origin": "llm-code-diff",
                    "fidelity": 1.0,
                    "seed": 0,
                    "metadata": {},
                }
            )
            db.execute(
                "INSERT INTO swarm_candidates (campaign_id,candidate_id,payload) VALUES (?,?,?)",
                ("test", cid, payload),
            )
            db.execute(
                "INSERT INTO swarm_trials "
                "(trial_id,campaign_id,candidate_id,seed,fidelity,status,attempt_count) "
                "VALUES (?,?,?,?,?,?,?)",
                (f"trial-hex-{idx}", "test", cid, 0, 1.0, "completed", 1),
            )
        all_cids = [
            str(row[0])
            for row in db.execute(
                "SELECT candidate_id FROM swarm_candidates WHERE campaign_id=?", ("test",)
            )
        ]
    aliases = candidate_aliases(all_cids)
    alias_a = aliases[hex_a]
    assert alias_a != hex_a
    reader = CampaignReader(path)
    page = reader.trials("test", limit=1, q=alias_a.upper())
    assert page["total"] == 1
    assert len(page["trials"]) == 1
    assert page["trials"][0]["candidate_id"] == hex_a
    assert page["trials"][0]["candidate_alias"] == alias_a
    # Substring matching multiple aliases returns every matching trial across pages.
    hyphen_page = reader.trials("test", limit=1, q="-")
    assert hyphen_page["total"] >= 2
    assert hyphen_page["next_cursor"] is not None
