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
from research_swarm.swarm.report.view import TABLE_ROUTE_JS


@pytest.mark.parametrize("script", [_SCRIPT, _SERVICE_SCRIPT])
def test_only_the_route_writer_touches_history(script: str) -> None:
    assert _ROUTE_JS in script
    rest = script.replace(_ROUTE_JS, "")
    for api in ("pushState", "replaceState", "history[", "location.hash =", "location.href ="):
        assert api not in rest
    assert _ROUTE_JS.count("history[push ? 'pushState' : 'replaceState']") == 1
    # The URL is built from five public fields; no credential can reach it.
    writer = _ROUTE_JS.split("function routeHash", 1)[1].split("function routeNote", 1)[0]
    current = script.split("function currentRoute() {", 1)[1].split("};", 1)[0]
    for secret in ("token", "Authorization", "Bearer", "authHeaders"):
        assert secret not in writer and secret not in current and secret not in TABLE_ROUTE_JS
    # Table state reaches the URL only through the shared reader of six public keys.
    assert _ROUTE_JS.startswith(TABLE_ROUTE_JS)
    assert "const TABLE_ROUTE_KEYS = ['q', 'status', 'model', 'sort', 'row', 'compare'];" in (
        TABLE_ROUTE_JS
    )
    assert "routeTable = readTableRoute(event.data.state);" in _ROUTE_JS
    assert "params.push(...tableRouteParams(route.table));" in _ROUTE_JS
    fields = {"project", "campaign", "tab", "candidate", "table"}
    assert set(re.findall(r"route\.(\w+)", _ROUTE_JS)) == fields
    assert set(re.findall(r"(\w+):", current)) == fields
    assert "encodeURIComponent(token" not in script and "?token" not in script


@pytest.mark.parametrize("html", [campaign_shell(), service_html()])
def test_copy_link_sits_in_the_header(html: str) -> None:
    header = html.split("id=shell-bar hidden>", 1)[1].split("</header>", 1)[0]
    assert "id=copy-link class=wb-icon-btn aria-label='Copy link'" in header
    assert "id=route-note class=wb-conn data-state=notice role=status hidden" in header


def test_exported_report_keeps_tab_candidate_and_table_in_its_own_hash() -> None:
    assert "history.replaceState(null, '', hash)" in REPORT_SCRIPT
    assert "if (!hashArmed || parent !== window) return;" in REPORT_SCRIPT
    assert (
        "/^#(overview|trials|lineage|brain)(?:\\/candidate\\/([^?]+))?(?:\\?(.*))?$/"
        in REPORT_SCRIPT
    )
    assert TABLE_ROUTE_JS in REPORT_SCRIPT
    assert "const query = tableRouteParams(tablePublic());" in REPORT_SCRIPT
    assert "applyTable(table, readTableRoute(new URLSearchParams(match[3] || '')));" in (
        REPORT_SCRIPT
    )
    # An embedded report never writes history; it tells the shell instead.
    assert "parent.postMessage({type: 'swarm-candidate', id: cid || null}, '*')" in REPORT_SCRIPT
    assert "{type: 'swarm-table', state: tablePublic()}, '*'), 120);" in REPORT_SCRIPT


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
        "  candidate: 'cand+1 %/x', table: {q: 'a&b=c #1', sort: '-score', row: 'trial/7',\n"
        "    compare: 'trial-1,trial 2', status: 'ok', model: 'openai:gpt-5.4-mini',\n"
        "    token: 'secret', page: 3}};\n"
        "const hash = routeHash(odd);\n"
        "console.log(JSON.stringify({hash, back: parseRoute(hash),\n"
        "  extra: parseRoute('#/p/a/c/b/brain?token=secret&candidate=c&q=1'),\n"
        "  rebuilt: routeHash(parseRoute('#/p/a/c/b/brain?token=secret&candidate=c')),\n"
        "  long: parseRoute('#/c/b/trials?q=' + 'x'.repeat(500)).table.q.length,\n"
        "  tableOnly: routeHash({campaign: 'b', tab: 'trials', table: {sort: 'rank', x: 1}}),\n"
        "  badTab: parseRoute('#/p/a/c/b/settings'),\n"
        "  broken: parseRoute('#/p/%E0%A4%A/c/ok'),\n"
        "  plain: parseRoute('#lineage'), empty: routeHash({})}));\n"
    )
    proc = subprocess.run(
        [node, "-e", driver], capture_output=True, text=True, check=True, timeout=15
    )
    result = json.loads(proc.stdout)
    # Table state round-trips; unknown keys (a credential included) never reach the URL.
    assert result["back"] == {
        "project": "team/α & β",
        "campaign": "run?#1/2",
        "tab": "lineage",
        "candidate": "cand+1 %/x",
        "table": {
            "q": "a&b=c #1",
            "status": "ok",
            "model": "openai:gpt-5.4-mini",
            "sort": "-score",
            "row": "trial/7",
            "compare": "trial-1,trial 2",
        },
    }
    assert result["hash"].count("/") == 5 and "#" not in result["hash"][1:]
    assert "secret" not in result["hash"] and "token" not in result["hash"]
    assert "page" not in result["hash"]
    assert result["extra"] == {
        "project": "a",
        "campaign": "b",
        "tab": "brain",
        "candidate": "c",
        "table": {"q": "1"},
    }
    assert result["rebuilt"] == "#/p/a/c/b/brain?candidate=c"
    assert result["long"] == 200
    assert result["tableOnly"] == "#/c/b/trials?sort=rank"
    assert result["badTab"]["tab"] == ""
    empty = {"project": "", "campaign": "", "tab": "", "candidate": "", "table": {}}
    assert result["broken"] == {**empty, "campaign": "ok"}
    assert result["plain"] == empty
    assert result["empty"] == ""


@pytest.mark.parametrize("script", [_SCRIPT, _SERVICE_SCRIPT])
def test_clearing_the_view_never_navigates_a_frame_in_place(script: str) -> None:
    # Removing srcdoc from a live iframe navigates it and adds a history entry.
    clear = script.split("function clearView() {", 1)[1].split("\n}\n", 1)[0]
    assert "frame.replaceWith(blank)" in clear
    assert "frame.removeAttribute('srcdoc')" not in script
