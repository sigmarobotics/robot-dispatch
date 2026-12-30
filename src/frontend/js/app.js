import { api } from './api.js';
import { ws } from './ws.js';
import { $, $$, esc } from './util.js';
import { operations } from './operations.js';
import { settings } from './settings.js';

// ── Operator tab navigation ──────────────────────────────────────
const PANES = { dispatch: '#pane-dispatch', runs: '#pane-runs', history: '#pane-history' };

function switchTab(tab) {
  $$('#ops-nav .nav__tab').forEach((b) => b.classList.toggle('is-active', b.dataset.tab === tab));
  Object.entries(PANES).forEach(([name, sel]) => { $(sel).hidden = name !== tab; });
  operations.show(tab);
}

function showGroup(group) {
  const inSettings = group === 'settings';
  $('#view-ops').hidden = inSettings;
  $('#view-settings').hidden = !inSettings;
  $('#ops-nav').hidden = inSettings;
  $('#settings-nav').hidden = !inSettings;
  $('#ops-right').hidden = inSettings;
  $('#settings-right').hidden = !inSettings;
  $('#brand-app').textContent = inSettings ? 'SETTINGS · 設定' : 'ROBOT DISPATCH · 任務派遣';
  if (inSettings) settings.show();
}
window.App = { showGroup, switchTab };

// ── Robot status strip ───────────────────────────────────────────
async function refreshRobots() {
  let robots = [];
  try { robots = await api.listRobots(); } catch { /* offline */ }
  $('#robots-strip').innerHTML = robots.map((r) => {
    // 執行中 outranks liveness: a robot on a route may be in a WiFi dead
    // zone (expected) — the zombie reconciler surfaces real deaths.
    const busy = !!r.active_run_id;
    const offline = r.online === false;  // null/undefined = not probed yet
    let cls = 'rchip', label = '待命';
    if (busy) { cls = 'rchip rchip--busy'; label = '執行中'; }
    else if (offline || !r.enabled) { label = offline ? '離線' : '停用'; }
    else { cls = 'rchip rchip--idle'; }
    return `<span class="${cls}"><span class="rchip__dot"></span>${esc(r.name)} ${label}</span>`;
  }).join('');
  operations.setRobots(robots);
  settings.setRobots(robots);
}

// ── Boot ─────────────────────────────────────────────────────────
function init() {
  $$('#ops-nav .nav__tab').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));
  $('#settings-toggle').addEventListener('click', () => showGroup('settings'));
  $('#back-to-ops').addEventListener('click', () => showGroup('ops'));

  operations.init();
  settings.init();

  // Keep the robot strip live on route lifecycle events.
  ['route:offline_started', 'route:offline_report', 'route:cancelled', 'route:queued']
    .forEach((ev) => ws.on(ev, refreshRobots));

  refreshRobots();
  setInterval(refreshRobots, 5000);
  ws.connect();
  switchTab('dispatch');
}

init();
