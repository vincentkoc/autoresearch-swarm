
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
