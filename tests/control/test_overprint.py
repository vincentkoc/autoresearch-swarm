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
