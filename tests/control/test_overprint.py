"""Overprint assets stay self-contained in every rendered Swarm surface."""

import base64
import hashlib
import json
import re
from importlib.resources import files

from research_swarm.api.campaign_ui import campaign_shell
from research_swarm.swarm.graph import render_experiment_graph_html
from research_swarm.swarm.report import overprint
from tests.control.test_report_view import evidence, render


def test_vendored_assets_match_pinned_manifest() -> None:
    assets = files("research_swarm.swarm.report").joinpath("_overprint")
    manifest = json.loads(assets.joinpath("manifest.json").read_text())
    assert manifest["revision"] == "003a1c7d726f858db59302fce8127eb09ee0548e"
    for name, expected in manifest["sha256"].items():
        assert hashlib.sha256(assets.joinpath(name).read_bytes()).hexdigest() == expected
    for name in ("geist", "geist-mono"):
        assert "SIL OPEN FONT LICENSE" in assets.joinpath(f"{name}-OFL.txt").read_text()
        encoded = base64.b64encode(assets.joinpath(f"{name}.woff2").read_bytes()).decode()
        assert f"url(data:font/woff2;base64,{encoded})" in overprint.STYLE
    assert "url(./" not in overprint.STYLE


def test_native_assets_and_theme_controls_on_all_surfaces() -> None:
    graph = {
        "nodes": [],
        "edges": [],
        "captured_at": "2026-12-27T00:00:00Z",
        "source_revision": "fixture",
        "note": "Synthetic empty inventory",
    }
    for html in (campaign_shell(), render(evidence()), render_experiment_graph_html(graph)):
        assert overprint.BODY in html
        assert overprint.THEME_CONTROL in html
        assert "font-src data:" in html
        assert "data:font/woff2;base64," in html
        assert "--op-sans" in html and "OverprintMono" in html
        assert not re.search(r"<(?:link|script)[^>]+(?:src|href)=", html)
        assert "url(./" not in html
        assert "overprint-night" in html and "overprint-ink" in html


def test_theme_messages_only_accept_parent_and_known_themes() -> None:
    assert "event.source === parent" in overprint.SCRIPT
    assert "if (!themes.includes(theme)) return" in overprint.SCRIPT
    assert "innerHTML" not in overprint.SCRIPT
    assert "fetch(" not in overprint.SCRIPT
    assert "localStorage" not in overprint.SCRIPT


def test_embedded_mode_and_ui_improvements() -> None:
    from research_swarm.swarm.records import MetricDefinition
    from research_swarm.swarm.report.plot import format_duration_hours, nice_axis_bounds
    from research_swarm.swarm.report.view import render_report_html

    snap = evidence()
    metric = MetricDefinition(name="score", unit="unspecified", direction="maximize")
    for obs in snap["recent_evaluations"]:
        obs["primary_metric"].update(name="score", unit="unspecified", direction="maximize")
    # Reverse candidate storage order to mimic SQLite rowid DESC; lineage must still flow L->R.
    snap["research"]["candidates"]["items"].reverse()
    snap["campaign_state"] = "completed"

    snap["research"]["brain"] = {
        "scratchpad_rounds": 1,
        "result_count": 3,
        "scratchpad": {
            "confirmed_insights": ["Indexed lookup is 10x faster."],
            "dead_ends": ["Partial fixes cap score at 0.625."],
            "working_hypotheses": [],
            "next_directions": [],
            "killed_hypotheses": [],
            "pivot_directives": [],
            "prior_kb_notes": [],
        },
        "program": {
            "active_version": 0,
            "best_version": 0,
            "best_hit_rate": 0.75,
            "history": [
                {"version": 0, "hit_rate": 0.75, "rationale": "initial", "content": "# program"}
            ],
        },
    }
    embedded_html = render_report_html(
        [snap], comparison_digest="synthetic-cohort", metric=metric, embedded=True
    )
    assert "wb-embedded" in embedded_html
    assert "class=wb-hero-grid" in embedded_html
    assert "id=candidate-drawer" in embedded_html
    assert "id=audit-drawer" in embedded_html
    assert "data-panel=overview" in embedded_html
    assert "data-panel=trials" in embedded_html
    assert "data-panel=lineage" in embedded_html
    assert "data-panel=brain" in embedded_html
    assert "Indexed lookup is 10x faster." in embedded_html
    assert "Partial fixes cap score at 0.625." in embedded_html
    assert "score [unspecified]" not in embedded_html
    assert "Unscored / failed · no score inferred" not in embedded_html
    assert "Audit &amp; provenance" in embedded_html

    # Verify root candidate-0 is placed to the left of its child candidate-1 in lineage SVG.
    lineage_part = embedded_html.split("data-panel=lineage", 1)[1]
    assert lineage_part.index('data-candidate="candidate-0"') < lineage_part.index(
        'data-candidate="candidate-1"'
    )

    # Human duration formatting and clean axis ticks.
    assert format_duration_hours(0.0384) == "2m 18s"
    assert format_duration_hours(0.005) == "18s"
    _, _, ticks = nice_axis_bounds(0.1, 4.9, 1.0)
    assert ticks[0] == 0.0 and ticks[-1] == 5.0
