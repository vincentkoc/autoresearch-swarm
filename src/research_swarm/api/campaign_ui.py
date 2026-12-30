"""Unified Overprint live campaign shell; credentials stay in memory only."""

import base64
import hashlib
from pathlib import Path

from research_swarm.api import service_review
from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.view import _COPY_SVG, TABLE_ROUTE_JS
from research_swarm.swarm.report.view import _SCRIPT as REPORT_SCRIPT

_SLIDERS_ICON = (
    "<svg viewBox='0 0 16 16' width='16' height='16' aria-hidden='true' focusable='false'>"
    "<path d='M2 4H14M2 8H14M2 12H14' stroke='currentColor' stroke-width='1.35' "
    "stroke-linecap='square'/>"
    "<rect x='4.2' y='2.4' width='2.6' height='3.2' fill='var(--paper)' "
    "stroke='currentColor' stroke-width='1.35'/>"
    "<rect x='9.4' y='6.4' width='2.6' height='3.2' fill='var(--paper)' "
    "stroke='currentColor' stroke-width='1.35'/>"
    "<rect x='5.8' y='10.4' width='2.6' height='3.2' fill='var(--paper)' "
    "stroke='currentColor' stroke-width='1.35'/>"
    "</svg>"
)

_SIDEBAR_ICON = (
    "<svg viewBox='0 0 16 16' width='14' height='14' aria-hidden='true' focusable='false'>"
    "<rect x='2' y='2.5' width='12' height='11' fill='none' stroke='currentColor' "
    "stroke-width='1.35'/>"
    "<path d='M6 2.5V13.5' stroke='currentColor' stroke-width='1.35'/>"
    "</svg>"
)

# Header freshness and connection state; filled by the live shell scripts.
_LIVE_INDICATORS = (
    "<span id=live-pill class=wb-live-pill title='Last live update' hidden></span>"
    "<span id=conn-state class=wb-conn role=status aria-live=polite hidden></span>"
    "<span id=route-note class=wb-conn data-state=notice role=status hidden></span>"
    "<button type=button id=copy-link class=wb-icon-btn aria-label='Copy link' "
    f"title='Copy link to this view'>{_COPY_SVG}</button>"
)

_ASSETS = Path(__file__).with_name("assets")


def _load_js(name: str) -> str:
    return (_ASSETS / name).read_text(encoding="utf-8")


_COPY_HELPER_JS = _load_js("copy_helper.js")

# Display preferences only: theme, auto-refresh and the last tab. Tokens, project and campaign
# identifiers and campaign data never touch browser storage; reads are whitelist-validated.
_PREFS_JS = _load_js("prefs.js")

# Runs right after <body> opens so a stored theme paints first, with no flash of the default.
_PREFS_BOOT_JS = _load_js("prefs_boot.js")

# Seamless live refresh: preload the next report invisibly over the visible one, carry the
# reader's tab, scroll, selection and open drawer across, then swap without a blank frame.
_LIVE_FRAME_JS = _load_js("live_frame.js")

# Polling health. A transient failure keeps the last good view and every credential and backs
# off from 3s to 60s; 401/403 stop polling and surface as an access problem.
_CONNECTION_JS = _load_js("connection.js")

# Shareable deep links. The hash names only the project, campaign, tab, open candidate and
# trials-table state, e.g. #/p/<project>/c/<campaign>/trials?candidate=<id>&q=<text>&sort=-score;
# credentials never enter the URL.
_ROUTE_JS = TABLE_ROUTE_JS + _load_js("route.js")

_SCRIPT = (
    _load_js("campaign_shell_head.js")
    + _COPY_HELPER_JS
    + _PREFS_JS
    + _load_js("campaign_shell_mid.js")
    + _LIVE_FRAME_JS
    + _CONNECTION_JS
    + _ROUTE_JS
    + _load_js("campaign_shell_tail.js")
)


def campaign_shell() -> str:
    digest = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    report_digest = base64.b64encode(hashlib.sha256(REPORT_SCRIPT.encode()).digest()).decode()
    boot_digest = base64.b64encode(hashlib.sha256(_PREFS_BOOT_JS.encode()).digest()).decode()
    shell_css = (
        overprint.STYLE + overprint.WORKBENCH_STYLE + "html,body{height:100%;overflow:hidden}"
        "#login-status,#submit-status{font:12px var(--op-mono);color:var(--op-muted);"
        "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
        ".wb-brand select{width:auto;max-width:240px}"
        "#auto-wrap{display:inline-flex;align-items:center;gap:8px;cursor:pointer;"
        "font:12px var(--op-mono);color:var(--op-ink)}"
        "#auto-wrap input{width:14px;height:14px;margin:0;accent-color:var(--op-ink)}"
        "#submit-form{display:grid;gap:12px}"
        "#submit-form textarea{font-family:var(--op-mono);resize:vertical}"
        "@media(max-width:760px){"
        # The shell dock sits in the page flow so it never covers the report frame.
        ".op #shell-dock{position:static;flex:none}"
        ".wb-brand select{max-width:180px}"
        "}"
    )
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<meta http-equiv=Content-Security-Policy content=\"default-src 'none'; "
        f"script-src 'sha256-{digest}' 'sha256-{report_digest}' 'sha256-{boot_digest}'; "
        "style-src 'unsafe-inline'; font-src data:; img-src data:; connect-src 'self'; "
        "frame-src 'self' about:; base-uri 'self'; form-action 'none'\">"
        f"<title>Swarm · workbench</title><style>{shell_css}</style></head>{overprint.BODY}"
        f"<script>{_PREFS_BOOT_JS}</script>"
        "<div class=wb-login-wrap id=login-wrap>"
        "<div class='op-panel wb-login-card'>"
        "<div class=op-meta>Autoresearch Swarm · Overprint</div>"
        "<h2>Connect to campaign workspace</h2>"
        "<form><div class=op-stack>"
        "<label class=op-field>Read credential"
        "<input id=token class=op-input type=password autocomplete=off required "
        "placeholder='Paste bearer token'></label>"
        "<div class=op-row><button class=op-button data-tone=primary>Connect</button>"
        "<span id=login-status role=status>Credentials stay in memory only.</span></div>"
        "</div></form></div></div>"
        "<header class='op-shell-bar wb-header' id=shell-bar hidden>"
        "<div class=wb-brand>"
        "<h1 id=active-title>Campaigns</h1>"
        "<select id=campaign class=op-input aria-label=Campaign hidden></select>"
        "<button type=button id=more-campaigns class=op-button hidden>More campaigns</button>"
        "</div>"
        "<div class='op-tablist wb-nav-tabs' role=tablist aria-label='Workbench views'>"
        "<button type=button class=op-tab role=tab data-shell-tab=overview "
        "aria-selected=true>Overview</button>"
        "<button type=button class=op-tab role=tab data-shell-tab=trials "
        "aria-selected=false tabindex=-1>Trials &amp; diffs</button>"
        "<button type=button class=op-tab role=tab data-shell-tab=lineage "
        "aria-selected=false tabindex=-1>Lineage</button>"
        "<button type=button class=op-tab role=tab data-shell-tab=brain "
        "aria-selected=false tabindex=-1>Brain</button>"
        "</div>"
        "<div class=wb-header-actions>"
        + _LIVE_INDICATORS
        + f"<button type=button id=settings-open class=wb-icon-btn aria-label='Settings' "
        f"title='Settings'>{_SLIDERS_ICON}</button>"
        "</div></header>"
        "<iframe class=wb-shell-frame title='Campaign view' "
        "sandbox='allow-scripts allow-popups allow-popups-to-escape-sandbox' hidden></iframe>"
        "<p id=frame-note class=wb-frame-note aria-hidden=true hidden></p>"
        "<nav class='op-dock wb-dock' id=shell-dock aria-label='Views' hidden>"
        "<button type=button data-shell-dock=overview aria-current=page>Overview</button>"
        "<button type=button data-shell-dock=trials>Trials</button>"
        "<button type=button data-shell-dock=lineage>Lineage</button>"
        "<button type=button data-shell-dock=brain>Brain</button>"
        "</nav>"
        "<dialog class='op-dialog op-drawer wb-drawer wb-drawer-right' id=settings-drawer "
        "aria-labelledby=settings-title>"
        "<div class=wb-drawer-head><div class=wb-drawer-heading>"
        "<h2 id=settings-title>Settings</h2></div>"
        "<button type=button id=settings-close class=op-button data-tone=quiet>Close</button>"
        "</div><div class=wb-drawer-body>"
        "<section class=wb-settings-group><span class=wb-settings-label>Appearance</span>"
        + overprint.THEME_CONTROL
        + "</section>"
        "<section class=wb-settings-group><span class=wb-settings-label>Live updates</span>"
        "<label id=auto-wrap hidden><input id=auto-refresh type=checkbox> "
        "Auto-refresh (3s)</label>"
        "<div class=wb-settings-actions>"
        "<button type=button id=refresh class=op-button>Refresh now</button>"
        "</div>"
        "<span id=status class=wb-settings-drawer-status role=status>"
        "Connect to your workspace.</span></section>"
        "<section class=wb-settings-group><span class=wb-settings-label>Campaign tools</span>"
        "<label id=cohort-wrap class=op-field hidden>Comparison cohort"
        "<select id=cohort class=op-input aria-label='Comparison cohort' hidden></select></label>"
        "<div class=wb-settings-actions>"
        "<button type=button id=submit-open class=op-button hidden>Submit candidate</button>"
        "<button type=button id=audit-open class=op-button>Audit &amp; provenance</button>"
        "</div></section>"
        "<section class=wb-settings-group><span class=wb-settings-label>Session</span>"
        "<div class=wb-settings-actions>"
        "<button type=button id=disconnect class=op-button data-tone=quiet hidden>"
        "Disconnect</button></div></section>"
        "</div></dialog>"
        "<dialog class='op-dialog op-drawer wb-drawer' id=submit-dialog>"
        "<div class=wb-drawer-head><div class=wb-drawer-heading><h2>Submit candidate</h2></div>"
        "<button type=button id=submit-close class=op-button data-tone=quiet>Close</button></div>"
        "<div class=wb-drawer-body>"
        "<form id=submit-form>"
        "<label class=op-field>Candidate ID <input id=cand-id class=op-input required "
        "maxlength=128 autocomplete=off placeholder='e.g. manual-1'></label>"
        "<label class=op-field>Params JSON <textarea id=cand-params class=op-input rows=3 "
        "placeholder='{\"lr\": 0.01}'></textarea></label>"
        "<label class=op-field>Unified diff <textarea id=cand-diff class=op-input rows=8 "
        "placeholder='--- a/app.py&#10;+++ b/app.py'></textarea></label>"
        "<div class=op-row><button type=submit id=cand-submit class=op-button data-tone=primary>"
        "Submit candidate</button><span id=submit-status role=status></span></div>"
        "</form></div></dialog>"
        f"<script>{_SCRIPT}</script></body></html>"
    )


_SERVICE_SCRIPT = (
    _load_js("service_shell_head.js")
    + _COPY_HELPER_JS
    + _PREFS_JS
    + _load_js("service_shell_mid.js")
    + _LIVE_FRAME_JS
    + _CONNECTION_JS
    + _ROUTE_JS
    + _load_js("service_shell_tail.js")
)


def _sha256_b64(script: str) -> str:
    return base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()


def report_csp() -> str:
    """Strict CSP for standalone or embedded Overprint campaign reports."""
    report_digest = _sha256_b64(REPORT_SCRIPT)
    return (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; font-src data:; img-src data:; "
        f"script-src 'sha256-{report_digest}'; "
        "base-uri 'none'; form-action 'none'"
    )


def service_shell_csp() -> str:
    """Strict CSP matching the shared service Overprint shell and embedded report."""
    digest = _sha256_b64(_SERVICE_SCRIPT)
    report_digest = _sha256_b64(REPORT_SCRIPT)
    boot_digest = _sha256_b64(_PREFS_BOOT_JS)
    return (
        "default-src 'none'; "
        f"script-src 'sha256-{digest}' 'sha256-{report_digest}' 'sha256-{boot_digest}'; "
        "style-src 'unsafe-inline'; font-src data:; img-src data:; "
        "connect-src 'self'; frame-src 'self' about:; base-uri 'self'; form-action 'none'"
    )


def service_html(*, open_access: bool = False) -> str:
    """Render the live Overprint Workbench shell for multi-project shared service mode."""
    csp = service_shell_csp()
    shell_css = (
        overprint.STYLE
        + overprint.WORKBENCH_STYLE
        + service_review.STYLE
        + "html,body{height:100%;overflow:hidden}"
        "#login-status,#submit-status{font:12px var(--op-mono);color:var(--op-muted);"
        "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
        "#runtime-state{white-space:nowrap;text-transform:uppercase;letter-spacing:.05em;"
        "color:var(--op-muted)}"
        "#runtime-state[data-state=running],#runtime-state[data-state=starting]{"
        "color:var(--op-action)}"
        "#runtime-state[data-state=completed]{color:var(--op-good)}"
        "#runtime-state[data-state=paused],#runtime-state[data-state=stopping]{"
        "color:var(--op-orange)}"
        "#runtime-state[data-state=failed],#runtime-state[data-state=cancelled]{"
        "color:var(--op-danger)}"
        "#campaign-controls{display:inline-flex;align-items:center;gap:4px}"
        "#auto-wrap{display:inline-flex;align-items:center;gap:8px;cursor:pointer;"
        "font:12px var(--op-mono);color:var(--op-ink)}"
        "#auto-wrap input{width:14px;height:14px;margin:0;accent-color:var(--op-ink)}"
        "#submit-form{display:grid;gap:12px}"
        "#submit-form textarea{font-family:var(--op-mono);resize:vertical}"
        "@media(max-width:960px){#runtime-state{display:none}}"
        "@media(max-width:760px){"
        # The shell dock sits in the page flow so it never covers the report frame.
        ".op #shell-dock{position:static;flex:none}"
        "#shell-bar{padding:0 10px;gap:8px}"
        "#shell-bar .wb-brand{flex:1 1 auto;min-width:0;gap:6px}"
        "#shell-bar .wb-header-actions{flex:none;gap:6px}"
        # Room for Copy link and Settings beside the workspace trigger on phones.
        "#shell-bar .wb-ws-trigger{max-width:calc(100vw - 124px);min-width:0;flex:0 1 auto;"
        "overflow:hidden}"
        "#shell-bar #settings-open{flex:none}"
        "}"
    )
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f'<meta http-equiv=Content-Security-Policy content="{csp}">'
        # The server, not the page, decides access; this only skips the sign-in form.
        + ("<meta name=swarm-access content=open>" if open_access else "")
        + f"<title>Swarm · workbench</title><style>{shell_css}</style></head>{overprint.BODY}"
        f"<script>{_PREFS_BOOT_JS}</script>"
        "<div class=wb-login-wrap id=login-wrap>"
        "<div class='op-panel wb-login-card'>"
        "<div class=op-meta>Autoresearch Swarm · Overprint</div>"
        "<h2>Connect to project workspace</h2>"
        "<form><div class=op-stack>"
        "<label class=op-field>Project ID"
        "<input id=project class=op-input type=text autocomplete=off spellcheck=false "
        "placeholder='e.g. demo-project (blank for admin key)'></label>"
        "<label class=op-field>Bearer token"
        "<input id=token class=op-input type=password autocomplete=off required "
        "placeholder='Paste project or admin bearer token'></label>"
        "<div class=op-row><button class=op-button data-tone=primary>Connect</button>"
        "<span id=login-status role=status>Credentials stay in memory only.</span></div>"
        "</div></form></div></div>"
        "<header class='op-shell-bar wb-header' id=shell-bar hidden>"
        "<div class=wb-brand>"
        "<button type=button id=workspace-open class=wb-ws-trigger "
        "aria-label='Open project and campaign sidebar' title='Switch project or campaign'>"
        f"{_SIDEBAR_ICON}"
        "<span id=header-state-sq class=wb-state-sq data-state=idle></span>"
        "<span class=wb-ws-trigger-label>"
        "<span id=workspace-proj class=wb-ws-trigger-proj></span>"
        "<span id=workspace-camp>Campaigns</span></span>"
        "<span id=header-trials class=wb-ws-trigger-meta hidden></span>"
        "<span aria-hidden=true>▾</span></button>"
        "<span id=runtime-state class=op-badge hidden></span>"
        "</div>"
        "<div class='op-tablist wb-nav-tabs' role=tablist aria-label='Workbench views'>"
        "<button type=button class=op-tab role=tab data-shell-tab=overview "
        "aria-selected=true>Overview</button>"
        "<button type=button class=op-tab role=tab data-shell-tab=trials "
        "aria-selected=false tabindex=-1>Trials &amp; diffs</button>"
        "<button type=button class=op-tab role=tab data-shell-tab=lineage "
        "aria-selected=false tabindex=-1>Lineage</button>"
        "<button type=button class=op-tab role=tab data-shell-tab=brain "
        "aria-selected=false tabindex=-1>Brain</button>"
        "</div>"
        "<div class=wb-header-actions>" + _LIVE_INDICATORS + "<div id=campaign-controls hidden>"
        "<button type=button id=ctrl-start class=op-button hidden>Start</button>"
        "<button type=button id=ctrl-pause class=op-button hidden>Pause</button>"
        "<button type=button id=ctrl-resume class=op-button hidden>Resume</button>"
        "<button type=button id=ctrl-cancel class=op-button data-tone=quiet hidden>Cancel</button>"
        "</div>"
        f"<button type=button id=settings-open class=wb-icon-btn aria-label='Settings' "
        f"title='Settings'>{_SLIDERS_ICON}</button>"
        "</div></header>"
        "<iframe class=wb-shell-frame title='Campaign view' "
        "sandbox='allow-scripts allow-popups allow-popups-to-escape-sandbox' hidden></iframe>"
        "<p id=frame-note class=wb-frame-note aria-hidden=true hidden></p>"
        "<nav class='op-dock wb-dock' id=shell-dock aria-label='Views' hidden>"
        "<button type=button data-shell-dock=overview aria-current=page>Overview</button>"
        "<button type=button data-shell-dock=trials>Trials</button>"
        "<button type=button data-shell-dock=lineage>Lineage</button>"
        "<button type=button data-shell-dock=brain>Brain</button>"
        "</nav>"
        "<dialog class='op-dialog op-drawer wb-drawer wb-drawer-left' id=workspace-drawer "
        "aria-labelledby=workspace-title>"
        "<div class=wb-drawer-head><div class=wb-drawer-heading>"
        "<h2 id=workspace-title>Workspaces</h2></div>"
        "<button type=button id=workspace-close class=op-button data-tone=quiet>Close</button>"
        "</div><div class=wb-drawer-body>"
        "<section class=wb-settings-group>"
        "<label class=wb-settings-label for=project-picker id=project-section-label>Project</label>"
        "<select id=project-picker class=op-input aria-label=Project></select></section>"
        "<input id=workspace-filter class=op-input type=search "
        "placeholder='Search projects and campaigns…' aria-label='Search projects and campaigns'>"
        "<div id=project-matches class=wb-proj-pills hidden></div>"
        "<section class=wb-settings-group>"
        "<div class=wb-code-head><span class=wb-settings-label>Campaigns</span>"
        "<span id=campaign-count class=wb-panel-sub>0</span></div>"
        "<ul id=campaign-list class=wb-camp-list></ul>"
        "<button type=button id=more-campaigns class=op-button hidden>More campaigns</button>"
        "</section></div></dialog>"
        "<dialog class='op-dialog op-drawer wb-drawer wb-drawer-right' id=settings-drawer "
        "aria-labelledby=settings-title>"
        "<div class=wb-drawer-head><div class=wb-drawer-heading>"
        "<h2 id=settings-title>Settings</h2></div>"
        "<button type=button id=settings-close class=op-button data-tone=quiet>Close</button>"
        "</div><div class=wb-drawer-body>"
        "<section class=wb-settings-group><span class=wb-settings-label>Appearance</span>"
        + overprint.THEME_CONTROL
        + "</section>"
        "<section class=wb-settings-group><span class=wb-settings-label>Live updates</span>"
        "<label id=auto-wrap hidden><input id=auto-refresh type=checkbox checked> "
        "Auto-refresh (3s)</label>"
        "<div class=wb-settings-actions>"
        "<button type=button id=refresh class=op-button>Refresh now</button>"
        "</div>"
        "<span id=status class=wb-settings-drawer-status role=status>"
        "Connect to a project.</span></section>"
        "<section class=wb-settings-group><span class=wb-settings-label>Campaign tools</span>"
        "<label id=cohort-wrap class=op-field hidden>Comparison cohort"
        "<select id=cohort class=op-input aria-label='Comparison cohort' hidden></select></label>"
        "<div class=wb-settings-actions>"
        "<button type=button id=submit-open class=op-button hidden>Submit candidate</button>"
        "<button type=button id=audit-open class=op-button>Audit &amp; provenance</button>"
        "<button type=button id=evidence-open class=op-button>Raw evidence &amp; events</button>"
        "</div></section>"
        "<section class=wb-settings-group><span class=wb-settings-label>Session</span>"
        "<span id=session-scope class=wb-settings-drawer-status></span>"
        "<div class=wb-settings-actions>"
        "<button type=button id=disconnect class=op-button data-tone=quiet hidden>"
        "Disconnect</button></div></section>"
        "</div></dialog>"
        "<dialog class='op-dialog op-drawer wb-drawer' id=submit-dialog>"
        "<div class=wb-drawer-head><div class=wb-drawer-heading><h2>Submit candidate</h2></div>"
        "<button type=button id=submit-close class=op-button data-tone=quiet>Close</button></div>"
        "<div class=wb-drawer-body>"
        "<form id=submit-form>"
        "<label class=op-field>Candidate ID <input id=cand-id class=op-input required "
        "maxlength=128 autocomplete=off placeholder='e.g. manual-1'></label>"
        "<label class=op-field>Params JSON <textarea id=cand-params class=op-input rows=3 "
        "placeholder='{\"lr\": 0.01}'></textarea></label>"
        "<label class=op-field>Unified diff <textarea id=cand-diff class=op-input rows=8 "
        "placeholder='--- a/app.py&#10;+++ b/app.py'></textarea></label>"
        "<div class=op-row><button type=submit id=cand-submit class=op-button data-tone=primary>"
        "Submit candidate</button><span id=submit-status role=status></span></div>"
        "</form></div></dialog>"
        + service_review.HTML
        + f"<script>{_SERVICE_SCRIPT}</script></body></html>"
    )


def html(*, service_mode: bool = False) -> str:
    """Return the standalone or shared-service Overprint live campaign shell."""
    return service_html() if service_mode else campaign_shell()
