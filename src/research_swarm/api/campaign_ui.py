"""Same-origin campaign browser; credentials stay in memory, never URLs or storage."""

import base64
import hashlib

from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.view import _SCRIPT as REPORT_SCRIPT

_SCRIPT = (
    overprint.SCRIPT
    + """
const POLL_MS = 3000;
const login = document.querySelector('form');
const picker = document.querySelector('#campaign');
const cohorts = document.querySelector('#cohort');
const autoWrap = document.querySelector('#auto-wrap');
const autoRefresh = document.querySelector('#auto-refresh');
const submitDrawer = document.querySelector('#submit-drawer');
const submitForm = document.querySelector('#submit-form');
const candId = document.querySelector('#cand-id');
const candParams = document.querySelector('#cand-params');
const candDiff = document.querySelector('#cand-diff');
const candSubmit = document.querySelector('#cand-submit');
const submitStatus = document.querySelector('#submit-status');
let frame = document.querySelector('iframe');
const status = document.querySelector('#status');
let token = '';
let generation = 0;
let pollTimer = null;
let polling = false;
let lastRevision = null;
let lastTrialCount = null;
let lastUpdated = '';
const base = new URL('./', location.href);
function timeLabel() {
  return new Date().toLocaleTimeString([], {hour12: false});
}
function statusText() {
  const parts = ['Read-only capture'];
  if (autoRefresh.checked) parts.push('auto-refresh on');
  if (lastTrialCount !== null) {
    parts.push(lastTrialCount + (lastTrialCount === 1 ? ' trial' : ' trials'));
  }
  parts.push(lastUpdated ? 'updated ' + lastUpdated : 'refresh for current evidence');
  return parts.join(' · ');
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
  lastRevision = null;
  lastTrialCount = null;
  if (!picker.value) return;
  status.textContent = 'Loading campaign…';
  try {
    const snapshot = await read('v1/campaigns/' + encodeURIComponent(picker.value) + '/snapshot');
    if (current !== generation) return;
    lastRevision = snapshot.campaign_revision ?? null;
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
    const params = new URLSearchParams({embed: '1'});
    if (cohorts.value) params.set('comparison_digest', cohorts.value);
    const path = 'v1/campaigns/' + encodeURIComponent(picker.value) + '/view?' + params;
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
    const [snapshot, trialData] = await Promise.all([
      read('v1/campaigns/' + encoded + '/snapshot'),
      read('v1/campaigns/' + encoded + '/trials'),
    ]);
    if (current !== generation || picker.value !== campaignId || !autoRefresh.checked) return;
    const nextRevision = snapshot.campaign_revision ?? null;
    const nextTrialCount = Array.isArray(trialData.trials) ? trialData.trials.length : null;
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
  autoWrap.hidden = true;
  submitDrawer.hidden = true;
  submitDrawer.open = false;
  submitStatus.textContent = '';
  status.textContent = 'Loading campaigns…';
  try {
    let cursor = null;
    do {
      const query = new URLSearchParams({limit: '100'});
      if (cursor) query.set('cursor', cursor);
      const page = await read('v1/campaigns?' + query);
      if (current !== generation) return;
      for (const item of page.items) {
        picker.add(new Option(item.data.name + ' · ' + item.id, item.id));
      }
      cursor = page.next_cursor;
    } while (cursor);
    if (!picker.options.length) {
      status.textContent = 'No campaigns in this workspace.';
      return;
    }
    picker.hidden = picker.options.length < 2;
    login.hidden = true;
    autoWrap.hidden = false;
    submitDrawer.hidden = false;
    document.querySelector('#disconnect').hidden = false;
    await showCampaign();
  } catch (error) {
    if (current === generation) {
      token = '';
      picker.replaceChildren();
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
  token = '';
  lastRevision = null;
  lastTrialCount = null;
  lastUpdated = '';
  autoRefresh.checked = false;
  autoWrap.hidden = true;
  submitDrawer.hidden = true;
  submitDrawer.open = false;
  candId.value = '';
  candParams.value = '';
  candDiff.value = '';
  submitStatus.textContent = '';
  clearView();
  picker.replaceChildren();
  cohorts.replaceChildren();
  picker.hidden = cohorts.hidden = true;
  login.hidden = false;
  document.querySelector('#disconnect').hidden = true;
  status.textContent = 'Disconnected';
});
"""
)


def campaign_shell() -> str:
    digest = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    report_digest = base64.b64encode(hashlib.sha256(REPORT_SCRIPT.encode()).digest()).decode()
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<meta http-equiv=Content-Security-Policy content=\"default-src 'none'; "
        f"script-src 'sha256-{digest}' 'sha256-{report_digest}'; "
        "style-src 'unsafe-inline'; font-src data:; img-src data:; connect-src 'self'; "
        "frame-src 'self' about:; base-uri 'self'; form-action 'none'\">"
        f"<title>Swarm · campaigns</title><style>{overprint.STYLE}"
        "html,body{height:100%;margin:0;overflow:hidden}"
        "body{background:#fafaf8;color:#21272a;font:12px system-ui;"
        "display:flex;flex-direction:column}"
        "nav{flex:none;display:flex;align-items:center;gap:8px;padding:7px 14px;flex-wrap:wrap}"
        "nav .swarm-theme{margin-left:auto}"
        "input,select,button,textarea{font:inherit;padding:5px;border:1px solid #ddd;"
        "border-radius:4px;background:#fff;color:inherit}"
        "select{max-width:40vw}#status,#submit-status{color:#7e8588;font-size:11px}"
        "#auto-wrap{display:inline-flex;align-items:center;gap:4px;cursor:pointer;white-space:nowrap}"
        "#submit-drawer{flex:none;padding:4px 14px 6px;"
        "border-top:1px solid #ecece7;max-height:42dvh;overflow:auto}"
        "#submit-drawer summary{cursor:pointer;font-weight:600;color:#414a4f}"
        "#submit-form{display:grid;gap:8px;max-width:640px;margin-top:8px}"
        "#submit-form label{display:grid;gap:4px}"
        "#submit-form textarea{font-family:ui-monospace,SFMono-Regular,monospace;resize:vertical}"
        ".submit-actions{display:flex;align-items:center;gap:10px}"
        "iframe{flex:1 1 0;min-height:0;width:100%;height:auto;border:0;display:block}"
        "@media(max-width:760px){nav{gap:6px;padding:6px 10px}"
        "#status{flex-basis:100%;font-size:10px}}"
        "[hidden]{display:none!important}"
        f"{overprint.BRIDGE_STYLE}</style></head>{overprint.BODY}"
        "<nav><strong>Campaigns</strong><form><label>Read credential "
        "<input id=token type=password autocomplete=off required></label>"
        "<button>Connect</button></form><select id=campaign aria-label=Campaign hidden></select>"
        "<select id=cohort aria-label='Comparison cohort' hidden></select>"
        "<button id=refresh>Refresh</button>"
        "<label id=auto-wrap hidden><input id=auto-refresh type=checkbox> Auto-refresh (3s)</label>"
        "<button id=disconnect hidden>Disconnect</button>"
        "<span id=status>Connect to your workspace.</span>" + overprint.THEME_CONTROL + "</nav>"
        "<details id=submit-drawer hidden><summary>Submit candidate</summary>"
        "<form id=submit-form>"
        "<label>Candidate ID <input id=cand-id required maxlength=128 autocomplete=off "
        "placeholder='e.g. manual-1'></label>"
        "<label>Params JSON <textarea id=cand-params rows=2 "
        "placeholder='{\"lr\": 0.01}'></textarea></label>"
        "<label>Unified diff <textarea id=cand-diff rows=4 "
        "placeholder='--- a/app.py&#10;+++ b/app.py'></textarea></label>"
        "<div class=submit-actions><button type=submit id=cand-submit>Submit candidate</button>"
        "<span id=submit-status role=status></span></div></form></details>"
        "<iframe title='Campaign view' "
        "sandbox='allow-scripts allow-popups allow-popups-to-escape-sandbox' hidden></iframe>"
        f"<script>{_SCRIPT}</script></body></html>"
    )
