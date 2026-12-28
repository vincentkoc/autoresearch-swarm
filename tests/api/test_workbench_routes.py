"""Shareable deep links name only public identifiers; credentials never enter the URL."""

import json
import re
import shutil
import subprocess

import pytest

from research_swarm.api.campaign_ui import (
    _ROUTE_JS,
    _SCRIPT,
    _SERVICE_SCRIPT,
    campaign_shell,
    service_html,
)
from research_swarm.swarm.report.view import _SCRIPT as REPORT_SCRIPT


@pytest.mark.parametrize("script", [_SCRIPT, _SERVICE_SCRIPT])
def test_only_the_route_writer_touches_history(script: str) -> None:
    assert _ROUTE_JS in script
    rest = script.replace(_ROUTE_JS, "")
    for api in ("pushState", "replaceState", "history[", "location.hash =", "location.href ="):
        assert api not in rest
    assert _ROUTE_JS.count("history[push ? 'pushState' : 'replaceState']") == 1
    # The URL is built from four public fields; no credential can reach it.
    writer = _ROUTE_JS.split("function routeHash", 1)[1].split("function routeNote", 1)[0]
    current = script.split("function currentRoute() {", 1)[1].split("};", 1)[0]
    for secret in ("token", "Authorization", "Bearer", "authHeaders"):
        assert secret not in writer and secret not in current
    fields = {"project", "campaign", "tab", "candidate"}
    assert set(re.findall(r"route\.(\w+)", _ROUTE_JS)) == fields
    assert set(re.findall(r"(\w+):", current)) == fields
    assert "encodeURIComponent(token" not in script and "?token" not in script


@pytest.mark.parametrize("html", [campaign_shell(), service_html()])
def test_copy_link_sits_in_the_header(html: str) -> None:
    header = html.split("id=shell-bar hidden>", 1)[1].split("</header>", 1)[0]
    assert "id=copy-link class=wb-icon-btn aria-label='Copy link'" in header
    assert "id=route-note class=wb-conn data-state=notice role=status hidden" in header


def test_exported_report_keeps_tab_and_candidate_in_its_own_hash() -> None:
    assert "history.replaceState(null, '', hash)" in REPORT_SCRIPT
    assert "if (!hashArmed || parent !== window) return;" in REPORT_SCRIPT
    assert "/^#(overview|trials|lineage|brain)(?:\\/candidate\\/(.+))?$/" in REPORT_SCRIPT
    # An embedded report never writes history; it tells the shell instead.
    assert "parent.postMessage({type: 'swarm-candidate', id: cid || null}, '*')" in REPORT_SCRIPT


def test_routes_round_trip_and_drop_everything_else() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    driver = (
        "const node = {addEventListener() {}, hidden: true, dataset: {}};\n"
        "globalThis.document = {querySelector: () => node};\n"
        "globalThis.window = {addEventListener() {}};\n"
        "globalThis.location = {hash: '', pathname: '/', search: ''};\n"
        "var frame = null; var token = '';\n"
        "function shellCopyText() {}\n"
        + _ROUTE_JS
        + "const odd = {project: 'team/α & β', campaign: 'run?#1/2', tab: 'lineage',\n"
        "  candidate: 'cand+1 %/x'};\n"
        "const hash = routeHash(odd);\n"
        "console.log(JSON.stringify({hash, back: parseRoute(hash),\n"
        "  extra: parseRoute('#/p/a/c/b/brain?token=secret&candidate=c&q=1'),\n"
        "  rebuilt: routeHash(parseRoute('#/p/a/c/b/brain?token=secret&candidate=c')),\n"
        "  badTab: parseRoute('#/p/a/c/b/settings'),\n"
        "  broken: parseRoute('#/p/%E0%A4%A/c/ok'),\n"
        "  plain: parseRoute('#lineage'), empty: routeHash({})}));\n"
    )
    proc = subprocess.run(
        [node, "-e", driver], capture_output=True, text=True, check=True, timeout=15
    )
    result = json.loads(proc.stdout)
    assert result["back"] == {
        "project": "team/α & β",
        "campaign": "run?#1/2",
        "tab": "lineage",
        "candidate": "cand+1 %/x",
    }
    assert result["hash"].count("/") == 5 and "#" not in result["hash"][1:]
    assert result["extra"] == {"project": "a", "campaign": "b", "tab": "brain", "candidate": "c"}
    assert result["rebuilt"] == "#/p/a/c/b/brain?candidate=c"
    assert result["badTab"]["tab"] == ""
    assert result["broken"] == {"project": "", "campaign": "ok", "tab": "", "candidate": ""}
    assert result["plain"] == {"project": "", "campaign": "", "tab": "", "candidate": ""}
    assert result["empty"] == ""


@pytest.mark.parametrize("script", [_SCRIPT, _SERVICE_SCRIPT])
def test_clearing_the_view_never_navigates_a_frame_in_place(script: str) -> None:
    # Removing srcdoc from a live iframe navigates it and adds a history entry.
    clear = script.split("function clearView() {", 1)[1].split("\n}\n", 1)[0]
    assert "frame.replaceWith(blank)" in clear
    assert "frame.removeAttribute('srcdoc')" not in script
