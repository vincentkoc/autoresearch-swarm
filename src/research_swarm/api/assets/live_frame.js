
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
