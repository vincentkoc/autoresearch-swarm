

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
      const budget = meta.budget || meta.request;
      const maxTrials = budget && budget.max_trials;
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

(() => {
  const dialog = document.querySelector('#evidence-dialog');
  const content = document.querySelector('#evidence-content');
  const note = document.querySelector('#evidence-status');
  const query = document.querySelector('#evidence-query');
  const more = document.querySelector('#evidence-more');
  let epoch = 0;
  let owner = null;
  let continuation = null;
  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function makeCopyButton(getText, label = 'Copy') {
    const btn = el('button', label, 'wb-copy-btn');
    btn.type = 'button';
    btn.title = 'Copy to clipboard';
    btn.addEventListener('click', event => {
      event.preventDefault();
      event.stopPropagation();
      const raw = typeof getText === 'function' ? getText() : String(getText || '');
      if (!raw) return;
      shellCopyText(raw).then(ok => {
        if (!ok) return;
        btn.dataset.copied = 'true';
        btn.textContent = 'Copied';
        clearTimeout(btn._t);
        btn._t = setTimeout(() => {
          delete btn.dataset.copied;
          btn.textContent = label;
        }, 1400);
      });
    });
    return btn;
  }
  function textBlock(label, text, open = false, cls = 'op-log') {
    const details = el('details');
    details.open = open;
    const sum = el('summary');
    sum.append(el('span', label, 'ev-summary-title'), makeCopyButton(() => text));
    details.append(sum, el('pre', text, cls));
    return details;
  }
  function jsonBlock(label, value, open = false) {
    const formatted = JSON.stringify(value, null, 2);
    return textBlock(label, formatted, open, 'op-log');
  }
  function start(clear = true) {
    const n = ++epoch;
    owner = {project: projectId, campaign: activeCampaignId};
    continuation = null;
    more.hidden = true;
    if (clear) content.replaceChildren();
    note.textContent = 'Loading…';
    document.querySelector('#evidence-context').textContent =
      owner.project + ' / ' + owner.campaign;
    return n;
  }
  function current(n) {
    return epoch === n && owner && owner.project === projectId &&
      owner.campaign === activeCampaignId && dialog.open;
  }
  function path() { return campaignBase(owner.campaign); }
  async function guarded(n, fn) {
    try { await fn(); }
    catch (error) {
      if (current(n)) { note.textContent = error.message; more.disabled = false; }
    }
  }
  function pageMore(n, fn) {
    if (!current(n)) return;
    continuation = fn;
    more.hidden = !fn;
    more.disabled = false;
  }
  function show() {
    if (!token || !projectId || !activeCampaignId) return false;
    closeSettings();
    if (!dialog.open) dialog.showModal();
    return true;
  }
  async function candidate(identifier) {
    if (!show()) return;
    const n = start();
    query.value = identifier;
    await guarded(n, async () => {
      const data = await read(path() + '/candidate?' +
        new URLSearchParams({identifier}));
      if (!current(n)) return;
      const diffText = data?.candidate?.diff;
      if (typeof diffText === 'string' && diffText.trim()) {
        content.append(textBlock('Unified diff', diffText, true, 'wb-diff'));
      }
      content.append(jsonBlock('Full candidate payload', data, !diffText));
      const related = el('button', 'Show matching trials & attempts', 'op-button');
      related.type = 'button';
      related.addEventListener('click', () => trials());
      content.append(related);
      note.textContent = 'Exact stored candidate. See matching trials for execution receipts.';
    });
  }
  async function attempts(trialId, cursor = null, n = start()) {
    await guarded(n, async () => {
      const params = new URLSearchParams({limit: '25'});
      if (cursor) params.set('cursor', cursor);
      const data = await read(path() + '/trials/' + encodeURIComponent(trialId) +
        '/evidence?' + params);
      if (!current(n)) return;
      if (!cursor) {
        const diffText = data?.candidate?.diff;
        if (typeof diffText === 'string' && diffText.trim()) {
          content.append(textBlock('Unified diff', diffText, true, 'wb-diff'));
        }
        content.append(jsonBlock('Trial', data.trial),
          jsonBlock('Full candidate (diff, parameters, recorded provenance)', data.candidate));
      }
      for (const attempt of data.attempts || []) {
        content.append(jsonBlock('Attempt ' + (attempt.attempt_id || attempt.id || '') +
          ' · ' + (attempt.observation?.status || attempt.status || attempt.state || 'active'),
          attempt, true));
      }
      note.textContent = 'Trial ' + trialId + ' · ' + data.total + ' stored attempts';
      pageMore(n, data.next_cursor ? () => attempts(trialId, data.next_cursor, n) : null);
    });
  }
  async function trials(cursor = null, n = start(), filter = query.value.trim()) {
    await guarded(n, async () => {
      const params = new URLSearchParams({limit: '25', q: filter});
      if (cursor) params.set('cursor', cursor);
      const data = await read(path() + '/trials?' + params);
      if (!current(n)) return;
      for (const trial of data.trials || []) {
        const card = el('section', undefined, 'op-panel');
        const id = trial.trial_id;
        const c = trial.candidate || {};
        card.append(el('h3', trial.candidate_alias || c.candidate_id || id));
        card.append(el('p', id + ' · ' + (trial.status || 'unknown'), 'op-meta'));
        const inspect = el('button', 'Inspect all attempts & full result', 'op-button');
        inspect.type = 'button';
        inspect.addEventListener('click', () => attempts(id));
        card.append(inspect, jsonBlock('Full trial row', trial));
        content.append(card);
      }
      note.textContent = data.total + ' matching trials · records loaded in pages of 25';
      pageMore(n, data.next_cursor ? () => trials(data.next_cursor, n, filter) : null);
    });
  }
  async function events(after = 0, campaignAfter = 0, n = start()) {
    await guarded(n, async () => {
      const data = await read(path() + '/events?' +
        new URLSearchParams({limit: '25', after: String(after),
          campaign_after: String(campaignAfter)}));
      if (!current(n)) return;
      const life = data.lifecycle || {};
      const camp = data.campaign || {};
      for (const [label, stream] of [['Service lifecycle', life], ['Campaign', camp]]) {
        for (const item of stream.items || []) {
          content.append(jsonBlock(label + ' · ' + (item.kind || 'event') +
            ' · ' + item.id, item));
        }
      }
      note.textContent = 'Stored lifecycle and campaign events; expand a row for its full payload.';
      const nextLife = life.next_after ?? life.next_cursor;
      const nextCamp = camp.next_after ?? camp.next_cursor;
      pageMore(n, nextLife != null || nextCamp != null
        ? () => events(nextLife ?? (life.items?.at(-1)?.id ?? after),
            nextCamp ?? (camp.items?.at(-1)?.id ?? campaignAfter), n) : null);
    });
  }
  async function summary() {
    const n = start();
    await guarded(n, async () => {
      for (const [label, suffix] of [['Campaign & provenance', ''],
          ['Recorded result', '/result'], ['Snapshot', '/snapshot'],
          ['Budget & usage', '/budget'], ['Artifact inventory', '/artifacts']]) {
        const data = await read(path() + suffix);
        if (!current(n)) return;
        content.append(jsonBlock(label, data));
      }
      note.textContent = 'Stored run evidence. Preview omissions are disclosed in the snapshot.';
    });
  }
  function close() {
    ++epoch;
    owner = null;
    continuation = null;
    content.replaceChildren();
    query.value = '';
    if (dialog.open) dialog.close();
  }
  document.querySelector('#evidence-open')?.addEventListener('click', () => {
    if (show()) { query.value = ''; trials(); }
  });
  document.querySelector('#evidence-close').addEventListener('click', close);
  document.querySelector('#evidence-trials').addEventListener('click', () => trials());
  document.querySelector('#evidence-events').addEventListener('click', () => events());
  document.querySelector('#evidence-summary').addEventListener('click', () => summary());
  document.querySelector('#evidence-search').addEventListener('click', () => trials());
  query.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); trials(); }
  });
  more.addEventListener('click', () => {
    if (!continuation) return;
    more.disabled = true;
    continuation();
  });
  dialog.addEventListener('cancel', close);
  dialog.addEventListener('click', event => { if (event.target === dialog) close(); });
  window.addEventListener('swarm-context-change', close);
  disconnectBtn.addEventListener('click', close);
  window.addEventListener('message', event => {
    if (event.source !== frame?.contentWindow) return;
    if (event.data?.type === 'swarm-evidence' &&
        typeof event.data.candidate_id === 'string' && event.data.candidate_id &&
        event.data.candidate_id.length <= 200) {
      candidate(event.data.candidate_id);
    } else if (event.data?.type === 'swarm-trial-evidence' &&
        typeof event.data.trial_id === 'string' && event.data.trial_id &&
        event.data.trial_id.length <= 200) {
      if (show()) attempts(event.data.trial_id);
    }
  });
})();
