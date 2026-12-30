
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
