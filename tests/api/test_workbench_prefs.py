"""Workbench display preferences persist; credentials and campaign data never reach storage."""

import base64
import hashlib
import json
import re
import shutil
import subprocess

import pytest

from research_swarm.api import campaign_ui
from research_swarm.api.campaign_ui import (
    _PREFS_BOOT_JS,
    _PREFS_JS,
    _SCRIPT,
    _SERVICE_SCRIPT,
    campaign_shell,
    service_html,
    service_shell_csp,
)
from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.view import _SCRIPT as REPORT_SCRIPT

PREF_FIELDS = {"theme", "autoRefresh", "tab"}


def assert_display_prefs_only(text: str) -> None:
    """Browser storage holds display preferences only: one key, one whitelisted writer."""
    for forbidden in ("sessionStorage", "indexedDB", "document.cookie", "caches.open"):
        assert forbidden not in text
    rest = text.replace(_PREFS_JS, "").replace(_PREFS_BOOT_JS, "")
    assert "localStorage" not in rest
    assert "setItem" not in rest and "getItem" not in rest
    # Every write names a whitelisted display field; nothing else is ever handed to storage.
    writes = re.findall(r"savePrefs\(\{(\w+)", rest)
    assert set(writes) <= PREF_FIELDS
    assert len(writes) == rest.count("savePrefs(")


def test_prefs_module_has_one_key_one_writer_and_a_whitelist() -> None:
    assert _PREFS_JS.count("localStorage") == 2
    assert _PREFS_JS.count("setItem") == 1
    assert "localStorage.setItem(PREFS_KEY, JSON.stringify(cleanPrefs(" in _PREFS_JS
    assert "const PREFS_KEY = 'swarm-workbench-prefs';" in _PREFS_JS
    assert set(re.findall(r"prefs\.(\w+) =", _PREFS_JS)) == PREF_FIELDS
    # The pre-paint boot script only reads the theme and only applies a known one.
    assert "setItem" not in _PREFS_BOOT_JS
    assert _PREFS_BOOT_JS.count("localStorage.getItem('swarm-workbench-prefs')") == 1
    assert "['mono','night','ink'].includes(t)" in _PREFS_BOOT_JS
    # The sandboxed report and the shared theme script never use storage.
    for script in (REPORT_SCRIPT, overprint.SCRIPT):
        assert "localStorage" not in script and "Storage" not in script


@pytest.mark.parametrize("html", [campaign_shell(), service_html(), service_html(open_access=True)])
def test_shells_confine_storage_to_display_prefs(html: str) -> None:
    assert_display_prefs_only(html)
    # The boot script runs first in <body>, under its own exact CSP hash.
    boot = base64.b64encode(hashlib.sha256(_PREFS_BOOT_JS.encode()).digest()).decode()
    assert f"'sha256-{boot}'" in html
    body = html.split("</head>", 1)[1]
    assert body.startswith(overprint.BODY + f"<script>{_PREFS_BOOT_JS}</script>")


def test_service_csp_lists_the_boot_script() -> None:
    boot = base64.b64encode(hashlib.sha256(_PREFS_BOOT_JS.encode()).digest()).decode()
    assert f"'sha256-{boot}'" in service_shell_csp()


@pytest.mark.parametrize("script", [_SCRIPT, _SERVICE_SCRIPT])
def test_tab_and_auto_refresh_are_the_only_shell_writes(script: str) -> None:
    assert "savePrefs({tab})" in script
    assert "savePrefs({autoRefresh: autoRefresh.checked})" in script
    assert "savePrefs({theme: themePicker.value})" in script
    # Disconnect restores the stored preference rather than wiping it.
    assert "autoRefresh.checked = readPrefs().autoRefresh ??" in script
    assert "let activeTab = storedPrefs.tab || 'overview';" in script


def test_prefs_reads_and_writes_drop_everything_but_display_fields() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    driver = (
        "const store = new Map();\n"
        "globalThis.localStorage = {getItem: k => store.has(k) ? store.get(k) : null,\n"
        "  setItem: (k, v) => store.set(k, String(v))};\n"
        "globalThis.document = {querySelector: () => null, addEventListener() {}};\n"
        + _PREFS_JS
        + "savePrefs({theme: 'night', token: 'tok-secret', projectId: 'alpha',\n"
        "  campaign: 'secret-camp', tab: 'lineage', autoRefresh: false});\n"
        "const first = store.get(PREFS_KEY);\n"
        "store.set(PREFS_KEY, JSON.stringify({theme: 'evil', tab: 'trials', token: 'leak',\n"
        "  autoRefresh: 'yes'}));\n"
        "const polluted = readPrefs();\n"
        "store.set(PREFS_KEY, '{not json');\n"
        "const broken = readPrefs();\n"
        "savePrefs({theme: 'mono'});\n"
        "const repaired = store.get(PREFS_KEY);\n"
        "globalThis.localStorage = {getItem() { throw new Error('denied'); },\n"
        "  setItem() { throw new Error('denied'); }};\n"
        "const denied = readPrefs();\n"
        "savePrefs({theme: 'ink'});\n"
        "console.log(JSON.stringify({keys: [...store.keys()], first, polluted, broken,\n"
        "  repaired, denied}));\n"
    )
    proc = subprocess.run(
        [node, "-e", driver], capture_output=True, text=True, check=True, timeout=15
    )
    result = json.loads(proc.stdout)
    assert result["keys"] == ["swarm-workbench-prefs"]
    assert json.loads(result["first"]) == {"theme": "night", "autoRefresh": False, "tab": "lineage"}
    for leaked in ("tok-secret", "alpha", "secret-camp"):
        assert leaked not in result["first"]
    assert result["polluted"] == {"tab": "trials"}
    assert result["broken"] == {}
    assert json.loads(result["repaired"]) == {"theme": "mono"}
    assert result["denied"] == {}


def test_indicators_sit_in_both_headers() -> None:
    for html in (campaign_shell(), service_html()):
        header = html.split("id=shell-bar hidden>", 1)[1].split("</header>", 1)[0]
        assert campaign_ui._LIVE_INDICATORS in header
        assert "id=conn-state class=wb-conn role=status" in header
