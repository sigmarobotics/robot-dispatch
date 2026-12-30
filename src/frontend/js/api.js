const BASE = '/api';

async function request(method, path, body = null) {
  const opts = { method, headers: { 'Content-Type': 'application/json' } };
  if (body) opts.body = JSON.stringify(body);
  const resp = await fetch(BASE + path, opts);
  const text = await resp.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!resp.ok) {
    const detail = (data && data.detail) || data || resp.statusText;
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return data;
}

export const api = {
  // System
  health: () => request('GET', '/health'),
  systemInfo: () => request('GET', '/system/info'),

  // Robots
  listRobots: () => request('GET', '/robots'),
  createRobot: (data) => request('POST', '/robots', data),
  updateRobot: (id, data) => request('PUT', `/robots/${id}`, data),
  deleteRobot: (id) => request('DELETE', `/robots/${id}`),
  pingRobot: (id) => request('POST', `/robots/${id}/ping`),
  getLocations: (id) => request('GET', `/robots/${id}/locations`),
  getShelves: (id) => request('GET', `/robots/${id}/shelves`),
  getShortcuts: (id) => request('GET', `/robots/${id}/shortcuts`),
  testPlayground: (id) => request('POST', `/robots/${id}/test-playground`),

  // Route templates
  listTemplates: () => request('GET', '/routes/templates'),
  createTemplate: (data) => request('POST', '/routes/templates', data),
  updateTemplate: (id, data) => request('PUT', `/routes/templates/${id}`, data),
  deleteTemplate: (id) => request('DELETE', `/routes/templates/${id}`),

  // Dispatch / runs
  dispatch: (data) => request('POST', '/routes/dispatch', data),
  cancelRun: (runId) => request('POST', `/routes/runs/${runId}/cancel`),
  listRuns: () => request('GET', '/routes/runs'),
  getRun: (runId) => request('GET', `/routes/runs/${runId}`),
  history: (page = 1, perPage = 20) =>
    request('GET', `/routes/history?page=${page}&per_page=${perPage}`),
  dispatcherStatus: () => request('GET', '/routes/dispatcher/status'),

  // Buttons + bindings
  listButtons: () => request('GET', '/buttons'),
  updateButton: (id, data) => request('PUT', `/buttons/${id}`, data),
  deleteButton: (id) => request('DELETE', `/buttons/${id}`),
  startPairing: () => request('POST', '/buttons/pair'),
  stopPairing: () => request('POST', '/buttons/pair/stop'),
  getBindings: (buttonId) => request('GET', `/bindings/${buttonId}`),
  updateBindings: (buttonId, data) => request('PUT', `/bindings/${buttonId}`, data),
  getLogs: (page = 1) => request('GET', `/logs?page=${page}`),

  // Settings
  getNotify: () => request('GET', '/settings/notify'),
  updateNotify: (data) => request('PUT', '/settings/notify', data),
  testNotify: () => request('POST', '/settings/notify/test'),
  getPiUrl: () => request('GET', '/settings/pi-url'),
  updatePiUrl: (data) => request('PUT', '/settings/pi-url', data),
  getGrpcAddress: () => request('GET', '/settings/grpc-address'),
  updateGrpcAddress: (data) => request('PUT', '/settings/grpc-address', data),
  getOfflineRouteSettings: () => request('GET', '/settings/offline-route'),
  updateOfflineRouteSettings: (data) => request('PUT', '/settings/offline-route', data),
  getIngest: () => request('GET', '/settings/ingest'),
  updateIngest: (data) => request('PUT', '/settings/ingest', data),

  // WiFi / network
  wifiStatus: () => request('GET', '/wifi/status'),
  wifiScan: () => request('POST', '/wifi/scan'),
  wifiConnect: (data) => request('POST', '/wifi/connect', data),
  wifiConnections: () => request('GET', '/wifi/connections'),
  wifiAutoconnect: (name, enabled) => request('POST', '/wifi/autoconnect', { name, enabled }),
  wifiDeleteConnection: (name) => request('POST', '/wifi/connection/delete', { name }),
  hotspotStart: () => request('POST', '/wifi/hotspot/start'),
  hotspotStop: () => request('POST', '/wifi/hotspot/stop'),
  ipconfigGet: (iface) => request('GET', `/wifi/ipconfig?interface=${iface}`),
  ipconfigSet: (data) => request('POST', '/wifi/ipconfig', data),

  // Snapshots (power-loss resilience): target = 'app' | 'z2m'
  snapshotStatus: () => request('GET', '/snapshot/status'),
  snapshotTake: (target = '') => request('POST', `/snapshot/take${target ? `?target=${target}` : ''}`),
  snapshotDownloadUrl: (target = 'app') => `${BASE}/snapshot/download?target=${target}`,

  // Sound library (pre-generated WAVs; the Pi never synthesizes)
  listSounds: () => request('GET', '/sounds'),
  soundAudioUrl: (name) => `${BASE}/sounds/${encodeURIComponent(name)}/audio`,
  getSystemSounds: () => request('GET', '/settings/system-sounds'),
  updateSystemSounds: (data) => request('PUT', '/settings/system-sounds', data),
};
