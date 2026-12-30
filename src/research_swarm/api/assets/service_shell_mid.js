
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
