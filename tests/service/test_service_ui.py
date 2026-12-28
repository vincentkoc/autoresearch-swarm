"""Shared service Overprint live web UI shell and project-scoped report endpoint tests."""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from research_swarm.api import campaign_ui
from research_swarm.api.campaign_ui import (
    _SERVICE_SCRIPT,
    REPORT_SCRIPT,
    report_csp,
    service_html,
    service_shell_csp,
)
from research_swarm.client import ResearchClient
from research_swarm.service.app import service_app
from tests.api.test_workbench_prefs import assert_display_prefs_only
from tests.service.test_shared_service import (
    SRC_ROOT,
    _build_two_project_config,
    _serve,
    _wait_for_state,
)


def test_service_root_shell_csp_security_and_no_leaks(tmp_path: Path) -> None:
    config, alpha_rev, _, _, _, _, _ = _build_two_project_config(tmp_path)
    app = service_app(config, manage_supervisor=False)

    with TestClient(app) as http:
        # Create a campaign first to verify GET / never leaks project or campaign metadata.
        created = http.post(
            "/v1/projects/alpha/campaigns",
            headers={"Authorization": "Bearer tok-alpha-synthetic-12345"},
            json={
                "campaign_id": "secret-camp-01",
                "revision": alpha_rev,
                "candidates": [{"candidate_id": "seed-1", "params": {"x": 1.0}}],
                "start": False,
            },
        )
        assert created.status_code == 201

        resp = http.get("/")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/html")
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"

        expected_csp = service_shell_csp()
        assert resp.headers["content-security-policy"] == expected_csp

        html = resp.text
        assert html == service_html()
        assert html == campaign_ui.html(service_mode=True)

        # Strict CSP hashes match exact inline scripts and allow no remote origins.
        script_digest = base64.b64encode(hashlib.sha256(_SERVICE_SCRIPT.encode()).digest()).decode()
        report_digest = base64.b64encode(hashlib.sha256(REPORT_SCRIPT.encode()).digest()).decode()
        assert f"script-src 'sha256-{script_digest}' 'sha256-{report_digest}'" in expected_csp
        assert "default-src 'none'" in expected_csp
        assert "connect-src 'self'" in expected_csp
        assert "form-action 'none'" in expected_csp
        assert expected_csp in html

        # Zero leaked project names, tokens, host paths, or campaign names.
        for secret in (
            "alpha",
            "beta",
            "secret-camp-01",
            "tok-alpha-synthetic-12345",
            "tok-beta-synthetic-67890",
            str(tmp_path),
        ):
            assert secret not in html

        # Zero external links and zero unsafe DOM APIs; storage holds display prefs only.
        assert "http://" not in html and "https://" not in html
        for forbidden in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
        ):
            assert forbidden not in html
        assert_display_prefs_only(html)

        # Login form asks for Project ID + Bearer token as the first <form>.
        first_form = re.search(r"<form\b[^>]*>", html)
        assert first_form is not None
        assert first_form.group(0) == "<form>"
        assert "Project ID" in html
        assert "id=project" in html and "type=text" in html
        assert "Bearer token" in html
        assert "id=token" in html and "type=password" in html

        # 4 Overprint views, mobile dock, live polling, runtime state pill, and lifecycle controls.
        dock = html.split("id=shell-dock", 1)[1].split("</nav>", 1)[0]
        assert re.findall(r"data-shell-dock=(\w+)", dock) == [
            "overview",
            "trials",
            "lineage",
            "brain",
        ]
        header = html.split("id=shell-bar hidden>", 1)[1].split("</header>", 1)[0]
        assert "data-tone=primary" not in header
        assert "id=runtime-state" in header
        for ctrl_id in ("id=ctrl-start", "id=ctrl-pause", "id=ctrl-resume", "id=ctrl-cancel"):
            assert ctrl_id in header
        # The compact header opens the workspace sidebar and Settings; utilities live there.
        assert "id=workspace-open" in header
        assert "id=settings-open" in header
        for moved in ("id=evidence-open", "id=disconnect", "id=refresh", "id=project-select"):
            assert moved not in header
        settings = html.split("id=settings-drawer", 1)[1].split("</dialog>", 1)[0]
        for ctrl in ("id=evidence-open", "id=audit-open", "id=refresh", "id=auto-refresh"):
            assert ctrl in settings
        assert "Disconnect" in settings

        # Admin project switcher and project-scoped API paths exist in the shell.
        workspace = html.split("id=workspace-drawer", 1)[1].split("</dialog>", 1)[0]
        for ctrl in ("id=project-picker", "id=campaign-list", "id=workspace-filter"):
            assert ctrl in workspace
        assert "v1/projects" in _SERVICE_SCRIPT
        assert "v1/projects/" in _SERVICE_SCRIPT
        assert "/report" in _SERVICE_SCRIPT
        assert "/snapshot" in _SERVICE_SCRIPT
        assert "/trials" in _SERVICE_SCRIPT
        assert "/events" in _SERVICE_SCRIPT
        assert "/candidates" in _SERVICE_SCRIPT
        assert "const POLL_MS = 3000;" in _SERVICE_SCRIPT
        assert "visibilitychange" in _SERVICE_SCRIPT

        # Global /v1/campaigns remains absent (404) in shared service mode.
        assert http.get("/v1/campaigns").status_code == 404


def test_service_campaign_report_auth_before_and_after_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", SRC_ROOT)
    config, alpha_rev, beta_rev, _, _, _, _ = _build_two_project_config(tmp_path)

    with _serve(config) as (url, _):
        alpha_headers = {"Authorization": "Bearer tok-alpha-synthetic-12345"}
        beta_headers = {"Authorization": "Bearer tok-beta-synthetic-67890"}

        with (
            ResearchClient.connect(url, "tok-alpha-synthetic-12345") as alpha_client,
            ResearchClient.connect(url, "tok-beta-synthetic-67890") as beta_client,
        ):
            alpha_client.create_campaign(
                "alpha",
                {
                    "campaign_id": "ui-camp",
                    "revision": alpha_rev,
                    "candidates": [
                        {"candidate_id": "cand-a", "params": {"x": 1.0}},
                        {"candidate_id": "cand-b", "params": {"x": 3.0}},
                    ],
                    "max_trials": 2,
                    "max_workers": 2,
                    "start": False,
                },
            )
            beta_client.create_campaign(
                "beta",
                {
                    "campaign_id": "ui-camp",
                    "revision": beta_rev,
                    "candidates": [{"candidate_id": "cand-beta", "params": {"x": 0.0}}],
                    "start": False,
                },
            )

            report_url = f"{url}/v1/projects/alpha/campaigns/ui-camp/report"

            # Reject missing or invalid bearer tokens (401) and wrong-project tokens (403).
            assert httpx.get(report_url).status_code == 401
            assert (
                httpx.get(report_url, headers={"Authorization": "Bearer invalid"}).status_code
                == 401
            )
            assert httpx.get(report_url, headers=beta_headers).status_code == 403

            # Unknown campaign returns 404.
            assert (
                httpx.get(
                    f"{url}/v1/projects/alpha/campaigns/missing-camp/report",
                    headers=alpha_headers,
                ).status_code
                == 404
            )

            # Before first trial: returns 200 Overprint embedded HTML with strict headers.
            before = httpx.get(report_url, headers=alpha_headers)
            assert before.status_code == 200
            assert before.headers["content-type"].startswith("text/html")
            assert before.headers["content-security-policy"] == report_csp()
            assert before.headers["cache-control"] == "no-store"
            assert before.headers["x-content-type-options"] == "nosniff"
            assert before.headers["referrer-policy"] == "no-referrer"
            assert "wb-embedded" in before.text
            assert "data-panel=overview" in before.text
            assert "data-panel=trials" in before.text
            assert "data-panel=lineage" in before.text
            assert "data-panel=brain" in before.text
            assert "Campaign KPIs" in before.text
            assert "Unavailable" in before.text

            # Invalid tab returns 400; unknown cohort returns 404 (matching api/campaign.py).
            assert (
                httpx.get(report_url, params={"tab": "invalid"}, headers=alpha_headers).status_code
                == 400
            )
            assert (
                httpx.get(
                    report_url, params={"cohort": "unknown-cohort"}, headers=alpha_headers
                ).status_code
                == 404
            )

            # Start the campaign and wait for completion.
            started = httpx.post(
                f"{url}/v1/projects/alpha/campaigns/ui-camp/start", headers=alpha_headers
            )
            assert started.status_code == 200
            final = _wait_for_state(alpha_client, "alpha", "ui-camp", {"completed", "failed"})
            assert final["runtime_state"] == "completed"

            # After completion: returns 200 Overprint HTML with real evaluated candidates.
            after = httpx.get(
                report_url,
                params={
                    "tab": "lineage",
                    "cohort": "campaign:ui-camp",
                    "focus": "cand-b",
                },
                headers=alpha_headers,
            )
            assert after.status_code == 200
            assert after.headers["content-security-policy"] == report_csp()
            assert after.headers["cache-control"] == "no-store"
            assert "wb-embedded" in after.text
            assert "cand-a" in after.text and "cand-b" in after.text
            assert "cand-beta" not in after.text
            assert "Leaderboard" in after.text
            for tab in ("overview", "trials", "lineage", "brain"):
                panel = re.search(rf"<section data-panel={tab}\b[^>]*>", after.text)
                assert panel is not None
                assert (" hidden" in panel.group()) is (tab != "lineage")

            # Wrong-project token is still rejected after completion.
            assert httpx.get(report_url, headers=beta_headers).status_code == 403


def test_service_spec_propagates_resolved_revision_to_code_search(tmp_path: Path) -> None:
    from research_swarm.service.app import CampaignCreateRequest, _build_campaign_spec
    from research_swarm.service.config import ProjectProfile, RunnerProfile, ServiceConfig
    from research_swarm.swarm.operators.code import CodeDiff
    from research_swarm.swarm.operators.config import from_spec

    workspace = tmp_path / "staged-workspace"
    workspace.mkdir()
    (workspace / "target.py").write_text("def score():\n    return 1\n", encoding="utf-8")
    token_file = tmp_path / "proj.token"
    token_file.write_text("secret-token\n", encoding="utf-8")
    token_file.chmod(0o600)

    runner = RunnerProfile(
        runner_id="code-cpu",
        command=("python3", "eval.py"),
        apply_diff=True,
        search={
            "path": "target.py",
            "objective": "Improve score",
            "operators": ["llm-code-diff"],
            "models": ["openai:gpt-5.4-mini"],
        },
    )
    project = ProjectProfile(
        project_id="demo",
        workspace=workspace,
        token_file=token_file,
        allowed_runners=("code-cpu",),
        default_runner="code-cpu",
        default_metric="score",
        default_direction="maximize",
    )
    body = CampaignCreateRequest(
        campaign_id="rev-match-1",
        revision="a" * 40,
        candidates=({"candidate_id": "baseline", "diff": ""},),
    )
    cfg = ServiceConfig(
        state_dir=tmp_path / "state",
        runners={"code-cpu": runner},
        projects={"demo": project},
    )
    spec, _ = _build_campaign_spec(
        project,
        body,
        config=cfg,
        workspace_dir=workspace,
        resolved_revision="a" * 40,
    )
    assert spec.search["revision"] == "a" * 40
    assert spec.options["search"]["revision"] == "a" * 40
    assert spec.candidates[0].source_revision == "a" * 40
    portfolio = from_spec(spec)
    code_op = next(iter(portfolio.operators.values()))
    assert isinstance(code_op, CodeDiff)
    assert code_op.revision == "a" * 40
