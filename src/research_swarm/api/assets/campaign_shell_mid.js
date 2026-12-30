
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
