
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
