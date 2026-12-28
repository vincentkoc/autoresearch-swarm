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
    from research_swarm.swarm.report.plot import (
        elapsed_ticks,
        format_clock,
        format_duration_hours,
        format_number,
        nice_axis_bounds,
    )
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

    # The root sits one generation column left of its child whatever the storage order.
    lineage_part = embedded_html.split("data-panel=lineage", 1)[1]
    root = lineage_part.split("data-candidate='candidate-0'", 1)[1].split("</button>", 1)[0]
    child = lineage_part.split("data-candidate='candidate-1'", 1)[1].split("</button>", 1)[0]
    assert "left:calc(100% * 0 / 2)" in root and "left:calc(100% * 1 / 2)" in child
    assert lineage_part.index("data-candidate='candidate-0'") < lineage_part.index(
        "data-candidate='candidate-1'"
    )
    # The embedded view keeps its own page title and hero; only the outer bar is the shell's.
    assert "<div class=wb-page-title>" in embedded_html
    assert "body.wb-embedded > .wb-header { display: none !important; }" in embedded_html

    # Human duration formatting, clean axis ticks and one number format.
    assert format_duration_hours(0.0384) == "2m 18s"
    assert format_duration_hours(0.005) == "18s"
    _, _, ticks = nice_axis_bounds(0.1, 4.9, 1.0)
    assert ticks[0] == 0.0 and ticks[-1] == 5.0
    assert [format_number(value) for value in (4.908935, 0.625, 0.5, 4.0, 0.01, 12345.678)] == [
        "4.909",
        "0.625",
        "0.5",
        "4",
        "0.01",
        "12346",
    ]
    assert format_number(float("inf")) == "—" and format_number(1e308) == "1e+308"
    assert [format_clock(seconds) for seconds in (0, 138, 3599, 3600, 34560)] == [
        "0:00",
        "2:18",
        "59:59",
        "1:00:00",
        "9:36:00",
    ]
    # Elapsed ticks are round clock values inside the plotted span, never past it.
    ticks_m, caption_m = elapsed_ticks(3.28 / 60)
    assert caption_m == "m:ss" and [label for label, _ in ticks_m] == [
        "0:00",
        "1:00",
        "2:00",
        "3:00",
    ]
    assert ticks_m[0][1] == 0.0 and 0.9 < ticks_m[-1][1] < 1.0
    ticks_s, _ = elapsed_ticks(45 / 3600)
    assert [label for label, _ in ticks_s] == ["0:00", "0:10", "0:20", "0:30", "0:40"]
    ticks_h, caption_h = elapsed_ticks(12.0)
    assert caption_h == "h:mm" and [label for label, _ in ticks_h] == [
        "0:00",
        "2:30",
        "5:00",
        "7:30",
        "10:00",
    ]


def test_overflow_menu_markup_is_static_and_scripted_by_the_shared_asset() -> None:
    menu = overprint.more_menu("<button type=button>Refresh</button>")
    assert menu == (
        "<details class=wb-more open><summary class=op-button aria-label='More actions'>"
        "More</summary><div class=wb-more-menu><button type=button>Refresh</button></div>"
        "</details>"
    )
    # Open by default so the actions are reachable without script; narrowed by the theme asset.
    assert "document.querySelectorAll('details.wb-more')" in overprint.SCRIPT
    assert "menu.open = !narrow.matches;" in overprint.SCRIPT
    # The live shell moved its utilities into the Settings drawer; the report keeps one menu.
    shell = campaign_shell()
    assert "<details class=wb-more" not in shell
    assert shell.count(overprint.SCRIPT) == 1
    report = render(evidence())
    assert report.count("<details class=wb-more open>") == 1
    assert report.count(overprint.SCRIPT) == 1
