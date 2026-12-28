"""Unified Overprint live campaign shell; credentials stay in memory only."""

import base64
import hashlib

from research_swarm.api import service_review
from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.view import _SCRIPT as REPORT_SCRIPT

_SCRIPT = (
    overprint.SCRIPT
    + """
const POLL_MS = 3000;
const loginWrap = document.querySelector('#login-wrap');
const login = document.querySelector('form');
const headerBar = document.querySelector('#shell-bar');
const mobileDock = document.querySelector('#shell-dock');
const titleEl = document.querySelector('#active-title');
const picker = document.querySelector('#campaign');
const cohorts = document.querySelector('#cohort');
const autoWrap = document.querySelector('#auto-wrap');
const autoRefresh = document.querySelector('#auto-refresh');
const submitOpen = document.querySelector('#submit-open');
const submitDialog = document.querySelector('#submit-dialog');
const submitClose = document.querySelector('#submit-close');
const submitForm = document.querySelector('#submit-form');
const candId = document.querySelector('#cand-id');
const candParams = document.querySelector('#cand-params');
const candDiff = document.querySelector('#cand-diff');
const candSubmit = document.querySelector('#cand-submit');
const submitStatus = document.querySelector('#submit-status');
const auditBtn = document.querySelector('#audit-open');
const shellTabs = [...document.querySelectorAll('[data-shell-tab]')];
const dockTabs = [...document.querySelectorAll('[data-shell-dock]')];
let frame = document.querySelector('iframe');
const status = document.querySelector('#status');
const loginStatus = document.querySelector('#login-status');
let token = '';
let campaignCursor = null;
let generation = 0;
let pollTimer = null;
let polling = false;
let lastRevision = null;
let lastTrialCount = null;
let lastUpdated = '';
let activeTab = 'overview';
let focusCandidate = null;
const base = new URL('./', location.href);


window.addEventListener('message', async event => {
  if (frame && event.source === frame.contentWindow && token && picker.value &&
      event.data?.type === 'swarm-focus' && typeof event.data.id === 'string' &&
      event.data.id.length <= 200) {
    focusCandidate = event.data.id;
    activeTab = 'lineage';
    await showView();
    return;
  }
  if (!frame || event.source !== frame.contentWindow || !token || !picker.value ||
      event.data?.type !== 'swarm-trials-request') return;
  const request = event.data;
  if (!Number.isInteger(request.id) || typeof request.q !== 'string' || request.q.length > 200 ||
      (request.cursor !== null && typeof request.cursor !== 'string')) return;
  const owner = frame;
  const current = generation;
  const query = new URLSearchParams({limit: '25', q: request.q});
  if (request.cursor) query.set('cursor', request.cursor);
  try {
    const path = 'v1/campaigns/' + encodeURIComponent(picker.value) + '/trials?' + query;
    const page = await read(path);
    if (frame === owner && current === generation) {
      owner.contentWindow.postMessage({type: 'swarm-trials-page', id: request.id, page}, '*');
    }
  } catch (error) {
    if (frame === owner && current === generation) {
      owner.contentWindow.postMessage({type: 'swarm-trials-page', id: request.id,
        error: error.message}, '*');
    }
  }
});
document.querySelector('#more-campaigns').addEventListener('click', async event => {
  if (!campaignCursor) return;
  event.target.disabled = true;
  const current = generation;
  try {
    const query = new URLSearchParams({limit: '100', cursor: campaignCursor});
    const page = await read('v1/campaigns?' + query);
    if (current !== generation) return;
    for (const item of page.items) picker.add(new Option(item.data.name, item.id));
    campaignCursor = page.next_cursor;
    event.target.hidden = !campaignCursor;
    picker.hidden = picker.options.length < 2;
  } catch (error) { status.textContent = error.message; }
  finally { event.target.disabled = false; }
});

function timeLabel() {
  return new Date().toLocaleTimeString([], {hour12: false});
}
function statusText() {
  const parts = ['Read-only capture'];
  if (lastTrialCount !== null) {
    parts.push(lastTrialCount + (lastTrialCount === 1 ? ' trial' : ' trials'));
  }
  if (lastUpdated) parts.push(lastUpdated);
  return parts.join(' · ');
}
function setActiveTab(tab, notifyFrame = true) {
  activeTab = tab;
  shellTabs.forEach(btn => {
    const on = btn.dataset.shellTab === tab;
    btn.setAttribute('aria-selected', String(on));
    btn.tabIndex = on ? 0 : -1;
  });
  dockTabs.forEach(btn => {
    if (btn.dataset.shellDock === tab) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  });
  if (notifyFrame && frame && frame.contentWindow) {
    frame.contentWindow.postMessage({type: 'swarm-tab', tab}, '*');
  }
}
shellTabs.forEach((btn, idx) => {
  btn.addEventListener('click', () => setActiveTab(btn.dataset.shellTab));
  btn.addEventListener('keydown', event => {
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? shellTabs.length - 1 :
      event.key === 'ArrowRight' ? (idx + 1) % shellTabs.length :
      event.key === 'ArrowLeft' ? (idx + shellTabs.length - 1) % shellTabs.length : null;
    if (next !== null) {
      event.preventDefault();
      setActiveTab(shellTabs[next].dataset.shellTab);
      shellTabs[next].focus();
    }
  });
});
dockTabs.forEach(btn => btn.addEventListener('click', () => setActiveTab(btn.dataset.shellDock)));
window.addEventListener('message', event => {
  if (frame && event.source === frame.contentWindow && event.data?.type === 'swarm-tab-active') {
    setActiveTab(event.data.tab, false);
  }
});
if (auditBtn) {
  auditBtn.addEventListener('click', () => {
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage({type: 'swarm-audit'}, '*');
    }
  });
}
function openSubmit() {
  if (!submitDialog) return;
  if (typeof submitDialog.showModal === 'function') {
    if (!submitDialog.open) submitDialog.showModal();
  } else {
    submitDialog.setAttribute('open', '');
  }
}
function closeSubmit() {
  if (!submitDialog) return;
  if (typeof submitDialog.close === 'function' && submitDialog.open) submitDialog.close();
  else submitDialog.removeAttribute('open');
}
if (submitOpen) submitOpen.addEventListener('click', openSubmit);
if (submitClose) submitClose.addEventListener('click', closeSubmit);
if (submitDialog) {
  submitDialog.addEventListener('click', event => {
    if (event.target === submitDialog) closeSubmit();
  });
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}
function startPolling() {
  stopPolling();
  if (!autoRefresh.checked || !token || !picker.value || document.hidden) return;
  pollTimer = setInterval(pollOnce, POLL_MS);
}
async function read(path, asText = false) {
  const response = await fetch(new URL(path, base), {
    headers: {Authorization: 'Bearer ' + token}, cache: 'no-store',
  });
  if (!response.ok) throw new Error('Request failed (' + response.status + ')');
  return asText ? response.text() : response.json();
}
async function postJson(path, body) {
  const response = await fetch(new URL(path, base), {
    method: 'POST',
    headers: {
      Authorization: 'Bearer ' + token,
      'Content-Type': 'application/json',
    },
    cache: 'no-store',
    body: JSON.stringify(body),
  });
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch {}
  if (!response.ok) {
    const detail = data && typeof data.detail === 'string'
      ? data.detail : 'Request failed (' + response.status + ')';
    throw new Error(detail);
  }
  return data;
}
function clearView() { frame.removeAttribute('srcdoc'); frame.hidden = true; }
function syncCohorts(snapshot) {
  const previous = cohorts.value;
  cohorts.replaceChildren();
  const list = Array.isArray(snapshot.observed_cohorts) ? snapshot.observed_cohorts : [];
  for (const cohort of list) {
    const label = cohort.fidelity == null
      ? cohort.comparison_digest : 'Fidelity ' + cohort.fidelity;
    cohorts.add(new Option(label, cohort.comparison_digest));
  }
  if (previous && [...cohorts.options].some(opt => opt.value === previous)) {
    cohorts.value = previous;
  }
  cohorts.hidden = cohorts.options.length < 2;
}
async function showCampaign() {
  const current = ++generation;
  stopPolling();
  clearView();
  cohorts.replaceChildren();
  cohorts.hidden = true;
  focusCandidate = null;
  lastRevision = null;
  lastTrialCount = null;
  if (!picker.value) return;
  if (titleEl) titleEl.textContent = picker.value;
  status.textContent = 'Loading campaign…';
  try {
    const snapshot = await read('v1/campaigns/' + encodeURIComponent(picker.value) + '/snapshot');
    if (current !== generation) return;
    lastRevision = snapshot.campaign_revision ?? null;
    lastTrialCount = snapshot.meter.trials;
    syncCohorts(snapshot);
    await showView(current);
    if (current !== generation) return;
    startPolling();
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  }
}
async function showView(current = ++generation) {
  clearView();
  status.textContent = 'Loading campaign…';
  try {
    const params = new URLSearchParams();
    if (cohorts.value) params.set('comparison_digest', cohorts.value);
    if (focusCandidate) params.set('focus_candidate', focusCandidate);
    const query = '?' + params;
    const path = 'v1/campaigns/' + encodeURIComponent(picker.value) + '/view' + query;
    const html = await read(path, true);
    if (current !== generation) return;
    const nextFrame = frame.cloneNode(false);
    const loaded = new Promise(resolve =>
      nextFrame.addEventListener('load', resolve, {once: true}));
    nextFrame.srcdoc = html;
    nextFrame.hidden = false;
    frame.replaceWith(nextFrame);
    frame = nextFrame;
    await loaded;
    document.dispatchEvent(new Event('swarm-frame-ready'));
    setActiveTab(activeTab, true);
    frame.contentWindow.postMessage({type: 'swarm-live'}, '*');
    if (current !== generation) return;
    lastUpdated = timeLabel();
    status.textContent = statusText();
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  }
}
async function pollOnce() {
  if (polling || !autoRefresh.checked || !token || !picker.value || document.hidden) return;
  polling = true;
  const current = generation;
  const campaignId = picker.value;
  const encoded = encodeURIComponent(campaignId);
  try {
    const snapshot = await read('v1/campaigns/' + encoded + '/snapshot');
    if (current !== generation || picker.value !== campaignId || !autoRefresh.checked) return;
    const nextRevision = snapshot.campaign_revision ?? null;
    const nextTrialCount = snapshot.meter.trials;
    const changed = nextRevision !== lastRevision || nextTrialCount !== lastTrialCount;
    lastRevision = nextRevision;
    lastTrialCount = nextTrialCount;
    lastUpdated = timeLabel();
    if (changed) {
      syncCohorts(snapshot);
      await showView(current);
    } else {
      status.textContent = statusText();
    }
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  } finally {
    polling = false;
  }
}
login.addEventListener('submit', async event => {
  event.preventDefault();
  const current = ++generation;
  stopPolling();
  token = document.querySelector('#token').value;
  document.querySelector('#token').value = '';
  clearView();
  picker.replaceChildren();
  picker.hidden = true;
  cohorts.hidden = true;
  submitStatus.textContent = '';
  loginStatus.textContent = 'Connecting…';
  status.textContent = 'Loading campaigns…';
  try {
    campaignCursor = null;
    {
      const query = new URLSearchParams({limit: '100'});
      if (campaignCursor) query.set('cursor', campaignCursor);
      const page = await read('v1/campaigns?' + query);
      if (current !== generation) return;
      for (const item of page.items) {
        picker.add(new Option(item.data.name + ' · ' + item.id, item.id));
      }
      campaignCursor = page.next_cursor;
      document.querySelector('#more-campaigns').hidden = !campaignCursor;
    }
    if (!picker.options.length) {
      loginStatus.textContent = 'No campaigns in this workspace.';
      status.textContent = 'No campaigns in this workspace.';
      return;
    }
    picker.hidden = picker.options.length < 2;
    if (titleEl) titleEl.hidden = picker.options.length >= 2;
    loginWrap.hidden = true;
    headerBar.hidden = false;
    mobileDock.hidden = false;
    autoWrap.hidden = false;
    submitOpen.hidden = false;
    document.querySelector('#disconnect').hidden = false;
    await showCampaign();
  } catch (error) {
    if (current === generation) {
      token = '';
      picker.replaceChildren();
      loginStatus.textContent = error.message;
      status.textContent = error.message;
    }
  }
});
submitForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (!token || !picker.value) {
    submitStatus.textContent = 'Connect and select a campaign first.';
    return;
  }
  const id = candId.value.trim();
  if (!id) {
    submitStatus.textContent = 'Candidate ID is required.';
    return;
  }
  let params = {};
  const rawParams = candParams.value.trim();
  if (rawParams) {
    try {
      const parsed = JSON.parse(rawParams);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        submitStatus.textContent = 'Params must be a JSON object.';
        return;
      }
      params = parsed;
    } catch {
      submitStatus.textContent = 'Params must be valid JSON.';
      return;
    }
  }
  const payload = {candidate_id: id, params};
  if (candDiff.value.trim()) payload.diff = candDiff.value;
  candSubmit.disabled = true;
  submitStatus.textContent = 'Submitting…';
  try {
    const receipt = await postJson(
      'v1/campaigns/' + encodeURIComponent(picker.value) + '/candidates',
      payload,
    );
    candId.value = '';
    candParams.value = '';
    candDiff.value = '';
    submitStatus.textContent = receipt && receipt.accepted
      ? 'Submitted ' + receipt.candidate_id + ' (' + receipt.trial_id + ')'
      : 'Already queued: ' + (receipt ? receipt.candidate_id : id);
    await showCampaign();
    closeSubmit();
  } catch (error) {
    submitStatus.textContent = error.message;
  } finally {
    candSubmit.disabled = false;
  }
});
picker.addEventListener('change', () => {
  submitStatus.textContent = '';
  showCampaign();
});
cohorts.addEventListener('change', () => showView());
document.querySelector('#refresh').addEventListener('click', showCampaign);
autoRefresh.addEventListener('change', () => {
  if (autoRefresh.checked) {
    startPolling();
    pollOnce();
  } else {
    stopPolling();
    if (token && picker.value) status.textContent = statusText();
  }
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopPolling();
  } else if (autoRefresh.checked && token && picker.value) {
    startPolling();
    pollOnce();
  }
});
document.querySelector('#disconnect').addEventListener('click', () => {
  ++generation;
  stopPolling();
  closeSubmit();
  token = '';
  lastRevision = null;
  lastTrialCount = null;
  lastUpdated = '';
  autoRefresh.checked = false;
  autoWrap.hidden = true;
  submitOpen.hidden = true;
  candId.value = '';
  candParams.value = '';
  candDiff.value = '';
  submitStatus.textContent = '';
  clearView();
  picker.replaceChildren();
  cohorts.replaceChildren();
  picker.hidden = cohorts.hidden = true;
  headerBar.hidden = true;
  mobileDock.hidden = true;
  loginWrap.hidden = false;
  document.querySelector('#disconnect').hidden = true;
  loginStatus.textContent = 'Disconnected.';
  status.textContent = 'Disconnected';
});
"""
)


def campaign_shell() -> str:
    digest = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    report_digest = base64.b64encode(hashlib.sha256(REPORT_SCRIPT.encode()).digest()).decode()
    shell_css = (
        overprint.STYLE + overprint.WORKBENCH_STYLE + "html,body{height:100%;overflow:hidden}"
        "#status,#login-status,#submit-status{font:12px var(--op-mono);color:var(--op-muted);"
        "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
        ".wb-brand select{width:auto;max-width:220px}"
        "#auto-wrap{display:inline-flex;align-items:center;gap:6px;cursor:pointer;"
        "font:12px var(--op-mono);white-space:nowrap;color:var(--op-muted)}"
        "#auto-wrap input{width:14px;height:14px;margin:0;accent-color:var(--op-ink)}"
        "#submit-form{display:grid;gap:12px}"
        "#submit-form textarea{font-family:var(--op-mono);resize:vertical}"
        "@media(max-width:760px){"
        # The shell dock sits in the page flow so it never covers the report frame.
        ".op #shell-dock{position:static;flex:none}"
        "#status{display:none}"
        ".wb-brand select{max-width:132px}"
        "}"
    )
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<meta http-equiv=Content-Security-Policy content=\"default-src 'none'; "
        f"script-src 'sha256-{digest}' 'sha256-{report_digest}'; "
        "style-src 'unsafe-inline'; font-src data:; img-src data:; connect-src 'self'; "
        "frame-src 'self' about:; base-uri 'self'; form-action 'none'\">"
        f"<title>Swarm · workbench</title><style>{shell_css}</style></head>{overprint.BODY}"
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
        "<select id=cohort class=op-input aria-label='Comparison cohort' hidden></select>"
        "<span id=status>Connect to your workspace.</span>"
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
        # Submit is an ordinary action here: the one primary button belongs to the report.
        "<button type=button id=submit-open class=op-button hidden>Submit</button>"
        + overprint.more_menu(
            "<label id=auto-wrap hidden><input id=auto-refresh type=checkbox> "
            "Auto-refresh (3s)</label>"
            "<button type=button id=refresh class=op-button data-tone=quiet>Refresh</button>"
            + overprint.THEME_CONTROL
            + "<button type=button id=audit-open class=op-button data-tone=quiet>Audit</button>"
            "<button type=button id=disconnect class=op-button data-tone=quiet hidden>"
            "Disconnect</button>"
        )
        + "</div></header>"
        "<iframe class=wb-shell-frame title='Campaign view' "
        "sandbox='allow-scripts allow-popups allow-popups-to-escape-sandbox' hidden></iframe>"
        "<nav class='op-dock wb-dock' id=shell-dock aria-label='Views' hidden>"
        "<button type=button data-shell-dock=overview aria-current=page>Overview</button>"
        "<button type=button data-shell-dock=trials>Trials</button>"
        "<button type=button data-shell-dock=lineage>Lineage</button>"
        "<button type=button data-shell-dock=brain>Brain</button>"
        "</nav>"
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
    overprint.SCRIPT
    + """
const POLL_MS = 3000;
const loginWrap = document.querySelector('#login-wrap');
const login = document.querySelector('form');
const projectInput = document.querySelector('#project');
const tokenInput = document.querySelector('#token');
const headerBar = document.querySelector('#shell-bar');
const mobileDock = document.querySelector('#shell-dock');
const projectBadge = document.querySelector('#project-badge');
const projectSelect = document.querySelector('#project-select');
const titleEl = document.querySelector('#active-title');
const picker = document.querySelector('#campaign');
const moreCampaignsBtn = document.querySelector('#more-campaigns');
const cohorts = document.querySelector('#cohort');
const runtimePill = document.querySelector('#runtime-state');
const controlsWrap = document.querySelector('#campaign-controls');
const startBtn = document.querySelector('#ctrl-start');
const pauseBtn = document.querySelector('#ctrl-pause');
const resumeBtn = document.querySelector('#ctrl-resume');
const cancelBtn = document.querySelector('#ctrl-cancel');
const autoWrap = document.querySelector('#auto-wrap');
const autoRefresh = document.querySelector('#auto-refresh');
const submitOpen = document.querySelector('#submit-open');
const submitDialog = document.querySelector('#submit-dialog');
const submitClose = document.querySelector('#submit-close');
const submitForm = document.querySelector('#submit-form');
const candId = document.querySelector('#cand-id');
const candParams = document.querySelector('#cand-params');
const candDiff = document.querySelector('#cand-diff');
const candSubmit = document.querySelector('#cand-submit');
const submitStatus = document.querySelector('#submit-status');
const auditBtn = document.querySelector('#audit-open');
const disconnectBtn = document.querySelector('#disconnect');
const shellTabs = [...document.querySelectorAll('[data-shell-tab]')];
const dockTabs = [...document.querySelectorAll('[data-shell-dock]')];
let frame = document.querySelector('iframe');
const status = document.querySelector('#status');
const loginStatus = document.querySelector('#login-status');
let projectId = '';
let token = '';
let adminMode = false;
let campaignCursor = null;
let generation = 0;
let pollTimer = null;
let polling = false;
let actionBusy = false;
let lastRevision = null;
let lastTrialCount = null;
let lastRuntimeState = '';
let lastDesiredState = '';
let lastLifecycleEventId = 0;
let lastCampaignEventId = 0;
let lastEventKind = '';
let lastUpdated = '';
let activeTab = 'overview';
let focusCandidate = null;
const campaignsById = new Map();
const base = new URL('./', location.href);

function projectBase() {
  return 'v1/projects/' + encodeURIComponent(projectId);
}
function campaignBase(campaignId) {
  return projectBase() + '/campaigns/' + encodeURIComponent(campaignId);
}

window.addEventListener('message', async event => {
  if (frame && event.source === frame.contentWindow && token && projectId && picker.value &&
      event.data?.type === 'swarm-focus' && typeof event.data.id === 'string' &&
      event.data.id.length <= 200) {
    focusCandidate = event.data.id;
    activeTab = 'lineage';
    await showView();
    return;
  }
  if (!frame || event.source !== frame.contentWindow || !token || !projectId || !picker.value ||
      event.data?.type !== 'swarm-trials-request') return;
  const request = event.data;
  if (!Number.isInteger(request.id) || typeof request.q !== 'string' || request.q.length > 200 ||
      (request.cursor !== null && typeof request.cursor !== 'string')) return;
  const owner = frame;
  const current = generation;
  const query = new URLSearchParams({limit: '25', q: request.q});
  if (request.cursor) query.set('cursor', request.cursor);
  try {
    const path = campaignBase(picker.value) + '/trials?' + query;
    const page = await read(path);
    if (frame === owner && current === generation) {
      owner.contentWindow.postMessage({type: 'swarm-trials-page', id: request.id, page}, '*');
    }
  } catch (error) {
    if (frame === owner && current === generation) {
      owner.contentWindow.postMessage({type: 'swarm-trials-page', id: request.id,
        error: error.message}, '*');
    }
  }
});

moreCampaignsBtn.addEventListener('click', async event => {
  if (!campaignCursor || !projectId || !token) return;
  event.target.disabled = true;
  const current = generation;
  try {
    const query = new URLSearchParams({limit: '100', order: 'newest', cursor: campaignCursor});
    const page = await read(projectBase() + '/campaigns?' + query);
    if (current !== generation) return;
    for (const item of page.items || []) {
      campaignsById.set(item.campaign_id, item);
      picker.add(new Option(item.campaign_id + ' · ' +
        (item.runtime_state || item.desired_state || 'unknown'), item.campaign_id));
    }
    campaignCursor = page.next_cursor || null;
    event.target.hidden = !campaignCursor;
    picker.hidden = picker.options.length < 2;
    if (titleEl) titleEl.hidden = picker.options.length >= 2;
  } catch (error) { status.textContent = error.message; }
  finally { event.target.disabled = false; }
});

function timeLabel() {
  return new Date().toLocaleTimeString([], {hour12: false});
}
function statusText() {
  const parts = [];
  if (lastTrialCount !== null) {
    parts.push(lastTrialCount + (lastTrialCount === 1 ? ' trial' : ' trials'));
  }
  if (lastEventKind) parts.push(lastEventKind);
  if (lastUpdated) parts.push(lastUpdated);
  return parts.join(' · ') || 'Live service';
}
function setActiveTab(tab, notifyFrame = true) {
  activeTab = tab;
  shellTabs.forEach(btn => {
    const on = btn.dataset.shellTab === tab;
    btn.setAttribute('aria-selected', String(on));
    btn.tabIndex = on ? 0 : -1;
  });
  dockTabs.forEach(btn => {
    if (btn.dataset.shellDock === tab) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  });
  if (notifyFrame && frame && frame.contentWindow) {
    frame.contentWindow.postMessage({type: 'swarm-tab', tab}, '*');
  }
}
shellTabs.forEach((btn, idx) => {
  btn.addEventListener('click', () => setActiveTab(btn.dataset.shellTab));
  btn.addEventListener('keydown', event => {
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? shellTabs.length - 1 :
      event.key === 'ArrowRight' ? (idx + 1) % shellTabs.length :
      event.key === 'ArrowLeft' ? (idx + shellTabs.length - 1) % shellTabs.length : null;
    if (next !== null) {
      event.preventDefault();
      setActiveTab(shellTabs[next].dataset.shellTab);
      shellTabs[next].focus();
    }
  });
});
dockTabs.forEach(btn => btn.addEventListener('click', () => setActiveTab(btn.dataset.shellDock)));
window.addEventListener('message', event => {
  if (frame && event.source === frame.contentWindow && event.data?.type === 'swarm-tab-active') {
    setActiveTab(event.data.tab, false);
  }
});
if (auditBtn) {
  auditBtn.addEventListener('click', () => {
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage({type: 'swarm-audit'}, '*');
    }
  });
}
function openSubmit() {
  if (!submitDialog) return;
  if (typeof submitDialog.showModal === 'function') {
    if (!submitDialog.open) submitDialog.showModal();
  } else {
    submitDialog.setAttribute('open', '');
  }
}
function closeSubmit() {
  if (!submitDialog) return;
  if (typeof submitDialog.close === 'function' && submitDialog.open) submitDialog.close();
  else submitDialog.removeAttribute('open');
}
if (submitOpen) submitOpen.addEventListener('click', openSubmit);
if (submitClose) submitClose.addEventListener('click', closeSubmit);
if (submitDialog) {
  submitDialog.addEventListener('click', event => {
    if (event.target === submitDialog) closeSubmit();
  });
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}
function startPolling() {
  stopPolling();
  if (!autoRefresh.checked || !token || !projectId || !picker.value || document.hidden) return;
  pollTimer = setInterval(pollOnce, POLL_MS);
}
async function read(path, asText = false) {
  const response = await fetch(new URL(path, base), {
    headers: {Authorization: 'Bearer ' + token}, cache: 'no-store',
  });
  if (!response.ok) {
    let detail = 'Request failed (' + response.status + ')';
    try {
      const text = await response.text();
      const data = text ? JSON.parse(text) : null;
      if (data && typeof data.detail === 'string') detail = data.detail;
    } catch {}
    throw new Error(detail);
  }
  return asText ? response.text() : response.json();
}
async function postJson(path, body = null) {
  const headers = {Authorization: 'Bearer ' + token};
  const init = {method: 'POST', headers, cache: 'no-store'};
  if (body !== null) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const response = await fetch(new URL(path, base), init);
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch {}
  if (!response.ok) {
    const detail = data && typeof data.detail === 'string'
      ? data.detail : 'Request failed (' + response.status + ')';
    throw new Error(detail);
  }
  return data;
}
function clearView() { frame.removeAttribute('srcdoc'); frame.hidden = true; }
function syncCampaignMeta(meta) {
  const runtime = meta && typeof meta.runtime_state === 'string' ? meta.runtime_state : '';
  const desired = meta && typeof meta.desired_state === 'string' ? meta.desired_state : '';
  lastRuntimeState = runtime;
  lastDesiredState = desired;
  if (runtimePill) {
    runtimePill.textContent = runtime || desired || '';
    runtimePill.dataset.state = runtime || desired || 'idle';
    runtimePill.hidden = !(runtime || desired);
  }
  const canStart = desired === 'created';
  const canPause = desired === 'running';
  const canResume = (desired === 'paused' || desired === 'failed') && runtime !== 'stopping';
  const canCancel = Boolean(desired) && desired !== 'completed' && desired !== 'cancelled';
  if (startBtn) { startBtn.hidden = !canStart; startBtn.disabled = actionBusy; }
  if (pauseBtn) { pauseBtn.hidden = !canPause; pauseBtn.disabled = actionBusy; }
  if (resumeBtn) { resumeBtn.hidden = !canResume; resumeBtn.disabled = actionBusy; }
  if (cancelBtn) { cancelBtn.hidden = !canCancel; cancelBtn.disabled = actionBusy; }
  if (controlsWrap) controlsWrap.hidden = !(canStart || canPause || canResume || canCancel);
  if (submitOpen) {
    submitOpen.disabled = desired === 'cancelled';
  }
}
function syncCohorts(snapshot) {
  const previous = cohorts.value;
  cohorts.replaceChildren();
  const list = Array.isArray(snapshot.observed_cohorts) ? snapshot.observed_cohorts : [];
  for (const cohort of list) {
    const label = cohort.fidelity == null
      ? cohort.comparison_digest : 'Fidelity ' + cohort.fidelity;
    cohorts.add(new Option(label, cohort.comparison_digest));
  }
  if (previous && [...cohorts.options].some(opt => opt.value === previous)) {
    cohorts.value = previous;
  }
  cohorts.hidden = cohorts.options.length < 2;
}
function absorbEvents(events) {
  if (!events || typeof events !== 'object') return false;
  let changed = false;
  const lifeItems = Array.isArray(events.lifecycle?.items) ? events.lifecycle.items : [];
  if (lifeItems.length) {
    const last = lifeItems[lifeItems.length - 1];
    if (typeof last.id === 'number' && last.id > lastLifecycleEventId) {
      lastLifecycleEventId = last.id;
      if (typeof last.kind === 'string') lastEventKind = last.kind;
      changed = true;
    }
  }
  const campItems = Array.isArray(events.campaign?.items) ? events.campaign.items : [];
  if (campItems.length) {
    const last = campItems[campItems.length - 1];
    if (typeof last.id === 'number' && last.id > lastCampaignEventId) {
      lastCampaignEventId = last.id;
      changed = true;
    }
  }
  return changed;
}
async function showCampaign() {
  const current = ++generation;
  stopPolling();
  clearView();
  cohorts.replaceChildren();
  cohorts.hidden = true;
  focusCandidate = null;
  lastRevision = null;
  lastTrialCount = null;
  lastLifecycleEventId = 0;
  lastCampaignEventId = 0;
  lastEventKind = '';
  if (!picker.value) return;
  if (titleEl) titleEl.textContent = picker.value;
  syncCampaignMeta(campaignsById.get(picker.value) || null);
  status.textContent = 'Loading campaign…';
  try {
    const cid = picker.value;
    const [meta, snapshot, events] = await Promise.all([
      read(campaignBase(cid)),
      read(campaignBase(cid) + '/snapshot'),
      read(campaignBase(cid) + '/events?limit=20'),
    ]);
    if (current !== generation) return;
    campaignsById.set(cid, meta);
    syncCampaignMeta(meta);
    absorbEvents(events);
    lastRevision = snapshot.campaign_revision ?? null;
    lastTrialCount = snapshot.meter.trials;
    syncCohorts(snapshot);
    await showView(current);
    if (current !== generation) return;
    startPolling();
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  }
}
async function showView(current = ++generation) {
  clearView();
  status.textContent = 'Loading campaign…';
  try {
    const params = new URLSearchParams();
    if (activeTab) params.set('tab', activeTab);
    if (cohorts.value) params.set('cohort', cohorts.value);
    if (focusCandidate) params.set('focus', focusCandidate);
    const query = params.toString() ? '?' + params : '';
    const path = campaignBase(picker.value) + '/report' + query;
    const html = await read(path, true);
    if (current !== generation) return;
    const nextFrame = frame.cloneNode(false);
    const loaded = new Promise(resolve =>
      nextFrame.addEventListener('load', resolve, {once: true}));
    nextFrame.srcdoc = html;
    nextFrame.hidden = false;
    frame.replaceWith(nextFrame);
    frame = nextFrame;
    await loaded;
    document.dispatchEvent(new Event('swarm-frame-ready'));
    setActiveTab(activeTab, true);
    frame.contentWindow.postMessage({type: 'swarm-live'}, '*');
    if (current !== generation) return;
    lastUpdated = timeLabel();
    status.textContent = statusText();
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  }
}
async function pollOnce() {
  if (polling || !autoRefresh.checked || !token || !projectId || !picker.value || document.hidden) {
    return;
  }
  polling = true;
  const current = generation;
  const campaignId = picker.value;
  try {
    const evParams = new URLSearchParams({
      after: String(lastLifecycleEventId),
      campaign_after: String(lastCampaignEventId),
      limit: '20',
    });
    const [meta, snapshot, events] = await Promise.all([
      read(campaignBase(campaignId)),
      read(campaignBase(campaignId) + '/snapshot'),
      read(campaignBase(campaignId) + '/events?' + evParams),
    ]);
    if (current !== generation || picker.value !== campaignId || !autoRefresh.checked) return;
    campaignsById.set(campaignId, meta);
    syncCampaignMeta(meta);
    absorbEvents(events);
    const nextRevision = snapshot.campaign_revision ?? null;
    const nextTrialCount = snapshot.meter.trials;
    const changed = nextRevision !== lastRevision || nextTrialCount !== lastTrialCount;
    lastRevision = nextRevision;
    lastTrialCount = nextTrialCount;
    lastUpdated = timeLabel();
    if (changed) {
      syncCohorts(snapshot);
      await showView(current);
    } else {
      status.textContent = statusText();
    }
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  } finally {
    polling = false;
  }
}
async function runLifecycleAction(action) {
  if (actionBusy || !token || !projectId || !picker.value) return;
  const campaignId = picker.value;
  if (action === 'cancel' &&
      !window.confirm('Cancel campaign ' + campaignId + '? This stops execution permanently.')) {
    return;
  }
  actionBusy = true;
  syncCampaignMeta(campaignsById.get(campaignId) || null);
  status.textContent = 'Applying ' + action + '…';
  try {
    const updated = await postJson(campaignBase(campaignId) + '/' + action);
    if (picker.value === campaignId) {
      campaignsById.set(campaignId, updated);
      syncCampaignMeta(updated);
      lastUpdated = timeLabel();
      status.textContent = statusText();
      await showCampaign();
    }
  } catch (error) {
    status.textContent = error.message;
  } finally {
    actionBusy = false;
    if (picker.value) syncCampaignMeta(campaignsById.get(picker.value) || null);
  }
}
if (startBtn) startBtn.addEventListener('click', () => runLifecycleAction('start'));
if (pauseBtn) pauseBtn.addEventListener('click', () => runLifecycleAction('pause'));
if (resumeBtn) resumeBtn.addEventListener('click', () => runLifecycleAction('resume'));
if (cancelBtn) cancelBtn.addEventListener('click', () => runLifecycleAction('cancel'));

async function loadProject(nextProject, fromLogin = false) {
  const current = ++generation;
  stopPolling();
  closeSubmit();
  projectId = nextProject;
  clearView();
  campaignsById.clear();
  picker.replaceChildren();
  cohorts.replaceChildren();
  picker.hidden = true;
  cohorts.hidden = true;
  moreCampaignsBtn.hidden = true;
  lastRevision = null;
  lastTrialCount = null;
  lastRuntimeState = '';
  lastDesiredState = '';
  lastLifecycleEventId = 0;
  lastCampaignEventId = 0;
  lastEventKind = '';
  lastUpdated = '';
  focusCandidate = null;
  syncCampaignMeta(null);
  submitStatus.textContent = '';
  status.textContent = 'Loading campaigns…';
  campaignCursor = null;
  const query = new URLSearchParams({limit: '100', order: 'newest'});
  const page = await read(projectBase() + '/campaigns?' + query);
  if (current !== generation) return false;
  for (const item of page.items || []) {
    campaignsById.set(item.campaign_id, item);
    picker.add(new Option(item.campaign_id + ' · ' +
        (item.runtime_state || item.desired_state || 'unknown'), item.campaign_id));
  }
  campaignCursor = page.next_cursor || null;
  moreCampaignsBtn.hidden = !campaignCursor;
  if (!picker.options.length) {
    if (!adminMode && fromLogin) {
      token = '';
      projectId = '';
      loginStatus.textContent = 'No campaigns in project ' + nextProject + '.';
      status.textContent = 'No campaigns in project.';
      return false;
    }
    if (projectSelect && adminMode) projectSelect.value = projectId;
    if (titleEl) {
      titleEl.textContent = 'No campaigns';
      titleEl.hidden = false;
    }
    loginWrap.hidden = true;
    headerBar.hidden = false;
    mobileDock.hidden = false;
    autoWrap.hidden = true;
    submitOpen.hidden = true;
    disconnectBtn.hidden = false;
    status.textContent = 'No campaigns in project ' + nextProject + '.';
    return true;
  }
  if (projectBadge) {
    projectBadge.textContent = projectId;
    projectBadge.hidden = adminMode;
  }
  if (projectSelect && adminMode) {
    projectSelect.value = projectId;
    projectSelect.hidden = false;
  }
  picker.hidden = picker.options.length < 2;
  if (titleEl) titleEl.hidden = picker.options.length >= 2;
  loginWrap.hidden = true;
  headerBar.hidden = false;
  mobileDock.hidden = false;
  autoWrap.hidden = false;
  submitOpen.hidden = false;
  disconnectBtn.hidden = false;
  await showCampaign();
  return true;
}

login.addEventListener('submit', async event => {
  event.preventDefault();
  const current = ++generation;
  stopPolling();
  const nextProject = projectInput.value.trim();
  const nextToken = tokenInput.value.trim();
  tokenInput.value = '';
  if (!nextToken) {
    loginStatus.textContent = 'Bearer token is required.';
    return;
  }
  token = nextToken;
  adminMode = !nextProject;
  if (projectSelect) {
    projectSelect.replaceChildren();
    projectSelect.hidden = true;
  }
  if (projectBadge) projectBadge.hidden = false;
  loginStatus.textContent = 'Connecting…';
  try {
    if (adminMode) {
      const payload = await read('v1/projects');
      if (current !== generation) return;
      const projects = payload.projects || [];
      if (!projects.length) {
        token = '';
        adminMode = false;
        loginStatus.textContent = 'No projects configured on this service.';
        return;
      }
      if (projectSelect) {
        for (const item of projects) {
          projectSelect.add(new Option(item.project_id, item.project_id));
        }
        projectSelect.hidden = false;
      }
      if (projectBadge) projectBadge.hidden = true;
      await loadProject(projects[0].project_id, true);
    } else {
      await loadProject(nextProject, true);
    }
  } catch (error) {
    if (current === generation || !headerBar || headerBar.hidden) {
      token = '';
      projectId = '';
      adminMode = false;
      campaignsById.clear();
      picker.replaceChildren();
      if (projectSelect) {
        projectSelect.replaceChildren();
        projectSelect.hidden = true;
      }
      if (projectBadge) projectBadge.hidden = false;
      loginStatus.textContent = error.message;
      status.textContent = error.message;
    }
  }
});
submitForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (!token || !projectId || !picker.value) {
    submitStatus.textContent = 'Connect and select a campaign first.';
    return;
  }
  const id = candId.value.trim();
  if (!id) {
    submitStatus.textContent = 'Candidate ID is required.';
    return;
  }
  let params = {};
  const rawParams = candParams.value.trim();
  if (rawParams) {
    try {
      const parsed = JSON.parse(rawParams);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        submitStatus.textContent = 'Params must be a JSON object.';
        return;
      }
      params = parsed;
    } catch {
      submitStatus.textContent = 'Params must be valid JSON.';
      return;
    }
  }
  const payload = {candidate_id: id, params};
  if (candDiff.value.trim()) payload.diff = candDiff.value;
  candSubmit.disabled = true;
  submitStatus.textContent = 'Submitting…';
  try {
    const receipt = await postJson(campaignBase(picker.value) + '/candidates', payload);
    candId.value = '';
    candParams.value = '';
    candDiff.value = '';
    submitStatus.textContent = receipt && receipt.accepted
      ? 'Submitted ' + receipt.candidate_id + ' (' + receipt.trial_id + ')'
      : 'Already queued: ' + (receipt ? receipt.candidate_id : id);
    await showCampaign();
    closeSubmit();
  } catch (error) {
    submitStatus.textContent = error.message;
  } finally {
    candSubmit.disabled = false;
  }
});
if (projectSelect) {
  projectSelect.addEventListener('change', () => {
    if (!token || !projectSelect.value) return;
    loadProject(projectSelect.value, false).catch(error => {
      status.textContent = error.message;
    });
  });
}
picker.addEventListener('change', () => {
  submitStatus.textContent = '';
  showCampaign();
});
cohorts.addEventListener('change', () => showView());
document.querySelector('#refresh').addEventListener('click', showCampaign);
autoRefresh.addEventListener('change', () => {
  if (autoRefresh.checked) {
    startPolling();
    pollOnce();
  } else {
    stopPolling();
    if (token && projectId && picker.value) status.textContent = statusText();
  }
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopPolling();
  } else if (autoRefresh.checked && token && projectId && picker.value) {
    startPolling();
    pollOnce();
  }
});
disconnectBtn.addEventListener('click', () => {
  ++generation;
  stopPolling();
  closeSubmit();
  token = '';
  projectId = '';
  adminMode = false;
  projectInput.value = '';
  tokenInput.value = '';
  campaignsById.clear();
  lastRevision = null;
  lastTrialCount = null;
  lastRuntimeState = '';
  lastDesiredState = '';
  lastLifecycleEventId = 0;
  lastCampaignEventId = 0;
  lastEventKind = '';
  lastUpdated = '';
  focusCandidate = null;
  autoRefresh.checked = true;
  autoWrap.hidden = true;
  submitOpen.hidden = true;
  submitOpen.disabled = false;
  syncCampaignMeta(null);
  candId.value = '';
  candParams.value = '';
  candDiff.value = '';
  submitStatus.textContent = '';
  clearView();
  picker.replaceChildren();
  cohorts.replaceChildren();
  picker.hidden = cohorts.hidden = true;
  moreCampaignsBtn.hidden = true;
  if (projectBadge) {
    projectBadge.textContent = '';
    projectBadge.hidden = false;
  }
  if (projectSelect) {
    projectSelect.replaceChildren();
    projectSelect.hidden = true;
  }
  headerBar.hidden = true;
  mobileDock.hidden = true;
  loginWrap.hidden = false;
  disconnectBtn.hidden = true;
  loginStatus.textContent = 'Disconnected. Enter a project ID and bearer token to connect.';
  status.textContent = 'Disconnected';
  projectInput.focus();
});
"""
    + service_review.SCRIPT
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
    return (
        "default-src 'none'; "
        f"script-src 'sha256-{digest}' 'sha256-{report_digest}'; "
        "style-src 'unsafe-inline'; font-src data:; img-src data:; "
        "connect-src 'self'; frame-src 'self' about:; base-uri 'self'; form-action 'none'"
    )


def service_html() -> str:
    """Render the live Overprint Workbench shell for multi-project shared service mode."""
    csp = service_shell_csp()
    shell_css = (
        overprint.STYLE
        + overprint.WORKBENCH_STYLE
        + service_review.STYLE
        + "html,body{height:100%;overflow:hidden}"
        "#status,#login-status,#submit-status{font:12px var(--op-mono);color:var(--op-muted);"
        "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
        ".wb-brand select{width:auto;max-width:220px}"
        "#project-badge{font:12px var(--op-mono);color:var(--op-muted);"
        "border:1px solid var(--op-rule);padding:2px 7px;white-space:nowrap}"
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
        "#auto-wrap{display:inline-flex;align-items:center;gap:6px;cursor:pointer;"
        "font:12px var(--op-mono);white-space:nowrap;color:var(--op-muted)}"
        "#auto-wrap input{width:14px;height:14px;margin:0;accent-color:var(--op-ink)}"
        "#submit-form{display:grid;gap:12px}"
        "#submit-form textarea{font-family:var(--op-mono);resize:vertical}"
        "@media(max-width:760px){"
        # The shell dock sits in the page flow so it never covers the report frame.
        ".op #shell-dock{position:static;flex:none}"
        "#status,#project-badge{display:none}"
        "#shell-bar{height:auto;min-height:0;flex-wrap:wrap;padding:8px 12px;gap:8px}"
        "#shell-bar .wb-brand{flex:1 0 100%;display:flex;flex-wrap:wrap;gap:6px}"
        "#shell-bar .wb-brand #active-title{display:none}"
        "#shell-bar .wb-brand select{flex:1 0 100%;width:100%;max-width:100%;min-height:36px}"
        "#shell-bar .wb-header-actions{margin-left:0;flex:1 0 100%;flex-wrap:wrap}"
        "#shell-bar #campaign-controls{flex-wrap:wrap}"
        "}"
    )
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f'<meta http-equiv=Content-Security-Policy content="{csp}">'
        f"<title>Swarm · workbench</title><style>{shell_css}</style></head>{overprint.BODY}"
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
        "<span id=project-badge></span>"
        "<select id=project-select class=op-input aria-label=Project hidden></select>"
        "<h1 id=active-title>Campaigns</h1>"
        "<select id=campaign class=op-input aria-label=Campaign hidden></select>"
        "<button type=button id=more-campaigns class=op-button hidden>More campaigns</button>"
        "<select id=cohort class=op-input aria-label='Comparison cohort' hidden></select>"
        "<span id=runtime-state class=op-badge hidden></span>"
        "<span id=status>Connect to a project.</span>"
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
        "<button type=button id=evidence-open class=op-button>Evidence</button>"
        "<div id=campaign-controls hidden>"
        "<button type=button id=ctrl-start class=op-button hidden>Start</button>"
        "<button type=button id=ctrl-pause class=op-button hidden>Pause</button>"
        "<button type=button id=ctrl-resume class=op-button hidden>Resume</button>"
        "<button type=button id=ctrl-cancel class=op-button data-tone=quiet hidden>Cancel</button>"
        "</div>"
        # Submit is an ordinary action here: the one primary button belongs to the report.
        "<button type=button id=submit-open class=op-button hidden>Submit</button>"
        + overprint.more_menu(
            "<label id=auto-wrap hidden><input id=auto-refresh type=checkbox checked> "
            "Auto-refresh (3s)</label>"
            "<button type=button id=refresh class=op-button data-tone=quiet>Refresh</button>"
            + overprint.THEME_CONTROL
            + "<button type=button id=audit-open class=op-button data-tone=quiet>Audit</button>"
            "<button type=button id=disconnect class=op-button data-tone=quiet hidden>"
            "Switch project</button>"
        )
        + "</div></header>"
        "<iframe class=wb-shell-frame title='Campaign view' "
        "sandbox='allow-scripts allow-popups allow-popups-to-escape-sandbox' hidden></iframe>"
        "<nav class='op-dock wb-dock' id=shell-dock aria-label='Views' hidden>"
        "<button type=button data-shell-dock=overview aria-current=page>Overview</button>"
        "<button type=button data-shell-dock=trials>Trials</button>"
        "<button type=button data-shell-dock=lineage>Lineage</button>"
        "<button type=button data-shell-dock=brain>Brain</button>"
        "</nav>"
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
