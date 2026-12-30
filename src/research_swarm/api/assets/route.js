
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
