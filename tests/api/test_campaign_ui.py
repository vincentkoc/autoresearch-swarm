"""Campaign browser reads, CSP/XSS invariants, live polling, and candidate submission."""

import base64
import hashlib
import re
from pathlib import Path

from fastapi.testclient import TestClient

from research_swarm.api.campaign import campaign_app
from research_swarm.api.campaign_ui import _SCRIPT, REPORT_SCRIPT, campaign_shell
from research_swarm.swarm.report import CampaignReader
from research_swarm.swarm.store import SQLiteStore
from tests.swarm.test_store import spec


def test_browser_keeps_its_database_private_and_renders_read_only(tmp_path: Path) -> None:
    path = tmp_path / "first.sqlite"
    other = tmp_path / "second.sqlite"
    SQLiteStore(path).create_campaign(spec(campaign_id="private/campaign"))
    SQLiteStore(other).create_campaign(spec(campaign_id="other-campaign"))
    reader = CampaignReader(path)
    before = reader.events()
    with TestClient(campaign_app(reader, "reader-one")) as http:
        shell = http.get("/")
        assert "Read credential" in shell.text and "private/campaign" not in shell.text
        assert http.get("/v1/campaigns").status_code == 401
        http.headers["Authorization"] = "Bearer reader-one"
        page = http.get("/v1/campaigns").json()
        assert [item["id"] for item in page["items"]] == ["private/campaign"]
        assert http.get("/v1/campaigns/other-campaign/snapshot").status_code == 404
        kpis = http.get("/v1/campaigns/private%2Fcampaign/snapshot").json()["kpis"]
        assert len(kpis) == 7 and kpis["time_to_first_trial"]["value"] is None
        for _ in range(2):
            view = http.get("/v1/campaigns/private%2Fcampaign/view")
            assert view.status_code == 200 and view.headers["cache-control"] == "no-store"
            assert "data-panel=lineage" in view.text and "data-tab=overview" in view.text
            assert "<select data-run-selector" not in view.text
            assert "Campaign KPIs" in view.text and "Time to first trial" in view.text
            assert "Unavailable" in view.text
    assert reader.events() == before


def test_campaign_shell_csp_controls_and_xss_invariants() -> None:
    html = campaign_shell()

    # Strict CSP hashes match the exact inline scripts and keep zero remote origins.
    script_digest = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    report_digest = base64.b64encode(hashlib.sha256(REPORT_SCRIPT.encode()).digest()).decode()
    assert f"script-src 'sha256-{script_digest}' 'sha256-{report_digest}'" in html
    assert "default-src 'none'" in html
    assert "connect-src 'self'" in html
    assert "form-action 'none'" in html

    # Zero external CDN links and zero unsafe DOM / storage APIs.
    assert "http://" not in html and "https://" not in html
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "localStorage",
        "sessionStorage",
        "document.cookie",
    ):
        assert forbidden not in html

    # Login form remains the first <form> in the shell document.
    first_form = re.search(r"<form\b[^>]*>", html)
    assert first_form is not None
    assert first_form.group(0) == "<form>"

    # Auto-refresh toggle polls /snapshot and /trials every 3s and pauses on visibilitychange.
    assert "id=auto-refresh type=checkbox" in html
    assert "const POLL_MS = 3000;" in _SCRIPT
    assert "visibilitychange" in _SCRIPT
    assert "/snapshot" in _SCRIPT and "/trials" in _SCRIPT
    assert "Read-only capture" in _SCRIPT

    # Submit candidate slide-over dialog is closed by default and posts JSON.
    assert "<dialog class='op-dialog op-drawer wb-drawer' id=submit-dialog>" in html
    assert "<dialog class='op-dialog op-drawer wb-drawer' id=submit-dialog open" not in html
    assert "id=submit-form" in html
    assert "id=cand-id" in html and "id=cand-params" in html and "id=cand-diff" in html
    assert "method: 'POST'" in _SCRIPT
    assert "/candidates" in _SCRIPT
    assert "Authorization: 'Bearer ' + token" in _SCRIPT


def test_campaign_ui_submit_candidate_and_polling_endpoints(tmp_path: Path) -> None:
    path = tmp_path / "live.sqlite"
    SQLiteStore(path).create_campaign(spec(campaign_id="live/camp", max_trials=5))
    reader = CampaignReader(path)

    with TestClient(campaign_app(reader, "ui-secret")) as http:
        shell = http.get("/")
        assert shell.status_code == 200
        assert shell.headers["cache-control"] == "no-store"
        assert "Submit candidate" in shell.text
        assert "Auto-refresh (3s)" in shell.text

        http.headers["Authorization"] = "Bearer ui-secret"
        snap_before = http.get("/v1/campaigns/live%2Fcamp/snapshot").json()
        trials_before = http.get("/v1/campaigns/live%2Fcamp/trials").json()
        assert trials_before["trials"] == []

        # Submit a candidate with params + unified diff using the same payload shape as the UI.
        diff_text = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        unsafe_id = "cand-<script>alert(1)</script>"
        submitted = http.post(
            "/v1/campaigns/live%2Fcamp/candidates",
            json={
                "candidate_id": unsafe_id,
                "params": {"lr": 0.01},
                "diff": diff_text,
            },
        )
        assert submitted.status_code == 200
        receipt = submitted.json()
        assert receipt["accepted"] is True
        assert receipt["candidate_id"] == unsafe_id

        # Polling endpoints reflect the new revision and trial immediately.
        snap_after = http.get("/v1/campaigns/live%2Fcamp/snapshot").json()
        trials_after = http.get("/v1/campaigns/live%2Fcamp/trials").json()
        assert snap_after["campaign_revision"] > snap_before["campaign_revision"]
        assert len(trials_after["trials"]) == 1
        assert trials_after["trials"][0]["candidate_id"] == unsafe_id
        assert trials_after["trials"][0]["candidate"]["params"] == {"lr": 0.01}
        assert trials_after["trials"][0]["candidate"]["diff"] == diff_text

        # Rendered campaign view escapes candidate IDs safely without injecting raw <script>.
        view = http.get("/v1/campaigns/live%2Fcamp/view")
        assert view.status_code == 200
        assert "<script>alert(1)</script>" not in view.text
