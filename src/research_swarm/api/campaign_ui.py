"""Unified Overprint live campaign shell; credentials stay in memory only."""

import base64
import hashlib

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

_COPY_HELPER_JS = r"""
async function shellCopyText(text) {
  const value = String(text ?? '');
  if (!value) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch {}
  try {
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.append(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return Boolean(ok);
  } catch {
    return false;
  }
}
"""

# Display preferences only: theme, auto-refresh and the last tab. Tokens, project and campaign
# identifiers and campaign data never touch browser storage; reads are whitelist-validated.
_PREFS_JS = r"""
const PREFS_KEY = 'swarm-workbench-prefs';
const PREF_THEMES = ['pop', 'mono', 'night', 'ink'];
const PREF_TABS = ['overview', 'trials', 'lineage', 'brain'];
function cleanPrefs(value) {
  const prefs = {};
  if (!value || typeof value !== 'object') return prefs;
  if (PREF_THEMES.includes(value.theme)) prefs.theme = value.theme;
  if (typeof value.autoRefresh === 'boolean') prefs.autoRefresh = value.autoRefresh;
  if (PREF_TABS.includes(value.tab)) prefs.tab = value.tab;
  return prefs;
}
function readPrefs() {
  try {
    return cleanPrefs(JSON.parse(localStorage.getItem(PREFS_KEY) || '{}'));
  } catch {
    return {};
  }
}
function savePrefs(patch) {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify(cleanPrefs({...readPrefs(), ...patch})));
  } catch {}
}
const themePicker = document.querySelector('#swarm-theme');
const storedPrefs = readPrefs();
if (themePicker && storedPrefs.theme && themePicker.value !== storedPrefs.theme) {
  themePicker.value = storedPrefs.theme;
  themePicker.dispatchEvent(new Event('change'));
}
document.addEventListener('swarm-theme-change', () => {
  if (themePicker) savePrefs({theme: themePicker.value});
});
"""

# Runs right after <body> opens so a stored theme paints first, with no flash of the default.
_PREFS_BOOT_JS = (
    "try{const t=(JSON.parse(localStorage.getItem('swarm-workbench-prefs')||'{}')||{}).theme;"
    "if(['mono','night','ink'].includes(t)){document.body.classList.remove('overprint-pop');"
    "document.body.classList.add('overprint-'+t);}}catch{}"
)

# Seamless live refresh: preload the next report invisibly over the visible one, carry the
# reader's tab, scroll, selection and open drawer across, then swap without a blank frame.
_LIVE_FRAME_JS = r"""
let pendingFrame = null;
let frameAsk = 0;
// The report ticks Elapsed while the campaign runs and marks it stale while offline.
function postRunState(target = frame) {
  if (target && target.contentWindow) {
    target.contentWindow.postMessage({type: 'swarm-run-state', state: liveRunState(),
      offline: failures > 0}, '*');
  }
}
function frameFor(source) {
  if (!source) return null;
  if (frame && source === frame.contentWindow) return frame;
  if (pendingFrame && source === pendingFrame.contentWindow) return pendingFrame;
  return null;
}
function askFrame(target, message, replyType, ms) {
  return new Promise(resolve => {
    const view = target && target.contentWindow;
    if (!view) {
      resolve(null);
      return;
    }
    const id = ++frameAsk;
    let timer = 0;
    const onMessage = event => {
      if (event.source === view && event.data?.type === replyType && event.data.id === id) {
        finish(event.data);
      }
    };
    function finish(value) {
      clearTimeout(timer);
      window.removeEventListener('message', onMessage);
      resolve(value);
    }
    window.addEventListener('message', onMessage);
    timer = setTimeout(() => finish(null), ms);
    view.postMessage({...message, id}, '*');
  });
}
async function swapFrame(html, current, live) {
  const old = frame;
  const shown = !old.hidden && old.hasAttribute('srcdoc');
  if (pendingFrame && pendingFrame !== frame) pendingFrame.remove();
  const next = old.cloneNode(false);
  next.removeAttribute('srcdoc');
  next.removeAttribute('style');
  next.hidden = false;
  next.dataset.preload = 'true';
  next.setAttribute('aria-hidden', 'true');
  next.tabIndex = -1;
  const loaded = new Promise(resolve => next.addEventListener('load', resolve, {once: true}));
  next.srcdoc = html;
  pendingFrame = next;
  if (shown) {
    // Same box as the visible report, so the replacement lays out at its final size.
    const box = old.getBoundingClientRect();
    Object.assign(next.style, {position: 'fixed', left: box.left + 'px', top: box.top + 'px',
      width: box.width + 'px', height: box.height + 'px'});
    old.after(next);
  } else {
    old.replaceWith(next);
    frame = next;
    syncFrameNote();
  }
  const stale = () => current !== generation || pendingFrame !== next;
  const abandon = () => {
    if (next !== frame) next.remove();
    return false;
  };
  await loaded;
  if (stale()) return abandon();
  const reader = shown && live
    ? await askFrame(old, {type: 'swarm-state-request'}, 'swarm-state', 400) : null;
  if (stale()) return abandon();
  if (themePicker) {
    next.contentWindow.postMessage({type: 'swarm-theme', theme: themePicker.value}, '*');
  }
  const deep = live ? '' : deepCandidate;
  deepCandidate = '';
  // A fresh report gets the linked candidate and the route's trials-table state.
  const table = readTableRoute(routeTable);
  const linked = deep || Object.keys(table).length ? {
    ...(deep ? {drawer: {run: '0', cid: deep}, traced: {run: '0', cid: deep}} : {}),
    table,
  } : null;
  const restored = await askFrame(next, {
    type: 'swarm-restore', tab: activeTab,
    state: reader ? reader.state : linked, known: reader ? reader.inventory : null,
  }, 'swarm-restored', 1500);
  if (stale()) return abandon();
  if (restored && typeof restored.candidate === 'string') routeCandidate = restored.candidate;
  if (restored && restored.table && typeof restored.table === 'object') {
    routeTable = readTableRoute(restored.table);
  }
  next.contentWindow.postMessage({type: 'swarm-live'}, '*');
  postRunState(next);
  next.removeAttribute('style');
  next.removeAttribute('data-preload');
  next.removeAttribute('aria-hidden');
  next.removeAttribute('tabindex');
  if (shown) {
    old.remove();
    frame = next;
  }
  pendingFrame = null;
  syncFrameNote();
  setActiveTab(activeTab, false);
  syncRoute(false);
  next.contentWindow.postMessage({type: 'swarm-reveal'}, '*');
  return {arrivals: restored && Number.isInteger(restored.arrivals) ? restored.arrivals : 0};
}
"""

# Polling health. A transient failure keeps the last good view and every credential and backs
# off from 3s to 60s; 401/403 stop polling and surface as an access problem.
_CONNECTION_JS = r"""
const RETRY_MIN_MS = 3000;
const RETRY_MAX_MS = 60000;
const connState = document.querySelector('#conn-state');
const livePill = document.querySelector('#live-pill');
let failures = 0;
let retryAt = 0;
let connTicker = null;
let connClear = null;
function requestError(response, detail) {
  const error = new Error(detail);
  error.status = response.status;
  return error;
}
function authError(error) {
  return error.status === 401 || error.status === 403;
}
function transientError(error) {
  return !error.status || error.status >= 500 || error.status === 408 || error.status === 429;
}
function setConn(state, text) {
  clearTimeout(connClear);
  connState.dataset.state = state;
  connState.textContent = text;
  connState.title = text;
  connState.hidden = !state;
}
function stopConnTicker() {
  clearInterval(connTicker);
  connTicker = null;
}
// Phones get the short form so the countdown is never cut off.
const narrowHeader = matchMedia('(max-width: 760px)');
function showRetry() {
  const seconds = Math.max(0, Math.ceil((retryAt - Date.now()) / 1000));
  setConn('offline', narrowHeader.matches ? 'Offline · ' + seconds + 's'
    : 'Offline — retrying in ' + seconds + 's');
  connState.title = 'Offline — retrying in ' + seconds + 's';
}
narrowHeader.addEventListener('change', () => { if (connTicker) showRetry(); });
function markOffline() {
  failures++;
  stopConnTicker();
  postRunState();
  if (!autoRefresh.checked) {
    setConn('offline', 'Offline — refresh to retry');
    return null;
  }
  const wait = Math.min(RETRY_MAX_MS, RETRY_MIN_MS * 2 ** (failures - 1));
  retryAt = Date.now() + wait;
  showRetry();
  connTicker = setInterval(showRetry, 1000);
  return wait;
}
function markOnline() {
  stopConnTicker();
  const recovered = failures > 0 || connState.dataset.state === 'auth';
  failures = 0;
  if (!recovered) return;
  postRunState();
  setConn('online', 'Reconnected');
  connClear = setTimeout(() => setConn('', ''), 4000);
}
function markAuth(error) {
  stopConnTicker();
  failures = 0;
  setConn('auth', 'Access denied (' + error.status + ') — sign in again');
}
function resetConn() {
  stopConnTicker();
  failures = 0;
  setConn('', '');
  livePill.hidden = true;
  livePill.textContent = '';
}
function showFreshness(added) {
  livePill.textContent = 'updated ' + timeLabel() +
    (added > 0 ? ' · +' + added + (added === 1 ? ' trial' : ' trials') : '');
  livePill.hidden = false;
}
"""

# Shareable deep links. The hash names only the project, campaign, tab, open candidate and
# trials-table state, e.g. #/p/<project>/c/<campaign>/trials?candidate=<id>&q=<text>&sort=-score;
# credentials never enter the URL.
_ROUTE_JS = (
    TABLE_ROUTE_JS
    + r"""
const ROUTE_TABS = ['overview', 'trials', 'lineage', 'brain'];
const routeNoteEl = document.querySelector('#route-note');
let routeReady = false;
let pendingRoute = parseRoute(location.hash);
let routeCandidate = '';
let deepCandidate = '';
let routeTable = {};
let lastFollowed = location.hash;
let routeNoteTimer = null;
function parseRoute(hash) {
  const route = {project: '', campaign: '', tab: '', candidate: '', table: {}};
  const raw = String(hash || '').replace(/^#/, '');
  if (!raw.startsWith('/')) return route;
  const cut = raw.indexOf('?');
  const parts = (cut < 0 ? raw : raw.slice(0, cut)).split('/').slice(1);
  const decode = value => {
    try { return decodeURIComponent(value).slice(0, 200); } catch { return ''; }
  };
  for (let i = 0; i < parts.length; i++) {
    if (parts[i] === 'p' && i + 1 < parts.length) route.project = decode(parts[++i]);
    else if (parts[i] === 'c' && i + 1 < parts.length) route.campaign = decode(parts[++i]);
    else if (ROUTE_TABS.includes(parts[i])) route.tab = parts[i];
  }
  const query = new URLSearchParams(cut < 0 ? '' : raw.slice(cut + 1));
  route.candidate = (query.get('candidate') || '').slice(0, 200);
  route.table = readTableRoute(query);
  return route;
}
function routeHash(route) {
  let hash = '';
  if (route.project) hash += '/p/' + encodeURIComponent(route.project);
  if (route.campaign) hash += '/c/' + encodeURIComponent(route.campaign);
  if (ROUTE_TABS.includes(route.tab)) hash += '/' + route.tab;
  const params = route.candidate ? ['candidate=' + encodeURIComponent(route.candidate)] : [];
  params.push(...tableRouteParams(route.table));
  if (hash && params.length) hash += '?' + params.join('&');
  return hash ? '#' + hash : '';
}
// Tab and drawer changes replace the entry; campaign and project changes push one for Back.
function writeHash(hash, push) {
  if (!routeReady || hash === location.hash) return;
  lastFollowed = hash;
  try {
    history[push ? 'pushState' : 'replaceState'](null, '',
      location.pathname + location.search + hash);
  } catch {}
}
function syncRoute(push = false) {
  writeHash(routeHash(currentRoute()), push);
}
// Push the destination first, so later in-place replacements never overwrite the origin.
function pushRoute(route) {
  writeHash(routeHash(route), true);
}
function routeNote(text) {
  clearTimeout(routeNoteTimer);
  routeNoteEl.textContent = text;
  routeNoteEl.hidden = false;
  routeNoteTimer = setTimeout(() => { routeNoteEl.hidden = true; }, 8000);
}
function showRouteCandidate(id) {
  routeCandidate = id;
  if (frame && frame.contentWindow) {
    frame.contentWindow.postMessage({type: 'swarm-show-candidate', id: id || null}, '*');
  }
}
function sameTable(a, b) {
  return tableRouteParams(a).join('&') === tableRouteParams(b).join('&');
}
function showRouteTable(table) {
  routeTable = readTableRoute(table);
  if (frame && frame.contentWindow) {
    frame.contentWindow.postMessage({type: 'swarm-table-state', state: routeTable}, '*');
  }
}
window.addEventListener('message', event => {
  if (!frame || event.source !== frame.contentWindow || frame.dataset.preload) return;
  if (event.data?.type === 'swarm-candidate') {
    const id = event.data.id;
    routeCandidate = typeof id === 'string' && id.length <= 200 ? id : '';
    syncRoute(false);
  } else if (event.data?.type === 'swarm-table' && event.data.state &&
      typeof event.data.state === 'object') {
    routeTable = readTableRoute(event.data.state);
    syncRoute(false);
  }
});
function onRouteChange() {
  if (location.hash === lastFollowed) return;
  lastFollowed = location.hash;
  const route = parseRoute(location.hash);
  if (!routeReady || !token) {
    pendingRoute = route;
    return;
  }
  followRoute(route);
}
window.addEventListener('popstate', onRouteChange);
window.addEventListener('hashchange', onRouteChange);
const copyLink = document.querySelector('#copy-link');
copyLink.addEventListener('click', async () => {
  const ok = await shellCopyText(location.href);
  copyLink.dataset.copied = String(ok);
  copyLink.title = ok ? 'Link copied' : 'Copy failed';
  setTimeout(() => {
    delete copyLink.dataset.copied;
    copyLink.title = 'Copy link to this view';
  }, 1400);
});
"""
)

_SCRIPT = (
    overprint.SCRIPT
    + _COPY_HELPER_JS
    + _PREFS_JS
    + """
const POLL_MS = 3000;
const loginWrap = document.querySelector('#login-wrap');
const login = document.querySelector('form');
const headerBar = document.querySelector('#shell-bar');
const mobileDock = document.querySelector('#shell-dock');
const titleEl = document.querySelector('#active-title');
const picker = document.querySelector('#campaign');
const cohorts = document.querySelector('#cohort');
const cohortWrap = document.querySelector('#cohort-wrap');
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
const settingsOpen = document.querySelector('#settings-open');
const settingsDrawer = document.querySelector('#settings-drawer');
const settingsClose = document.querySelector('#settings-close');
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
let activeTab = storedPrefs.tab || 'overview';
let focusCandidate = null;
const base = new URL('./', location.href);
if (typeof storedPrefs.autoRefresh === 'boolean') autoRefresh.checked = storedPrefs.autoRefresh;
// The read-only API has no runtime state; the report falls back to its captured state.
function liveRunState() { return ''; }
function currentRoute() {
  // A linked candidate counts until its report opens it (or shows it is absent).
  return {project: '', campaign: picker.value, tab: activeTab,
    candidate: routeCandidate || deepCandidate, table: routeTable};
}
function followRoute(route) {
  if (route.campaign && route.campaign !== picker.value) {
    if (![...picker.options].some(option => option.value === route.campaign)) {
      routeNote('Campaign ' + route.campaign + ' not found');
      syncRoute(false);
      return;
    }
    // Switch first, so the entry being restored is never rewritten with the old campaign.
    picker.value = route.campaign;
    showCampaign(route.candidate, route.table);
    if (route.tab) setActiveTab(route.tab, false);
    return;
  }
  if (route.tab && route.tab !== activeTab) setActiveTab(route.tab);
  if (route.candidate !== routeCandidate) showRouteCandidate(route.candidate);
  if (!sameTable(route.table, routeTable)) showRouteTable(route.table);
}
"""
    + _LIVE_FRAME_JS
    + _CONNECTION_JS
    + _ROUTE_JS
    + """
function openDialog(dlg) {
  if (!dlg) return;
  if (typeof dlg.showModal === 'function') {
    if (!dlg.open) dlg.showModal();
  } else {
    dlg.setAttribute('open', '');
  }
}
function closeDialog(dlg) {
  if (!dlg) return;
  if (typeof dlg.close === 'function' && dlg.open) dlg.close();
  else dlg.removeAttribute('open');
}
function closeSettings() { closeDialog(settingsDrawer); }
if (settingsOpen) settingsOpen.addEventListener('click', () => openDialog(settingsDrawer));
if (settingsClose) settingsClose.addEventListener('click', closeSettings);
if (settingsDrawer) {
  settingsDrawer.addEventListener('click', event => {
    if (event.target === settingsDrawer) closeSettings();
  });
}

window.addEventListener('message', async event => {
  const owner = frameFor(event.source);
  if (owner && event.data?.type === 'swarm-copy' &&
      Number.isInteger(event.data.id) && typeof event.data.text === 'string') {
    const ok = await shellCopyText(event.data.text);
    if (owner.isConnected && owner.contentWindow) {
      owner.contentWindow.postMessage({type: 'swarm-copy-result', id: event.data.id, ok}, '*');
    }
    return;
  }
  if (frame && event.source === frame.contentWindow && token && picker.value &&
      event.data?.type === 'swarm-focus' && typeof event.data.id === 'string' &&
      event.data.id.length <= 200) {
    focusCandidate = event.data.id;
    activeTab = 'lineage';
    await showView();
    return;
  }
  if (!owner || !token || !picker.value || event.data?.type !== 'swarm-trials-request') return;
  const request = event.data;
  if (!Number.isInteger(request.id) || typeof request.q !== 'string' || request.q.length > 200 ||
      (request.cursor !== null && typeof request.cursor !== 'string')) return;
  const current = generation;
  const query = new URLSearchParams({limit: '100', q: request.q});
  if (request.cursor) query.set('cursor', request.cursor);
  try {
    const path = 'v1/campaigns/' + encodeURIComponent(picker.value) + '/trials?' + query;
    const page = await read(path);
    if (owner.isConnected && current === generation) {
      owner.contentWindow.postMessage({type: 'swarm-trials-page', id: request.id, page}, '*');
    }
  } catch (error) {
    if (owner.isConnected && current === generation) {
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
  savePrefs({tab});
  syncRoute(false);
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
setActiveTab(activeTab, false);
window.addEventListener('message', event => {
  // A preloading report announces its server default tab; only the visible one is the reader's.
  if (frame && event.source === frame.contentWindow && !frame.dataset.preload &&
      event.data?.type === 'swarm-tab-active') {
    setActiveTab(event.data.tab, false);
  }
});
if (auditBtn) {
  auditBtn.addEventListener('click', () => {
    closeSettings();
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage({type: 'swarm-audit'}, '*');
    }
  });
}
function openSubmit() { closeSettings(); openDialog(submitDialog); }
function closeSubmit() { closeDialog(submitDialog); }
if (submitOpen) submitOpen.addEventListener('click', openSubmit);
if (submitClose) submitClose.addEventListener('click', closeSubmit);
if (submitDialog) {
  submitDialog.addEventListener('click', event => {
    if (event.target === submitDialog) closeSubmit();
  });
}

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}
function startPolling(delay = POLL_MS) {
  stopPolling();
  if (!autoRefresh.checked || !token || !picker.value || document.hidden) return;
  pollTimer = setTimeout(() => {
    pollTimer = null;
    pollOnce();
  }, delay);
}
async function read(path, asText = false) {
  const response = await fetch(new URL(path, base), {
    headers: {Authorization: 'Bearer ' + token}, cache: 'no-store',
  });
  if (!response.ok) throw requestError(response, 'Request failed (' + response.status + ')');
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
// Status lives in Settings; mirror it in the main area while no report is visible.
const frameNote = document.querySelector('#frame-note');
function syncFrameNote() {
  frameNote.textContent = status.textContent;
  frameNote.hidden = !frame.hidden || headerBar.hidden;
}
new MutationObserver(syncFrameNote).observe(status, {
  childList: true, characterData: true, subtree: true,
});
// Swap in a fresh blank frame: navigating the old one to blank in place would add a
// joint-history entry, so Back would first un-blank the frame instead of going back.
function clearView() {
  if (pendingFrame && pendingFrame !== frame) pendingFrame.remove();
  pendingFrame = null;
  const blank = frame.cloneNode(false);
  for (const name of ['srcdoc', 'style', 'data-preload', 'aria-hidden', 'tabindex']) {
    blank.removeAttribute(name);
  }
  blank.hidden = true;
  frame.replaceWith(blank);
  frame = blank;
  syncFrameNote();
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
  const hide = cohorts.options.length < 2;
  cohorts.hidden = hide;
  if (cohortWrap) cohortWrap.hidden = hide;
}
async function showCampaign(candidate = '', table = null) {
  const current = ++generation;
  stopPolling();
  clearView();
  cohorts.replaceChildren();
  cohorts.hidden = true;
  if (cohortWrap) cohortWrap.hidden = true;
  focusCandidate = null;
  lastRevision = null;
  lastTrialCount = null;
  livePill.hidden = true;
  // A linked candidate is focused in the capture and opened once the report is shown.
  routeCandidate = '';
  deepCandidate = candidate;
  routeTable = readTableRoute(table);
  if (candidate) focusCandidate = candidate;
  if (!picker.value) return;
  if (titleEl) titleEl.textContent = picker.value;
  status.textContent = 'Loading campaign…';
  try {
    const snapshot = await read('v1/campaigns/' + encodeURIComponent(picker.value) + '/snapshot');
    if (current !== generation) return;
    syncCohorts(snapshot);
    const shown = await showView(current);
    if (current !== generation) return;
    // An unrendered snapshot stays unrecorded, so the next poll renders it.
    if (shown) {
      lastRevision = snapshot.campaign_revision ?? null;
      lastTrialCount = snapshot.meter.trials;
      status.textContent = statusText();
      markOnline();
    }
    startPolling();
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  }
}
// Live polls rethrow so the poller owns offline and access handling; the view stays put.
async function showView(current = ++generation, live = false) {
  if (!live) status.textContent = 'Loading campaign…';
  try {
    const params = new URLSearchParams();
    if (cohorts.value) params.set('comparison_digest', cohorts.value);
    if (focusCandidate) params.set('focus_candidate', focusCandidate);
    const query = '?' + params;
    const path = 'v1/campaigns/' + encodeURIComponent(picker.value) + '/view' + query;
    const html = await read(path, true);
    if (current !== generation) return false;
    const swapped = await swapFrame(html, current, live);
    if (!swapped || current !== generation) return false;
    lastUpdated = timeLabel();
    status.textContent = statusText();
    return swapped;
  } catch (error) {
    if (live) throw error;
    if (current === generation) status.textContent = error.message;
    return false;
  }
}
async function pollOnce(force = false) {
  if (polling || (!force && !autoRefresh.checked) || !token || !picker.value ||
      document.hidden) {
    return;
  }
  polling = true;
  stopPolling();
  const current = generation;
  const campaignId = picker.value;
  const encoded = encodeURIComponent(campaignId);
  let next = POLL_MS;
  try {
    const snapshot = await read('v1/campaigns/' + encoded + '/snapshot');
    if (current !== generation || picker.value !== campaignId) return;
    const nextRevision = snapshot.campaign_revision ?? null;
    const nextTrialCount = snapshot.meter.trials;
    // Record the snapshot only once its view renders, so a failed render is retried.
    if (force || nextRevision !== lastRevision || nextTrialCount !== lastTrialCount) {
      const added = lastTrialCount === null ? 0 : nextTrialCount - lastTrialCount;
      syncCohorts(snapshot);
      if (!await showView(current, true)) return;
      showFreshness(added);
    }
    lastRevision = nextRevision;
    lastTrialCount = nextTrialCount;
    lastUpdated = timeLabel();
    status.textContent = statusText();
    markOnline();
  } catch (error) {
    if (current !== generation) return;
    if (authError(error)) {
      next = null;
      markAuth(error);
      status.textContent = error.message;
    } else if (transientError(error)) {
      next = markOffline();
      status.textContent = 'Offline · ' + error.message;
    } else {
      status.textContent = error.message;
    }
  } finally {
    polling = false;
    if (current === generation && next !== null) startPolling(next);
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
  if (cohortWrap) cohortWrap.hidden = true;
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
    const wanted = pendingRoute || parseRoute('');
    pendingRoute = null;
    let linked = '';
    let linkedTable = null;
    if (wanted.campaign) {
      if ([...picker.options].some(option => option.value === wanted.campaign)) {
        picker.value = wanted.campaign;
        linked = wanted.candidate;
        linkedTable = wanted.table;
      } else {
        routeNote('Campaign ' + wanted.campaign + ' not found · showing newest');
      }
    }
    if (wanted.tab) setActiveTab(wanted.tab, false);
    await showCampaign(linked, linkedTable);
    if (token) {
      routeReady = true;
      syncRoute(false);
    }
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
  syncRoute(true);
});
cohorts.addEventListener('change', () => { closeSettings(); showView(); });
document.querySelector('#refresh').addEventListener('click', () => {
  closeSettings();
  // A visible report refreshes in place; it is never blanked for a manual refresh.
  if (!frame.hidden && frame.hasAttribute('srcdoc')) pollOnce(true);
  else showCampaign();
});
autoRefresh.addEventListener('change', () => {
  savePrefs({autoRefresh: autoRefresh.checked});
  if (autoRefresh.checked) {
    startPolling();
    pollOnce();
  } else {
    stopPolling();
    if (failures) {
      stopConnTicker();
      setConn('offline', 'Offline — refresh to retry');
    }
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
  closeSettings();
  // Signing in again returns to the linked place; the URL never held the credential.
  routeReady = false;
  pendingRoute = parseRoute(location.hash);
  token = '';
  lastRevision = null;
  lastTrialCount = null;
  lastUpdated = '';
  resetConn();
  autoRefresh.checked = readPrefs().autoRefresh ?? false;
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
  if (cohortWrap) cohortWrap.hidden = true;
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
    overprint.SCRIPT
    + _COPY_HELPER_JS
    + _PREFS_JS
    + """
const POLL_MS = 3000;
const loginWrap = document.querySelector('#login-wrap');
const login = document.querySelector('form');
const projectInput = document.querySelector('#project');
const tokenInput = document.querySelector('#token');
const headerBar = document.querySelector('#shell-bar');
const mobileDock = document.querySelector('#shell-dock');
const workspaceOpen = document.querySelector('#workspace-open');
const workspaceDrawer = document.querySelector('#workspace-drawer');
const workspaceClose = document.querySelector('#workspace-close');
const workspaceFilter = document.querySelector('#workspace-filter');
const workspaceProjLabel = document.querySelector('#workspace-proj');
const workspaceCampLabel = document.querySelector('#workspace-camp');
const headerStateSq = document.querySelector('#header-state-sq');
const headerTrials = document.querySelector('#header-trials');
const projectPicker = document.querySelector('#project-picker');
const projectMatches = document.querySelector('#project-matches');
const projectSectionLabel = document.querySelector('#project-section-label');
const campaignList = document.querySelector('#campaign-list');
const campaignCount = document.querySelector('#campaign-count');
const moreCampaignsBtn = document.querySelector('#more-campaigns');
const cohorts = document.querySelector('#cohort');
const cohortWrap = document.querySelector('#cohort-wrap');
const runtimePill = document.querySelector('#runtime-state');
const controlsWrap = document.querySelector('#campaign-controls');
const startBtn = document.querySelector('#ctrl-start');
const pauseBtn = document.querySelector('#ctrl-pause');
const resumeBtn = document.querySelector('#ctrl-resume');
const cancelBtn = document.querySelector('#ctrl-cancel');
const settingsOpen = document.querySelector('#settings-open');
const settingsDrawer = document.querySelector('#settings-drawer');
const settingsClose = document.querySelector('#settings-close');
const sessionScope = document.querySelector('#session-scope');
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
let activeCampaignId = '';
let token = '';
// Open-access deployments sign in implicitly with admin scope and send no credential.
const openAccess = document.querySelector('meta[name=swarm-access][content=open]') !== null;
function authHeaders() {
  return openAccess ? {} : {Authorization: 'Bearer ' + token};
}
let adminMode = false;
let projectsList = [];
let campaignOrder = [];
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
let activeTab = storedPrefs.tab || 'overview';
let focusCandidate = null;
const campaignsById = new Map();
const liveTrialsById = new Map();
const base = new URL('./', location.href);
if (typeof storedPrefs.autoRefresh === 'boolean') autoRefresh.checked = storedPrefs.autoRefresh;
function liveRunState() { return lastRuntimeState || lastDesiredState; }
function currentRoute() {
  // A linked candidate counts until its report opens it (or shows it is absent).
  return {project: projectId, campaign: activeCampaignId, tab: activeTab,
    candidate: routeCandidate || deepCandidate, table: routeTable};
}
async function followRoute(route) {
  if (route.project && route.project !== projectId) {
    if (!adminMode || !projectsList.some(item => item.project_id === route.project)) {
      routeNote('Project ' + route.project + ' not found');
      syncRoute(false);
      return;
    }
    pendingRoute = route;
    try {
      await loadProject(route.project, false);
    } catch (error) {
      status.textContent = error.message;
    }
    syncRoute(false);
    return;
  }
  if (route.campaign && route.campaign !== activeCampaignId) {
    if (!campaignsById.has(route.campaign)) {
      routeNote('Campaign ' + route.campaign + ' not found');
      syncRoute(false);
      return;
    }
    // Switch first, so the entry being restored is never rewritten with the old campaign.
    selectCampaign(route.campaign, false, route.candidate, route.table);
    if (route.tab) setActiveTab(route.tab, false);
    return;
  }
  if (route.tab && route.tab !== activeTab) setActiveTab(route.tab);
  if (route.candidate !== routeCandidate) showRouteCandidate(route.candidate);
  if (!sameTable(route.table, routeTable)) showRouteTable(route.table);
}
"""
    + _LIVE_FRAME_JS
    + _CONNECTION_JS
    + _ROUTE_JS
    + """

function projectBase() {
  return 'v1/projects/' + encodeURIComponent(projectId);
}
function campaignBase(campaignId) {
  return projectBase() + '/campaigns/' + encodeURIComponent(campaignId);
}
function openDialog(dlg) {
  if (!dlg) return;
  if (typeof dlg.showModal === 'function') {
    if (!dlg.open) dlg.showModal();
  } else {
    dlg.setAttribute('open', '');
  }
}
function closeDialog(dlg) {
  if (!dlg) return;
  if (typeof dlg.close === 'function' && dlg.open) dlg.close();
  else dlg.removeAttribute('open');
}
function closeWorkspace() { closeDialog(workspaceDrawer); }
function closeSettings() { closeDialog(settingsDrawer); }
if (workspaceOpen) {
  workspaceOpen.addEventListener('click', () => {
    closeSettings();
    renderWorkspaceLists();
    openDialog(workspaceDrawer);
  });
}
if (workspaceClose) workspaceClose.addEventListener('click', closeWorkspace);
if (workspaceDrawer) {
  workspaceDrawer.addEventListener('click', event => {
    if (event.target === workspaceDrawer) closeWorkspace();
  });
}
if (settingsOpen) {
  settingsOpen.addEventListener('click', () => {
    closeWorkspace();
    openDialog(settingsDrawer);
  });
}
if (settingsClose) settingsClose.addEventListener('click', closeSettings);
if (settingsDrawer) {
  settingsDrawer.addEventListener('click', event => {
    if (event.target === settingsDrawer) closeSettings();
  });
}

function fmtScore(val) {
  if (typeof val !== 'number' || !Number.isFinite(val)) return '';
  if (Math.abs(val) >= 1e-4 && Math.abs(val) < 1e6) {
    const s = val.toFixed(4);
    return s.replace(/0+$/, '').replace(/[.]$/, '');
  }
  return val.toPrecision(4);
}
function campaignStateOf(meta) {
  if (!meta) return 'idle';
  return (typeof meta.runtime_state === 'string' && meta.runtime_state)
    || (typeof meta.desired_state === 'string' && meta.desired_state)
    || 'idle';
}
function trialCountOf(cid, meta) {
  if (liveTrialsById.has(cid)) return liveTrialsById.get(cid);
  if (meta && meta.summary && typeof meta.summary.trials === 'number') return meta.summary.trials;
  return null;
}
function syncWorkspaceTrigger() {
  const meta = activeCampaignId ? campaignsById.get(activeCampaignId) || null : null;
  const st = campaignStateOf(meta);
  if (headerStateSq) {
    headerStateSq.dataset.state = st;
    headerStateSq.title = st;
  }
  if (workspaceProjLabel) {
    workspaceProjLabel.textContent = projectId ? projectId + ' / ' : '';
  }
  if (workspaceCampLabel) {
    workspaceCampLabel.textContent = activeCampaignId || 'No campaigns';
  }
  const trials = lastTrialCount ?? trialCountOf(activeCampaignId, meta);
  if (headerTrials) {
    if (typeof trials === 'number') {
      headerTrials.textContent = trials + 't';
      headerTrials.title = trials + (trials === 1 ? ' trial' : ' trials');
      headerTrials.hidden = false;
    } else {
      headerTrials.hidden = true;
    }
  }
  if (sessionScope) {
    sessionScope.textContent = openAccess
      ? 'Open access · no sign-in · ' + projectsList.length + ' projects'
      : adminMode
        ? 'Admin token · ' + projectsList.length + ' projects'
        : (projectId ? 'Project token · ' + projectId : '');
  }
}
function relativeAge(ts) {
  if (typeof ts !== 'number' || !Number.isFinite(ts)) return '';
  const secs = Math.max(0, Date.now() / 1000 - ts);
  if (secs < 60) return 'just now';
  const d = Math.floor(secs / 86400);
  const h = Math.floor(secs % 86400 / 3600);
  const m = Math.floor(secs % 3600 / 60);
  if (d) return d + 'd' + (h && d < 7 ? ' ' + h + 'h' : '') + ' ago';
  if (h) return h + 'h' + (m ? ' ' + m + 'm' : '') + ' ago';
  return m + 'm ago';
}
function switchProject(id) {
  if (!token || !adminMode || !id || id === projectId) return;
  pendingRoute = null;
  pushRoute({project: id, campaign: '', tab: activeTab, candidate: ''});
  loadProject(id, false).catch(error => { status.textContent = error.message; });
}
if (projectPicker) {
  projectPicker.addEventListener('change', () => switchProject(projectPicker.value));
}
function renderWorkspaceLists() {
  const needle = (workspaceFilter ? workspaceFilter.value : '').trim().toLowerCase();
  const projects = adminMode ? projectsList : (projectId ? [{project_id: projectId}] : []);
  if (projectPicker) {
    projectPicker.replaceChildren();
    for (const proj of projects) {
      projectPicker.add(new Option(proj.project_id, proj.project_id, false,
        proj.project_id === projectId));
    }
    projectPicker.disabled = !adminMode || projects.length < 2;
    if (projectSectionLabel) {
      projectSectionLabel.textContent = adminMode ? 'Project · ' + projects.length : 'Project';
    }
  }
  if (projectMatches) {
    projectMatches.replaceChildren();
    const hits = adminMode && needle
      ? projects.filter(p => p.project_id !== projectId &&
          p.project_id.toLowerCase().includes(needle))
      : [];
    for (const proj of hits) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'wb-proj-pill';
      btn.dataset.projectId = proj.project_id;
      btn.textContent = 'Open project ' + proj.project_id;
      btn.addEventListener('click', () => switchProject(proj.project_id));
      projectMatches.append(btn);
    }
    projectMatches.hidden = !hits.length;
  }
  if (campaignList) {
    campaignList.replaceChildren();
    let shown = 0;
    for (const cid of campaignOrder) {
      const meta = campaignsById.get(cid);
      if (!meta) continue;
      const st = campaignStateOf(meta);
      if (needle && !cid.toLowerCase().includes(needle) && !st.toLowerCase().includes(needle)) {
        continue;
      }
      shown++;
      const li = document.createElement('li');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'wb-camp-item';
      btn.dataset.campaignId = cid;
      if (cid === activeCampaignId) btn.setAttribute('aria-current', 'true');

      const sq = document.createElement('span');
      sq.className = 'wb-state-sq';
      sq.dataset.state = st;
      sq.title = st;

      const name = document.createElement('span');
      name.className = 'wb-camp-name';
      name.textContent = cid;

      const sub = document.createElement('span');
      sub.className = 'wb-camp-meta';
      const stSpan = document.createElement('span');
      stSpan.textContent = st;
      sub.append(stSpan);

      const trials = trialCountOf(cid, meta);
      const maxTrials = meta.request && typeof meta.request.max_trials === 'number'
        ? meta.request.max_trials : null;
      if (typeof trials === 'number') {
        const tSpan = document.createElement('span');
        tSpan.textContent = trials + (trials === 1 ? ' trial' : ' trials');
        sub.append(tSpan);
      } else if (typeof maxTrials === 'number') {
        const tSpan = document.createElement('span');
        tSpan.textContent = 'max ' + maxTrials + ' trials';
        sub.append(tSpan);
      }
      const best = meta.summary
        ? (typeof meta.summary.confirmed_score === 'number'
            ? meta.summary.confirmed_score : meta.summary.selected_score)
        : null;
      const scoreText = fmtScore(best);
      if (scoreText) {
        const sSpan = document.createElement('span');
        sSpan.className = 'wb-camp-score';
        sSpan.textContent = 'best ' + scoreText;
        sub.append(sSpan);
      }
      const age = relativeAge(meta.updated_at);
      if (age) {
        const aSpan = document.createElement('span');
        aSpan.className = 'wb-camp-age';
        aSpan.textContent = 'updated ' + age;
        aSpan.title = new Date(meta.updated_at * 1000).toLocaleString();
        sub.append(aSpan);
      }
      btn.append(sq, name, sub);
      btn.addEventListener('click', () => {
        if (cid === activeCampaignId) { closeWorkspace(); return; }
        selectCampaign(cid);
        closeWorkspace();
      });
      li.append(btn);
      campaignList.append(li);
    }
    if (campaignCount) {
      campaignCount.textContent = needle
        ? shown + ' / ' + campaignOrder.length
        : String(campaignOrder.length);
    }
    if (!shown) {
      const empty = document.createElement('li');
      const msg = document.createElement('p');
      msg.className = 'wb-panel-sub';
      msg.style.padding = '10px 4px';
      msg.textContent = needle ? 'No matching campaigns.' : 'No campaigns in this project.';
      empty.append(msg);
      campaignList.append(empty);
    }
  }
}
if (workspaceFilter) workspaceFilter.addEventListener('input', renderWorkspaceLists);
// Keep relative "updated" labels current while the sidebar is open.
setInterval(() => { if (workspaceDrawer && workspaceDrawer.open) renderWorkspaceLists(); }, 60000);

function selectCampaign(cid, push = true, candidate = '', table = null) {
  activeCampaignId = cid || '';
  submitStatus.textContent = '';
  window.dispatchEvent(new Event('swarm-context-change'));
  syncWorkspaceTrigger();
  renderWorkspaceLists();
  if (activeCampaignId) showCampaign(candidate, table);
  if (push) syncRoute(true);
}

window.addEventListener('message', async event => {
  const owner = frameFor(event.source);
  if (owner && event.data?.type === 'swarm-copy' &&
      Number.isInteger(event.data.id) && typeof event.data.text === 'string') {
    const ok = await shellCopyText(event.data.text);
    if (owner.isConnected && owner.contentWindow) {
      owner.contentWindow.postMessage({type: 'swarm-copy-result', id: event.data.id, ok}, '*');
    }
    return;
  }
  if (frame && event.source === frame.contentWindow && token && projectId && activeCampaignId &&
      event.data?.type === 'swarm-focus' && typeof event.data.id === 'string' &&
      event.data.id.length <= 200) {
    focusCandidate = event.data.id;
    activeTab = 'lineage';
    await showView();
    return;
  }
  if (!owner || !token || !projectId || !activeCampaignId ||
      event.data?.type !== 'swarm-trials-request') return;
  const request = event.data;
  if (!Number.isInteger(request.id) || typeof request.q !== 'string' || request.q.length > 200 ||
      (request.cursor !== null && typeof request.cursor !== 'string')) return;
  const current = generation;
  const query = new URLSearchParams({limit: '100', q: request.q});
  if (request.cursor) query.set('cursor', request.cursor);
  try {
    const path = campaignBase(activeCampaignId) + '/trials?' + query;
    const page = await read(path);
    if (owner.isConnected && current === generation) {
      owner.contentWindow.postMessage({type: 'swarm-trials-page', id: request.id, page}, '*');
    }
  } catch (error) {
    if (owner.isConnected && current === generation) {
      owner.contentWindow.postMessage({type: 'swarm-trials-page', id: request.id,
        error: error.message}, '*');
    }
  }
});

moreCampaignsBtn.addEventListener('click', async event => {
  if (!campaignCursor || !token || !projectId) return;
  event.target.disabled = true;
  const current = generation;
  try {
    const query = new URLSearchParams({limit: '100', order: 'newest', cursor: campaignCursor});
    const page = await read(projectBase() + '/campaigns?' + query);
    if (current !== generation) return;
    for (const item of page.items || []) {
      if (!campaignsById.has(item.campaign_id)) campaignOrder.push(item.campaign_id);
      campaignsById.set(item.campaign_id, item);
    }
    campaignCursor = page.next_cursor || null;
    event.target.hidden = !campaignCursor;
    renderWorkspaceLists();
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
  if (lastRuntimeState) parts.push(lastRuntimeState);
  if (lastEventKind) parts.push(lastEventKind);
  if (lastUpdated) parts.push(lastUpdated);
  return parts.join(' · ') || 'Live service';
}
function setActiveTab(tab, notifyFrame = true) {
  activeTab = tab;
  savePrefs({tab});
  syncRoute(false);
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
setActiveTab(activeTab, false);
window.addEventListener('message', event => {
  // A preloading report announces its server default tab; only the visible one is the reader's.
  if (frame && event.source === frame.contentWindow && !frame.dataset.preload &&
      event.data?.type === 'swarm-tab-active') {
    setActiveTab(event.data.tab, false);
  }
});
if (auditBtn) {
  auditBtn.addEventListener('click', () => {
    closeSettings();
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage({type: 'swarm-audit'}, '*');
    }
  });
}
function openSubmit() { closeSettings(); openDialog(submitDialog); }
function closeSubmit() { closeDialog(submitDialog); }
if (submitOpen) submitOpen.addEventListener('click', openSubmit);
if (submitClose) submitClose.addEventListener('click', closeSubmit);
if (submitDialog) {
  submitDialog.addEventListener('click', event => {
    if (event.target === submitDialog) closeSubmit();
  });
}

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}
function startPolling(delay = POLL_MS) {
  stopPolling();
  if (!autoRefresh.checked || !token || !projectId || !activeCampaignId || document.hidden) return;
  pollTimer = setTimeout(() => {
    pollTimer = null;
    pollOnce();
  }, delay);
}
async function read(path, asText = false) {
  const response = await fetch(new URL(path, base), {
    headers: authHeaders(), cache: 'no-store',
  });
  if (!response.ok) {
    let detail = 'Request failed (' + response.status + ')';
    try {
      const text = await response.text();
      const data = text ? JSON.parse(text) : null;
      if (data && typeof data.detail === 'string') detail = data.detail;
    } catch {}
    throw requestError(response, detail);
  }
  return asText ? response.text() : response.json();
}
async function postJson(path, body = null) {
  const headers = authHeaders();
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
// Status lives in Settings; mirror it in the main area while no report is visible.
const frameNote = document.querySelector('#frame-note');
function syncFrameNote() {
  frameNote.textContent = status.textContent;
  frameNote.hidden = !frame.hidden || headerBar.hidden;
}
new MutationObserver(syncFrameNote).observe(status, {
  childList: true, characterData: true, subtree: true,
});
// Swap in a fresh blank frame: navigating the old one to blank in place would add a
// joint-history entry, so Back would first un-blank the frame instead of going back.
function clearView() {
  if (pendingFrame && pendingFrame !== frame) pendingFrame.remove();
  pendingFrame = null;
  const blank = frame.cloneNode(false);
  for (const name of ['srcdoc', 'style', 'data-preload', 'aria-hidden', 'tabindex']) {
    blank.removeAttribute(name);
  }
  blank.hidden = true;
  frame.replaceWith(blank);
  frame = blank;
  syncFrameNote();
}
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
  const canCancel = Boolean(desired) && !['completed', 'cancelled', 'published'].includes(desired);
  if (startBtn) { startBtn.hidden = !canStart; startBtn.disabled = actionBusy; }
  if (pauseBtn) { pauseBtn.hidden = !canPause; pauseBtn.disabled = actionBusy; }
  if (resumeBtn) { resumeBtn.hidden = !canResume; resumeBtn.disabled = actionBusy; }
  if (cancelBtn) { cancelBtn.hidden = !canCancel; cancelBtn.disabled = actionBusy; }
  if (controlsWrap) controlsWrap.hidden = !(canStart || canPause || canResume || canCancel);
  if (submitOpen) {
    submitOpen.disabled = desired === 'cancelled' || desired === 'published';
  }
  syncWorkspaceTrigger();
  postRunState();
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
  const hide = cohorts.options.length < 2;
  cohorts.hidden = hide;
  if (cohortWrap) cohortWrap.hidden = hide;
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
async function showCampaign(candidate = '', table = null) {
  const current = ++generation;
  stopPolling();
  clearView();
  cohorts.replaceChildren();
  cohorts.hidden = true;
  if (cohortWrap) cohortWrap.hidden = true;
  focusCandidate = null;
  // A linked candidate is focused in the capture and opened once the report is shown.
  routeCandidate = '';
  deepCandidate = candidate;
  routeTable = readTableRoute(table);
  if (candidate) focusCandidate = candidate;
  lastRevision = null;
  lastTrialCount = null;
  lastLifecycleEventId = 0;
  lastCampaignEventId = 0;
  lastEventKind = '';
  livePill.hidden = true;
  if (!activeCampaignId) return;
  syncCampaignMeta(campaignsById.get(activeCampaignId) || null);
  status.textContent = 'Loading campaign…';
  try {
    const cid = activeCampaignId;
    const [meta, snapshot, events] = await Promise.all([
      read(campaignBase(cid)),
      read(campaignBase(cid) + '/snapshot'),
      read(campaignBase(cid) + '/events?limit=20'),
    ]);
    if (current !== generation) return;
    campaignsById.set(cid, meta);
    liveTrialsById.set(cid, snapshot.meter.trials);
    syncCampaignMeta(meta);
    absorbEvents(events);
    syncCohorts(snapshot);
    renderWorkspaceLists();
    const shown = await showView(current);
    if (current !== generation) return;
    // An unrendered snapshot stays unrecorded, so the next poll renders it.
    if (shown) {
      lastRevision = snapshot.campaign_revision ?? null;
      lastTrialCount = snapshot.meter.trials;
      syncWorkspaceTrigger();
      status.textContent = statusText();
      markOnline();
    }
    startPolling();
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  }
}
// Live polls rethrow so the poller owns offline and access handling; the view stays put.
async function showView(current = ++generation, live = false) {
  if (!live) status.textContent = 'Loading campaign…';
  try {
    const params = new URLSearchParams();
    if (activeTab) params.set('tab', activeTab);
    if (cohorts.value) params.set('cohort', cohorts.value);
    if (focusCandidate) params.set('focus', focusCandidate);
    const query = params.toString() ? '?' + params : '';
    const path = campaignBase(activeCampaignId) + '/report' + query;
    const html = await read(path, true);
    if (current !== generation) return false;
    const swapped = await swapFrame(html, current, live);
    if (!swapped || current !== generation) return false;
    lastUpdated = timeLabel();
    status.textContent = statusText();
    return swapped;
  } catch (error) {
    if (live) throw error;
    if (current === generation) status.textContent = error.message;
    return false;
  }
}
async function pollOnce(force = false) {
  if (polling || (!force && !autoRefresh.checked) || !token || !projectId ||
      !activeCampaignId || document.hidden) {
    return;
  }
  polling = true;
  stopPolling();
  const current = generation;
  const campaignId = activeCampaignId;
  let next = POLL_MS;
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
    if (current !== generation || activeCampaignId !== campaignId) return;
    campaignsById.set(campaignId, meta);
    absorbEvents(events);
    const nextRevision = snapshot.campaign_revision ?? null;
    const nextTrialCount = snapshot.meter.trials;
    liveTrialsById.set(campaignId, nextTrialCount);
    syncCampaignMeta(meta);
    // Record the snapshot only once its view renders, so a failed render is retried.
    if (force || nextRevision !== lastRevision || nextTrialCount !== lastTrialCount) {
      const added = lastTrialCount === null ? 0 : nextTrialCount - lastTrialCount;
      syncCohorts(snapshot);
      renderWorkspaceLists();
      if (!await showView(current, true)) return;
      showFreshness(added);
    }
    lastRevision = nextRevision;
    lastTrialCount = nextTrialCount;
    syncWorkspaceTrigger();
    lastUpdated = timeLabel();
    status.textContent = statusText();
    markOnline();
  } catch (error) {
    if (current !== generation) return;
    if (authError(error)) {
      next = null;
      markAuth(error);
      status.textContent = error.message;
    } else if (transientError(error)) {
      next = markOffline();
      status.textContent = 'Offline · ' + error.message;
    } else {
      status.textContent = error.message;
    }
  } finally {
    polling = false;
    if (current === generation && next !== null) startPolling(next);
  }
}
async function runLifecycleAction(action) {
  if (actionBusy || !token || !projectId || !activeCampaignId) return;
  const campaignId = activeCampaignId;
  if (action === 'cancel' &&
      !window.confirm('Cancel campaign ' + campaignId + '? This stops execution permanently.')) {
    return;
  }
  actionBusy = true;
  syncCampaignMeta(campaignsById.get(campaignId) || null);
  status.textContent = 'Applying ' + action + '…';
  try {
    const updated = await postJson(campaignBase(campaignId) + '/' + action);
    if (activeCampaignId === campaignId) {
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
    if (activeCampaignId) syncCampaignMeta(campaignsById.get(activeCampaignId) || null);
  }
}
if (startBtn) startBtn.addEventListener('click', () => runLifecycleAction('start'));
if (pauseBtn) pauseBtn.addEventListener('click', () => runLifecycleAction('pause'));
if (resumeBtn) resumeBtn.addEventListener('click', () => runLifecycleAction('resume'));
if (cancelBtn) cancelBtn.addEventListener('click', () => runLifecycleAction('cancel'));

async function loadProject(nextProject, fromLogin = false) {
  const current = ++generation;
  // A pending link chooses the campaign, tab and candidate; otherwise the newest opens.
  const wanted = pendingRoute || parseRoute('');
  pendingRoute = null;
  stopPolling();
  closeSubmit();
  projectId = nextProject;
  activeCampaignId = '';
  window.dispatchEvent(new Event('swarm-context-change'));
  clearView();
  campaignsById.clear();
  liveTrialsById.clear();
  campaignOrder = [];
  cohorts.replaceChildren();
  cohorts.hidden = true;
  if (cohortWrap) cohortWrap.hidden = true;
  moreCampaignsBtn.hidden = true;
  if (workspaceFilter) workspaceFilter.value = '';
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
    campaignOrder.push(item.campaign_id);
  }
  campaignCursor = page.next_cursor || null;
  moreCampaignsBtn.hidden = !campaignCursor;
  if (wanted.campaign && !campaignsById.has(wanted.campaign)) {
    try {
      const meta = await read(campaignBase(wanted.campaign));
      if (current !== generation) return false;
      campaignsById.set(wanted.campaign, meta);
      campaignOrder.push(wanted.campaign);
    } catch {
      if (current !== generation) return false;
      routeNote('Campaign ' + wanted.campaign + ' not found · showing newest');
    }
  }
  if (!campaignOrder.length) {
    if (!adminMode && fromLogin) {
      token = '';
      projectId = '';
      loginStatus.textContent = 'No campaigns in project ' + nextProject + '.';
      status.textContent = 'No campaigns in project.';
      return false;
    }
    loginWrap.hidden = true;
    headerBar.hidden = false;
    mobileDock.hidden = false;
    autoWrap.hidden = true;
    submitOpen.hidden = true;
    disconnectBtn.hidden = openAccess;
    syncWorkspaceTrigger();
    renderWorkspaceLists();
    status.textContent = 'No campaigns in project ' + nextProject + '.';
    return true;
  }
  const linked = campaignsById.has(wanted.campaign);
  activeCampaignId = linked ? wanted.campaign : campaignOrder[0];
  if (wanted.tab) setActiveTab(wanted.tab, false);
  loginWrap.hidden = true;
  headerBar.hidden = false;
  mobileDock.hidden = false;
  autoWrap.hidden = false;
  submitOpen.hidden = false;
  disconnectBtn.hidden = openAccess;
  syncWorkspaceTrigger();
  renderWorkspaceLists();
  await showCampaign(linked ? wanted.candidate : '', linked ? wanted.table : null);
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
  projectsList = [];
  loginStatus.textContent = 'Connecting…';
  try {
    if (adminMode) {
      const payload = await read('v1/projects');
      if (current !== generation) return;
      projectsList = payload.projects || [];
      if (!projectsList.length) {
        token = '';
        adminMode = false;
        loginStatus.textContent = 'No projects configured on this service.';
        return;
      }
      await loadProject(linkedProject(), true);
    } else {
      const wanted = pendingRoute || parseRoute('');
      if (wanted.project && wanted.project !== nextProject) {
        pendingRoute = {...wanted, project: '', campaign: '', candidate: ''};
      }
      await loadProject(nextProject, true);
    }
    if (token && !headerBar.hidden) {
      routeReady = true;
      syncRoute(false);
    }
  } catch (error) {
    if (current === generation || !headerBar || headerBar.hidden) {
      token = '';
      projectId = '';
      activeCampaignId = '';
      adminMode = false;
      projectsList = [];
      campaignsById.clear();
      campaignOrder = [];
      loginStatus.textContent = error.message;
      status.textContent = error.message;
    }
  }
});
submitForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (!token || !projectId || !activeCampaignId) {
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
    const receipt = await postJson(campaignBase(activeCampaignId) + '/candidates', payload);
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
cohorts.addEventListener('change', () => { closeSettings(); showView(); });
document.querySelector('#refresh').addEventListener('click', () => {
  closeSettings();
  // A visible report refreshes in place; it is never blanked for a manual refresh.
  if (!frame.hidden && frame.hasAttribute('srcdoc')) pollOnce(true);
  else showCampaign();
});
autoRefresh.addEventListener('change', () => {
  savePrefs({autoRefresh: autoRefresh.checked});
  if (autoRefresh.checked) {
    startPolling();
    pollOnce();
  } else {
    stopPolling();
    if (failures) {
      stopConnTicker();
      setConn('offline', 'Offline — refresh to retry');
    }
    if (token && projectId && activeCampaignId) status.textContent = statusText();
  }
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopPolling();
  } else if (autoRefresh.checked && token && projectId && activeCampaignId) {
    startPolling();
    pollOnce();
  }
});
disconnectBtn.addEventListener('click', () => {
  ++generation;
  stopPolling();
  closeSubmit();
  closeWorkspace();
  closeSettings();
  // Signing in again returns to the linked place; the URL never held the credential.
  routeReady = false;
  pendingRoute = parseRoute(location.hash);
  token = '';
  projectId = '';
  activeCampaignId = '';
  adminMode = false;
  projectsList = [];
  projectInput.value = '';
  tokenInput.value = '';
  campaignsById.clear();
  liveTrialsById.clear();
  campaignOrder = [];
  lastRevision = null;
  lastTrialCount = null;
  lastRuntimeState = '';
  lastDesiredState = '';
  lastLifecycleEventId = 0;
  lastCampaignEventId = 0;
  lastEventKind = '';
  lastUpdated = '';
  focusCandidate = null;
  resetConn();
  autoRefresh.checked = readPrefs().autoRefresh ?? true;
  autoWrap.hidden = true;
  submitOpen.hidden = true;
  submitOpen.disabled = false;
  syncCampaignMeta(null);
  candId.value = '';
  candParams.value = '';
  candDiff.value = '';
  submitStatus.textContent = '';
  clearView();
  cohorts.replaceChildren();
  cohorts.hidden = true;
  if (cohortWrap) cohortWrap.hidden = true;
  moreCampaignsBtn.hidden = true;
  if (workspaceFilter) workspaceFilter.value = '';
  renderWorkspaceLists();
  headerBar.hidden = true;
  mobileDock.hidden = true;
  loginWrap.hidden = false;
  disconnectBtn.hidden = true;
  window.dispatchEvent(new Event('swarm-context-change'));
  loginStatus.textContent = 'Disconnected. Enter a project ID and bearer token to connect.';
  status.textContent = 'Disconnected';
  projectInput.focus();
});
// The linked project when it exists, else the first; a missing one says so.
function linkedProject() {
  const wanted = pendingRoute || parseRoute('');
  if (projectsList.some(item => item.project_id === wanted.project)) return wanted.project;
  if (wanted.project) {
    routeNote('Project ' + wanted.project + ' not found · showing ' + projectsList[0].project_id);
    pendingRoute = {...wanted, project: '', campaign: '', candidate: ''};
  }
  return projectsList[0].project_id;
}
// Open access: skip the form and load every project as the admin view would.
async function connectOpen() {
  const current = ++generation;
  token = 'open-access';
  adminMode = true;
  loginWrap.hidden = true;
  status.textContent = 'Loading projects…';
  try {
    const payload = await read('v1/projects');
    if (current !== generation) return;
    projectsList = payload.projects || [];
    if (!projectsList.length) {
      loginWrap.hidden = false;
      loginStatus.textContent = 'No projects configured on this service.';
      return;
    }
    await loadProject(linkedProject(), false);
    if (current === generation || !headerBar.hidden) {
      routeReady = true;
      syncRoute(false);
    }
  } catch (error) {
    if (current !== generation) return;
    loginWrap.hidden = false;
    loginStatus.textContent = error.message;
  }
}
if (openAccess) connectOpen();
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
