import { api } from './api.js';
import { ws } from './ws.js';
import { $, $$, esc, mmddhhmm, toast } from './util.js';

const TABS = [
  ['templates', '路線'], ['robots', '機器人'], ['buttons', '按鈕'],
  ['sounds', '語音'], ['notify', '通知'], ['network', '網路'], ['system', '系統'],
];

// Binding actions — full set.
// extras: param selects rendered after the robot select.
const ACTION_DEFS = [
  ['dispatch_route', '派遣路線', { robot: false, extras: ['template'] }],
  ['cancel_active', '取消執行中', { robot: false, extras: ['cancel_robot'] }],
  ['return_home', '回充電座', { robot: true, extras: [] }],
  ['reset_shelf', '重置貨架位置', { robot: true, extras: ['shelf'] }],
  ['play_sound', '播放音檔', { robot: true, extras: ['sound'] }],
  ['move_to_location', '移動到位置', { robot: true, extras: ['location'] }],
  ['move_shelf', '搬貨架', { robot: true, extras: ['shelf', 'location'] }],
  ['return_shelf', '還貨架', { robot: true, extras: ['shelf_opt'] }],
  ['dock_shelf', '對接貨架', { robot: true, extras: [] }],
  ['undock_shelf', '放下貨架', { robot: true, extras: [] }],
  ['start_shortcut', '執行捷徑', { robot: true, extras: ['shortcut'] }],
];
const ACTION_MAP = Object.fromEntries(ACTION_DEFS.map(([id, label, def]) => [id, { label, ...def }]));

// 快照卡：reason 顯示字串／已提醒過的還原時刻（epoch 秒，同一次還原只提醒一次）。
const SNAP_REASON = {
  startup: '開機首次', devices_changed: '裝置清單變動',
  data_changed: '資料變動', manual: '手動', periodic: '定期',
};
const SNAP_SEEN_KEY = 'sigma.z2mRestoreSeen';

/** epoch 秒 → "MM-DD HH:MM"（本地時區）。 */
function epochLocal(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

const blankTemplate = () => ({
  id: null, name: '', route_type: 'shelf', shelf_name: '',
  stops: [], default_timeout: 120, loop_laps: 1, pinned_robot_id: null,
});

export const settings = {
  robots: [],
  templates: [],
  tab: 'templates',
  tpl: blankTemplate(),
  pickerLocations: [],
  pickerShelves: [],
  pickerRobot: null,
  selButton: null,
  buttons: [],
  sounds: [],
  pairLeft: 0,
  _pairTimer: null,
  _bindDraft: null,
  _robotPickers: {},
  snapshot: null,
  _snapAlerted: false,

  init() {
    const nav = $('#settings-nav');
    nav.innerHTML = TABS.map(([id, label], i) =>
      `<button class="nav__tab ${i === 0 ? 'is-active' : ''}" data-stab="${id}">${label}</button>`).join('');
    $$('#settings-nav .nav__tab').forEach((b) =>
      b.addEventListener('click', () => this.switchTab(b.dataset.stab)));

    // Live button events.
    ws.on('pair_started', (d) => this._startPairCountdown(d.timeout || 120));
    ws.on('pair_stopped', () => this._stopPairCountdown());
    ws.on('device_paired', () => { if (this.tab === 'buttons') this.renderButtons(); });
    ws.on('button:activity', () => { if (this.tab === 'buttons') this.renderButtons(); });
  },

  setRobots(robots) { this.robots = robots || []; },

  show() { this.switchTab(this.tab); },

  switchTab(tab) {
    this.tab = tab;
    $$('#settings-nav .nav__tab').forEach((b) => b.classList.toggle('is-active', b.dataset.stab === tab));
    TABS.forEach(([id]) => { $(`#pane-${id}`).hidden = id !== tab; });
    ({
      templates: () => this.renderTemplates(),
      robots: () => this.renderRobots(),
      buttons: () => this.renderButtons(),
      sounds: () => this.renderSounds(),
      notify: () => this.renderNotify(),
      network: () => this.renderNetwork(),
      system: () => this.renderSystem(),
    })[tab]();
  },

  // ══ 路線 (templates) ═══════════════════════════════════════════
  async renderTemplates() {
    try { this.templates = await api.listTemplates(); } catch { this.templates = []; }
    try { this.sounds = await api.listSounds(); } catch { this.sounds = []; }
    const pane = $('#pane-templates');
    const t = this.tpl;
    const chips = this.templates.map((tp) =>
      `<button class="chip ${t.id === tp.id ? 'info' : 'mute'}" data-edit="${esc(tp.id)}">${esc(tp.name)}</button>`).join('');
    const robotOpts = ['<option value="">自動輪派</option>']
      .concat(this.robots.map((r) => `<option value="${esc(r.id)}" ${t.pinned_robot_id === r.id ? 'selected' : ''}>${esc(r.name)}</option>`)).join('');
    const shelfOpts = ['<option value="">—</option>']
      .concat(this.pickerShelves.map((s) => `<option value="${esc(s.name)}" ${t.shelf_name === s.name ? 'selected' : ''}>${esc(s.name)}</option>`)).join('');

    pane.innerHTML = `
      <div class="pane__bar">
        <span class="label">路線範本 · TEMPLATES</span>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          ${chips}
          <button class="chip line" data-edit="__new__">＋ 新增</button>
        </div>
      </div>
      <div class="set-cols">
        <div class="set-col" style="width:400px;flex-shrink:0">
          <div class="card">
            <div class="card-title">${t.id ? '編輯路線' : '新增路線'}${t.name ? ' · ' + esc(t.name) : ''}</div>
            <div class="field"><span class="field__label">名稱 · NAME</span>
              <input type="text" id="t-name" value="${esc(t.name)}" placeholder="路線名稱"></div>
            <div class="field"><span class="field__label">型態 · TYPE</span>
              <div class="seg" id="t-type">
                <button class="seg__opt ${t.route_type === 'shelf' ? 'is-active' : ''}" data-type="shelf">棚車</button>
                <button class="seg__opt ${t.route_type === 'location' ? 'is-active' : ''}" data-type="location">地點</button>
              </div></div>
            <div class="field" id="t-shelf-field" ${t.route_type === 'shelf' ? '' : 'hidden'}>
              <span class="field__label">棚車 · SHELF</span>
              <select id="t-shelf">${shelfOpts}</select></div>
            <div class="field"><span class="field__label">圈數 · LAPS</span>
              <div class="stepper">
                <button id="t-lap-dec">−</button><span class="stepper__val" id="t-lap-val">${t.loop_laps === 0 ? '∞' : t.loop_laps}</span>
                <button id="t-lap-inc">+</button><button id="t-lap-inf" class="${t.loop_laps === 0 ? 'is-active' : ''}">∞</button>
              </div></div>
            <div class="field"><span class="field__label">預設等候 · TIMEOUT（秒）</span>
              <input type="text" id="t-timeout" value="${esc(t.default_timeout)}"></div>
            <div class="field"><span class="field__label">指定機器人 · ROBOT</span>
              <select id="t-robot">${robotOpts}</select></div>
          </div>
          <div style="display:flex;gap:12px">
            <button class="btn btn--block" id="t-save">儲存路線</button>
            ${t.id ? '<button class="btn btn--danger" id="t-del" style="width:120px">刪除</button>' : ''}
          </div>
        </div>
        <div class="set-col" style="flex:1">
          <div class="card">
            <div style="display:flex;align-items:baseline;justify-content:space-between">
              <div class="card-title">站點順序</div><span class="meta">${t.stops.length} 站</span>
            </div>
            <div id="t-stops" style="display:flex;flex-direction:column;gap:8px"></div>
            <div class="note">每站可選到站語音；「系統預設」＝播「語音」分頁的到站設定（未設定則不播）。</div>
            <hr class="hair">
            <div style="display:flex;align-items:baseline;justify-content:space-between">
              <span class="label">從機器人地點加入${this.pickerRobot ? ' · ' + esc(this.pickerRobot) : ''}</span>
              <span class="meta">點擊加入站點</span>
            </div>
            <div class="locgrid" id="t-locs"></div>
            <div class="note">地點清單來自機器人地圖；離線執行不需連線，但編輯路線時需可連線。</div>
          </div>
        </div>
      </div>`;

    this._loadPicker();
    this._renderTplStops();
    this._renderTplLocs();

    pane.querySelectorAll('[data-edit]').forEach((b) => b.addEventListener('click', () => {
      const id = b.dataset.edit;
      if (id === '__new__') this.tpl = blankTemplate();
      else {
        const tp = this.templates.find((x) => x.id === id);
        this.tpl = { ...blankTemplate(), ...tp, stops: (tp.stops || []).map((s) => ({ ...s })) };
      }
      this.renderTemplates();
    }));
    $('#t-name').addEventListener('input', (e) => { this.tpl.name = e.target.value; });
    $('#t-timeout').addEventListener('input', (e) => { this.tpl.default_timeout = parseInt(e.target.value) || 120; });
    $('#t-shelf') && $('#t-shelf').addEventListener('change', (e) => { this.tpl.shelf_name = e.target.value; });
    $('#t-robot').addEventListener('change', (e) => { this.tpl.pinned_robot_id = e.target.value || null; });
    $$('#t-type .seg__opt').forEach((b) => b.addEventListener('click', () => {
      this.tpl.route_type = b.dataset.type; this.renderTemplates();
    }));
    $('#t-lap-dec').addEventListener('click', () => { this.tpl.loop_laps = Math.max(1, (this.tpl.loop_laps || 1) - 1); this.renderTemplates(); });
    $('#t-lap-inc').addEventListener('click', () => { this.tpl.loop_laps = (this.tpl.loop_laps || 0) + 1; this.renderTemplates(); });
    $('#t-lap-inf').addEventListener('click', () => { this.tpl.loop_laps = this.tpl.loop_laps === 0 ? 1 : 0; this.renderTemplates(); });
    $('#t-save').addEventListener('click', () => this._saveTemplate());
    $('#t-del') && $('#t-del').addEventListener('click', () => this._deleteTemplate());
  },

  async _loadPicker() {
    const rid = this.tpl.pinned_robot_id || (this.robots.find((r) => r.enabled) || {}).id;
    if (!rid || rid === this.pickerRobot) { this._renderTplLocs(); return; }
    this.pickerRobot = rid;
    try {
      const [loc, shv] = await Promise.all([api.getLocations(rid), api.getShelves(rid)]);
      this.pickerLocations = (loc && loc.ok) ? loc.locations : [];
      this.pickerShelves = (shv && shv.ok) ? shv.shelves : [];
    } catch { this.pickerLocations = []; this.pickerShelves = []; }
    if (this.tab === 'templates') this.renderTemplates();
  },

  _soundOptions(selected, emptyLabel = '不播語音') {
    return [`<option value="">${emptyLabel}</option>`]
      .concat(this.sounds.map((s) =>
        `<option value="${esc(s.name)}" ${selected === s.name ? 'selected' : ''}>${esc(s.label || s.name)}</option>`))
      .join('');
  },

  _renderTplStops() {
    const wrap = $('#t-stops');
    if (!wrap) return;
    // Each stop is one row; columns are easy to extend (name / 到站語音 / 試撥 / 等候 / 移除).
    wrap.innerHTML = this.tpl.stops.length ? this.tpl.stops.map((s, i) => `
      <div class="stopitem">
        <span class="stopitem__idx">${String(i + 1).padStart(2, '0')}</span>
        <span class="stopitem__name">${esc(s.name)}</span>
        <select class="stopitem__snd" data-snd="${i}">${this._soundOptions(s.sound || '', '系統預設')}</select>
        <button class="chip line" data-play="${i}">試撥</button>
        <button class="chip mute" data-to="${i}">${s.timeout_sec ? '等候 ' + s.timeout_sec + ' 秒' : '預設'}</button>
        <button class="stopitem__rm" data-rm="${i}">✕</button>
      </div>`).join('') : '<div class="order-empty">尚未加入站點</div>';
    wrap.querySelectorAll('[data-snd]').forEach((sel) => sel.addEventListener('change', () => {
      this.tpl.stops[+sel.dataset.snd].sound = sel.value || undefined;
    }));
    wrap.querySelectorAll('[data-play]').forEach((b) =>
      b.addEventListener('click', () => this._playPreview(+b.dataset.play)));
    wrap.querySelectorAll('[data-rm]').forEach((b) => b.addEventListener('click', () => {
      this.tpl.stops.splice(+b.dataset.rm, 1); this._renderTplStops(); this._renderTplLocs();
    }));
    wrap.querySelectorAll('[data-to]').forEach((b) => b.addEventListener('click', () => {
      const i = +b.dataset.to;
      const v = window.prompt('此站等候秒數（留空＝使用預設）', this.tpl.stops[i].timeout_sec || '');
      if (v === null) return;
      const n = parseInt(v);
      this.tpl.stops[i].timeout_sec = Number.isFinite(n) && n > 0 ? n : undefined;
      this._renderTplStops();
    }));
  },

  async _playPreview(i) {
    let name = this.tpl.stops[i].sound;
    if (!name) {
      // 系統預設 — resolve the system-wide arrival sound
      try { name = (await api.getSystemSounds()).arrival; } catch { /* */ }
    }
    if (!name) return toast('系統「到站」語音未設定（到「語音」分頁設定）', true);
    this._playSoundFile(name);
  },

  _playSoundFile(name) {
    const audio = new Audio(api.soundAudioUrl(name));
    audio.play().catch((e) => toast('試撥失敗：' + e.message, true));
  },

  _renderTplLocs() {
    const wrap = $('#t-locs');
    if (!wrap) return;
    if (!this.pickerLocations.length) {
      wrap.innerHTML = '<div class="order-empty">無可用點位（機器人離線或無地點）</div>';
      return;
    }
    const used = new Set(this.tpl.stops.map((s) => s.name));
    wrap.innerHTML = this.pickerLocations.map((l) =>
      `<button class="locchip ${used.has(l.name) ? 'used' : ''}" data-loc="${esc(l.name)}">${esc(l.name)}</button>`).join('');
    wrap.querySelectorAll('[data-loc]').forEach((b) => b.addEventListener('click', () => {
      this.tpl.stops.push({ name: b.dataset.loc }); this._renderTplStops(); this._renderTplLocs();
    }));
  },

  async _saveTemplate() {
    const t = this.tpl;
    if (!t.name.trim()) return toast('請輸入名稱', true);
    if (!t.stops.length) return toast('請至少加入一個站點', true);
    if (t.route_type === 'shelf' && !t.shelf_name) return toast('棚車路線需選擇棚車', true);
    const body = {
      name: t.name.trim(), route_type: t.route_type,
      shelf_name: t.route_type === 'shelf' ? t.shelf_name : null,
      stops: t.stops.map((s) => {
        const o = { name: s.name };
        if (s.timeout_sec) o.timeout_sec = s.timeout_sec;
        if (s.sound) o.sound = s.sound;
        return o;
      }),
      default_timeout: t.default_timeout, loop_laps: t.loop_laps,
      pinned_robot_id: t.pinned_robot_id || null,
    };
    try {
      if (t.id) await api.updateTemplate(t.id, body);
      else await api.createTemplate(body);
      toast('已儲存路線');
      this.tpl = blankTemplate();
      this.renderTemplates();
    } catch (e) { toast('儲存失敗：' + e.message, true); }
  },

  async _deleteTemplate() {
    if (!this.tpl.id || !window.confirm('確定刪除此路線？')) return;
    try { await api.deleteTemplate(this.tpl.id); toast('已刪除'); this.tpl = blankTemplate(); this.renderTemplates(); }
    catch (e) { toast('刪除失敗：' + e.message, true); }
  },

  // ══ 機器人 (robots) ════════════════════════════════════════════
  async renderRobots() {
    let robots = [];
    try { robots = await api.listRobots(); } catch { /* */ }
    this.robots = robots;

    const rows = robots.map((r) => `
      <div class="robotrow">
        <div class="robotrow__name">${esc(r.name)}</div>
        <div class="robotrow__ip">${esc(r.ip)}</div>
        <div class="chip mute" data-pingchip="${esc(r.id)}">Ping —</div>
        <div class="chip mute" data-pgchip="${esc(r.id)}">Playground —</div>
        <div class="robotrow__spacer"></div>
        <button class="btn btn--ghost btn--sm" data-ping="${esc(r.id)}">Ping</button>
        <button class="btn btn--ghost btn--sm" data-pg="${esc(r.id)}">Playground 檢查</button>
        <button class="btn btn--ghost btn--sm" data-edit="${esc(r.id)}">編輯</button>
      </div>`).join('') || '<div class="empty">尚無機器人</div>';

    $('#pane-robots').innerHTML = `
      <div class="pane__bar"><span class="label">機器人 · ROBOTS</span></div>
      <div class="card" style="padding:0;overflow:hidden">${rows}</div>
      <div class="set-cols" style="margin-top:16px">
        <div class="card" style="flex:1">
          <div class="card-title">新增機器人</div>
          <div style="display:flex;gap:12px;align-items:flex-end">
            <div class="field" style="width:150px;margin:0"><span class="field__label">名稱</span>
              <input type="text" id="r-name" placeholder="K3"></div>
            <div class="field" style="flex:1;margin:0"><span class="field__label">IP 位址</span>
              <input type="text" id="r-ip" class="mono" placeholder="192.168.1.x"></div>
            <button class="btn" id="r-add" style="width:120px">新增</button>
          </div>
        </div>
        <div class="card" style="flex:1.4">
          <div class="card-title">Playground 前置需求</div>
          <div class="note">機器人 App 開啟「カチャカ API 有効化」並重開機後 JupyterLab（http://機器人IP:26501，密碼 kachaka）即可用，無需佈金鑰；Playground 需安裝 kachaka_api ≥3.17。</div>
        </div>
      </div>`;

    $('#r-add').addEventListener('click', async () => {
      const name = $('#r-name').value.trim(), ip = $('#r-ip').value.trim();
      if (!name || !ip) return toast('請輸入名稱與 IP', true);
      try { await api.createRobot({ name, ip }); toast('已新增'); this.renderRobots(); }
      catch (e) { toast('新增失敗：' + e.message, true); }
    });
    $$('#pane-robots [data-ping]').forEach((b) => b.addEventListener('click', async () => {
      const chip = $(`[data-pingchip="${b.dataset.ping}"]`); chip.textContent = 'Ping …';
      try {
        const r = await api.pingRobot(b.dataset.ping);
        if (r.ok) { chip.className = 'chip ok'; chip.textContent = 'Ping OK · ' + (r.serial || ''); }
        else { chip.className = 'chip ng'; chip.textContent = 'Ping 失敗'; }
      } catch { chip.className = 'chip ng'; chip.textContent = 'Ping 失敗'; }
    }));
    $$('#pane-robots [data-pg]').forEach((b) => b.addEventListener('click', async () => {
      const chip = $(`[data-pgchip="${b.dataset.pg}"]`); chip.textContent = 'Playground …';
      try {
        const r = await api.testPlayground(b.dataset.pg);
        if (r.ok) { chip.className = 'chip ok'; chip.textContent = `Playground ✓ kachaka_api ${r.kachaka_api}`; }
        else if (r.jupyter) { chip.className = 'chip ng'; chip.textContent = 'kachaka_api 未安裝'; }
        else { chip.className = 'chip ng'; chip.textContent = `Playground ✗ ${r.error || '連線失敗'}`; }
      } catch (e) { chip.className = 'chip ng'; chip.textContent = `Playground ✗ ${e.message}`; }
    }));
    $$('#pane-robots [data-edit]').forEach((b) => b.addEventListener('click', async () => {
      const r = robots.find((x) => x.id === b.dataset.edit);
      const ip = window.prompt(`修改 ${r.name} 的 IP（清空並確定＝刪除機器人）`, r.ip);
      if (ip === null) return;
      try {
        if (ip.trim() === '') { await api.deleteRobot(r.id); toast('已刪除'); }
        else { await api.updateRobot(r.id, { name: r.name, ip: ip.trim() }); toast('已更新'); }
        this.renderRobots();
      } catch (e) { toast('操作失敗：' + e.message, true); }
    }));
  },

  // ══ 按鈕 (buttons) ═════════════════════════════════════════════
  async renderButtons() {
    try { this.buttons = await api.listButtons(); } catch { this.buttons = []; }
    try { this.templates = await api.listTemplates(); } catch { /* */ }
    try { this.snapshot = await api.snapshotStatus(); } catch { this.snapshot = null; }
    if (this.selButton == null && this.buttons.length) this.selButton = this.buttons[0].id;

    const battChip = (b) => b.battery == null ? '' : `<div class="chip ${b.battery < 20 ? 'warn' : 'mute'}">${b.battery}%</div>`;
    const list = this.buttons.map((b) => `
      <div class="btnrow ${this.selButton === b.id ? 'is-selected' : ''}" data-btn="${b.id}">
        <div class="btnrow__main">
          <div class="btnrow__name">${esc(b.name || '未命名按鈕')}</div>
          <div class="btnrow__addr">${esc(b.ieee_addr)}</div>
        </div>
        ${battChip(b)}
        <div class="chip mute">${b.last_seen ? esc(mmddhhmm(b.last_seen)) : '—'}</div>
      </div>`).join('') || '<div class="empty">尚無已配對按鈕</div>';

    const pairing = this.pairLeft > 0 ? `
      <div class="card pairing-card">
        <div>
          <div class="pairing-card__title">配對中 · 請長按按鈕 5 秒</div>
          <div class="pairing-card__sub" id="pair-left">剩餘 ${this.pairLeft} 秒</div>
        </div>
        <button class="btn btn--ghost btn--sm" id="b-pairstop" style="border-color:var(--navy);color:var(--navy)">停止</button>
      </div>` : '';

    $('#pane-buttons').innerHTML = `
      <div class="pane__bar"><span class="label">按鈕與綁定 · BUTTONS</span></div>
      <div class="set-cols">
        <div class="set-col" style="width:470px;flex-shrink:0">
          <div class="card" style="padding:0;overflow:hidden">
            <div style="padding:16px 16px 10px;display:flex;align-items:baseline;justify-content:space-between">
              <div class="card-title">已配對按鈕</div><span class="meta">${this.buttons.length} 顆</span>
            </div>
            ${list}
          </div>
          <button class="btn btn--block" id="b-pair">配對新按鈕</button>
          ${pairing}
          ${this._z2mSnapshotCard()}
        </div>
        <div class="set-col" style="flex:1" id="bind-col"></div>
      </div>`;

    $$('#pane-buttons [data-btn]').forEach((el) => el.addEventListener('click', () => {
      this.selButton = +el.dataset.btn; this.renderButtons();
    }));
    $('#b-pair').addEventListener('click', async () => {
      try { await api.startPairing(); toast('配對開啟 120 秒'); } catch (e) { toast('配對失敗：' + e.message, true); }
    });
    $('#b-pairstop') && $('#b-pairstop').addEventListener('click', async () => {
      try { await api.stopPairing(); } catch { /* */ } this._stopPairCountdown();
    });
    this._snapshotAlerts();
    await this._renderBindings();
  },

  async _robotPicker(robotId) {
    // Per-robot locations/shelves/shortcuts for binding param selects (cached).
    if (!robotId) return { locations: [], shelves: [], shortcuts: [] };
    if (this._robotPickers[robotId]) return this._robotPickers[robotId];
    let locations = [], shelves = [], shortcuts = [];
    try {
      const [loc, shv, sc] = await Promise.all([
        api.getLocations(robotId), api.getShelves(robotId), api.getShortcuts(robotId)]);
      if (loc && loc.ok) locations = loc.locations;
      if (shv && shv.ok) shelves = shv.shelves;
      if (sc && sc.ok) shortcuts = sc.shortcuts;
    } catch { /* robot offline — selects stay empty */ }
    this._robotPickers[robotId] = { locations, shelves, shortcuts };
    return this._robotPickers[robotId];
  },

  async _renderBindings() {
    const col = $('#bind-col');
    if (this.selButton == null) { col.innerHTML = '<div class="card"><div class="empty">請先選擇或配對按鈕</div></div>'; return; }
    const btn = this.buttons.find((b) => b.id === this.selButton);
    if (!this.sounds.length) { try { this.sounds = await api.listSounds(); } catch { /* */ } }
    if (!this._bindDraft || this._bindDraft.buttonId !== this.selButton) {
      let binds = { single: null, double: null, long: null };
      try { const r = await api.getBindings(this.selButton); binds = r.bindings; } catch { /* */ }
      this._bindDraft = { buttonId: this.selButton };
      for (const t of ['single', 'double', 'long']) {
        const b = binds[t];
        this._bindDraft[t] = b ? { action: b.action, params: { ...(b.params || {}) } } : { action: '', params: {} };
      }
    }
    const d = this._bindDraft;

    const actionOpts = (sel) => ['<option value="">未綁定</option>']
      .concat(ACTION_DEFS.map(([id, label]) =>
        `<option value="${id}" ${sel === id ? 'selected' : ''}>${label}</option>`)).join('');

    // Pre-fetch pickers for every trigger that needs one, then render rows.
    const pickers = {};
    for (const t of ['single', 'double', 'long']) {
      const def = ACTION_MAP[d[t].action];
      if (def && def.robot && d[t].params.robot_id) {
        pickers[t] = await this._robotPicker(d[t].params.robot_id);
      }
    }

    const opt = (items, sel, empty, key = 'name') => [`<option value="">${empty}</option>`]
      .concat((items || []).map((x) => {
        const v = key === 'id' ? x.id : x.name;
        return `<option value="${esc(v)}" ${sel === v ? 'selected' : ''}>${esc(x.name)}</option>`;
      })).join('');

    const paramSelects = (t) => {
      const b = d[t];
      const def = ACTION_MAP[b.action];
      if (!def) return '';
      const p = b.params;
      const parts = [];
      if (def.robot) {
        parts.push(`<select data-bp="${t}:robot_id">${opt(this.robots.map((r) => ({ name: r.id })), p.robot_id || '', '選擇機器人…')}</select>`);
      }
      const pk = pickers[t] || { locations: [], shelves: [], shortcuts: [] };
      for (const extra of def.extras) {
        if (extra === 'template') {
          parts.push(`<select data-bp="${t}:template_id">${opt(this.templates.map((x) => ({ name: x.name, id: x.id })), p.template_id || '', '選擇路線…', 'id')}</select>`);
        } else if (extra === 'cancel_robot') {
          parts.push(`<select data-bp="${t}:robot_id">${opt(this.robots.map((r) => ({ name: r.id })), p.robot_id || '', '所有機器人')}</select>`);
        } else if (extra === 'shelf' || extra === 'shelf_opt') {
          parts.push(`<select data-bp="${t}:shelf">${opt(pk.shelves, p.shelf || '', extra === 'shelf_opt' ? '目前貨架' : '選擇貨架…')}</select>`);
        } else if (extra === 'location') {
          parts.push(`<select data-bp="${t}:location">${opt(pk.locations, p.location || '', '選擇地點…')}</select>`);
        } else if (extra === 'shortcut') {
          parts.push(`<select data-bp="${t}:shortcut_id">${opt(pk.shortcuts, p.shortcut_id || '', '選擇捷徑…', 'id')}</select>`);
        } else if (extra === 'sound') {
          parts.push(`<select data-bp="${t}:sound">${this._soundOptions(p.sound || '', '選擇音檔…')}</select>`);
        }
      }
      return parts.join('');
    };

    const row = (t, label) => `
      <div class="bindrow bindrow--multi"><span class="field__label" style="font-size:13px">${label}</span>
        <select data-bind="${t}">${actionOpts(d[t].action)}</select>
        <div class="bindrow__params">${paramSelects(t)}</div>
      </div>`;

    col.innerHTML = `
      <div class="card" style="flex:1">
        <div class="card-title">綁定 · ${esc(btn ? (btn.name || '未命名按鈕') : '')}</div>
        ${row('single', '單擊')}${row('double', '雙擊')}${row('long', '長按')}
        <div class="note">派遣／取消經排程器；其餘為一次性動作（指令送達機器人即返回，由機器人自主完成）。「播放音檔」的音檔來源＝「語音」分頁。</div>
        <div style="display:flex;gap:12px;margin-top:auto">
          <button class="btn btn--block" id="b-savebind">儲存綁定</button>
          <button class="btn btn--ghost" id="b-rename" style="width:100px">改名</button>
          <button class="btn btn--danger" id="b-delbtn" style="width:140px">刪除按鈕</button>
        </div>
      </div>`;

    col.querySelectorAll('[data-bind]').forEach((s) => s.addEventListener('change', () => {
      const t = s.dataset.bind;
      d[t] = { action: s.value, params: {} };
      this._renderBindings();
    }));
    col.querySelectorAll('[data-bp]').forEach((s) => s.addEventListener('change', () => {
      const [t, key] = s.dataset.bp.split(':');
      d[t].params[key] = s.value || undefined;
      if (key === 'robot_id') this._renderBindings(); // reload per-robot pickers
    }));
    $('#b-savebind').addEventListener('click', () => this._saveBindings());
    $('#b-rename').addEventListener('click', async () => {
      const name = window.prompt('按鈕名稱', btn ? (btn.name || '') : '');
      if (name === null || !name.trim()) return;
      try { await api.updateButton(this.selButton, { name: name.trim() }); toast('已改名'); this.renderButtons(); }
      catch (e) { toast('改名失敗：' + e.message, true); }
    });
    $('#b-delbtn').addEventListener('click', async () => {
      if (!window.confirm('確定刪除此按鈕？')) return;
      try { await api.deleteButton(this.selButton); toast('已刪除'); this.selButton = null; this._bindDraft = null; this.renderButtons(); }
      catch (e) { toast('刪除失敗：' + e.message, true); }
    });
  },

  async _saveBindings() {
    const body = {};
    for (const t of ['single', 'double', 'long']) {
      const b = this._bindDraft[t];
      if (!b.action) { body[t] = null; continue; }
      const params = {};
      for (const [k, v] of Object.entries(b.params)) if (v) params[k] = v;
      body[t] = { action: b.action, params, enabled: true };
    }
    try { await api.updateBindings(this.selButton, body); toast('已儲存綁定'); }
    catch (e) { toast('儲存失敗：' + e.message, true); }
  },

  _startPairCountdown(seconds) {
    this.pairLeft = seconds;
    if (this.tab === 'buttons') this.renderButtons();
    clearInterval(this._pairTimer);
    this._pairTimer = setInterval(() => {
      this.pairLeft -= 1;
      if (this.pairLeft <= 0) { this._stopPairCountdown(); return; }
      const el = $('#pair-left'); if (el) el.textContent = `剩餘 ${this.pairLeft} 秒`;
    }, 1000);
  },

  _stopPairCountdown() {
    clearInterval(this._pairTimer); this.pairLeft = 0;
    if (this.tab === 'buttons') this.renderButtons();
  },

  // ── z2m 設定快照（斷電韌性）────────────────────────────────
  _z2mSnapshotCard() {
    const s = this.snapshot && this.snapshot.z2m;
    if (!s) return '';
    if (!s.enabled) {
      return `<div class="card">
        <div class="card-title">Zigbee 快照</div>
        <div class="note">此環境未掛載 z2m 資料夾，快照未啟用。</div>
      </div>`;
    }
    const snap = s.last_snapshot;
    const rest = s.last_restore;
    const err = s.last_error;
    return `<div class="card"${err ? ' style="background:var(--ng-bg);border-color:var(--brand-red)"' : ''}>
      <div class="card-title">Zigbee 快照</div>
      <div class="kv"><span class="k">最近快照</span><span class="v">${
        snap ? `${epochLocal(snap.ts)}　${esc(SNAP_REASON[snap.reason] || snap.reason || '')}` : '尚未產生'}</span></div>
      <div class="kv"><span class="k">保留代數</span><span class="v">${s.generations} 代</span></div>
      <div class="kv"><span class="k">上次開機還原</span><span class="v">${
        rest ? `${epochLocal(rest.ts)}　${esc(rest.gen || '')}` : '無紀錄'}</span></div>
      ${err ? `<div class="note-red">快照失敗：${esc(err)}</div>` : ''}
      <div class="note">設定與裝置清單每次變動都會存一代；z2m 容器下次啟動自動蓋回最新一代，斷電不會賠掉整個 Zigbee 網路。</div>
    </div>`;
  },

  /** 進頁時提醒一次：剛還原過，或快照正在失敗。 */
  _snapshotAlerts() {
    const s = this.snapshot && this.snapshot.z2m;
    if (!s || !s.enabled || this._snapAlerted) return;
    this._snapAlerted = true;
    if (s.last_error) toast('Zigbee 快照失敗：' + s.last_error, true);
    const ts = s.last_restore && s.last_restore.ts;
    if (!ts || Number(localStorage.getItem(SNAP_SEEN_KEY) || 0) >= ts) return;
    localStorage.setItem(SNAP_SEEN_KEY, String(ts));
    toast(`已從快照還原 Zigbee 設定（${epochLocal(ts)}）`);
  },

  // ══ 語音 (sounds) ══════════════════════════════════════════════
  async renderSounds() {
    try { this.sounds = await api.listSounds(); } catch { this.sounds = []; }
    let sys = { arrival: null, departure: null, timeout: null, completed: null };
    try { sys = await api.getSystemSounds(); } catch { /* */ }

    const fmtLangs = (langs) => (langs || [])
      .map((l) => ({ zh: '中', vi: '越', th: '泰', en: '英' }[l] || l)).join('·');
    const rows = this.sounds.map((s) => `
      <div class="srow">
        <div class="srow__label">${esc(s.label || s.name)}</div>
        <div class="srow__name">${esc(s.name)}</div>
        ${s.langs && s.langs.length ? `<div class="chip mute">${esc(fmtLangs(s.langs))}</div>` : ''}
        ${s.seconds ? `<div class="chip mute">${esc(s.seconds)}s</div>` : ''}
        <button class="chip line" data-sndplay="${esc(s.name)}">試撥</button>
      </div>`).join('') || '<div class="empty">音檔庫是空的 — 請以 robot-voice 管線生成後部署至 Pi 的 data/sounds/</div>';

    const sysField = (key, label) => `
      <div class="field"><span class="field__label">${label}</span>
        <div style="display:flex;gap:10px">
          <select data-sys="${key}" style="flex:1">${this._soundOptions(sys[key] || '')}</select>
          <button class="chip line" data-sysplay="${key}" style="flex-shrink:0">試撥</button>
        </div></div>`;

    $('#pane-sounds').innerHTML = `
      <div class="pane__bar"><span class="label">語音 · SOUNDS</span></div>
      <div class="set-cols">
        <div class="set-col" style="flex:1.3">
          <div class="card" style="padding:0;overflow:hidden">
            <div style="padding:16px 16px 10px;display:flex;align-items:baseline;justify-content:space-between">
              <div class="card-title">音檔庫</div><span class="meta">${this.sounds.length} 個音檔 · data/sounds/</span>
            </div>
            ${rows}
          </div>
        </div>
        <div class="set-col" style="width:400px;flex-shrink:0">
          <div class="card">
            <div class="card-title">系統語音</div>
            <div class="note">隨每次派遣自動部署至機器人；設為「不播」即靜音。</div>
            ${sysField('departure', '出發時 · DEPARTURE')}
            ${sysField('arrival', '到站（每站可覆蓋） · ARRIVAL')}
            ${sysField('timeout', '等候逾時 · TIMEOUT')}
            ${sysField('completed', '全部完成／返航 · COMPLETED')}
            <div class="note">「到站」為預設值——路線編輯器逐站另選音檔即覆蓋；按鈕觸發的「播放音檔」在「按鈕」分頁綁定。</div>
            <button class="btn btn--block" id="snd-save">儲存系統語音</button>
          </div>
        </div>
      </div>`;

    $$('#pane-sounds [data-sndplay]').forEach((b) =>
      b.addEventListener('click', () => this._playSoundFile(b.dataset.sndplay)));
    $$('#pane-sounds [data-sysplay]').forEach((b) => b.addEventListener('click', () => {
      const name = $(`#pane-sounds [data-sys="${b.dataset.sysplay}"]`).value;
      if (!name) return toast('未選擇音檔', true);
      this._playSoundFile(name);
    }));
    $('#snd-save').addEventListener('click', async () => {
      const body = {};
      $$('#pane-sounds [data-sys]').forEach((s) => { body[s.dataset.sys] = s.value || null; });
      try { await api.updateSystemSounds(body); toast('已儲存系統語音'); }
      catch (e) { toast('儲存失敗：' + e.message, true); }
    });
  },

  // ══ 通知 (notify) ══════════════════════════════════════════════
  async renderNotify() {
    let cfg = { bot_token: '', chat_id: '', enabled: false };
    try { cfg = await api.getNotify(); } catch { /* */ }
    $('#pane-notify').innerHTML = `
      <div class="pane__bar"><span class="label">通知 · TELEGRAM</span></div>
      <div class="card" style="max-width:520px">
        <div style="display:flex;align-items:center;justify-content:space-between">
          <div class="card-title">Telegram 通知</div>
          <div class="chip ${cfg.enabled ? 'ok' : 'mute'}">${cfg.enabled ? '已啟用' : '未設定'}</div>
        </div>
        <div class="field"><span class="field__label">BOT TOKEN</span>
          <input type="text" id="n-token" class="mono" value="${esc(cfg.bot_token)}" placeholder="123456:ABC…"></div>
        <div class="field"><span class="field__label">CHAT ID（逗號分隔可多組）</span>
          <input type="text" id="n-chat" class="mono" value="${esc(cfg.chat_id)}" placeholder="-100200300, 552211"></div>
        <div style="display:flex;gap:12px">
          <button class="btn btn--block" id="n-save">儲存</button>
          <button class="btn btn--ghost" id="n-test" style="width:140px">測試傳送</button>
        </div>
        <div class="note">通知時機：到站逾時、路線失敗、路線完成、部署失敗。</div>
      </div>`;
    $('#n-save').addEventListener('click', async () => {
      try {
        const r = await api.updateNotify({ bot_token: $('#n-token').value.trim(), chat_id: $('#n-chat').value.trim() });
        toast(r.enabled ? '已儲存並啟用' : '已儲存'); this.renderNotify();
      } catch (e) { toast('儲存失敗：' + e.message, true); }
    });
    $('#n-test').addEventListener('click', async () => {
      try { const r = await api.testNotify(); toast(r.ok ? '測試訊息已送出' : ('測試失敗：' + (r.error || '')), !r.ok); }
      catch (e) { toast('測試失敗：' + e.message, true); }
    });
  },

  // ══ 網路 (network) ═════════════════════════════════════════════
  async renderNetwork() {
    let status = {};
    try { status = await api.wifiStatus(); } catch { /* agent offline */ }
    let connections = [];
    try { connections = (await api.wifiConnections()).connections || []; } catch { /* */ }
    const iface = this._iface || 'eth0';
    let cfg = { method: 'auto', address: '', gateway: '', dns: [] };
    try { cfg = await api.ipconfigGet(iface); } catch { /* */ }
    const manual = cfg.method === 'manual';
    const apMode = status.mode === 'ap';
    const scanned = this._scanned || [];

    const scanRows = scanned.map((n, i) => `
      <div class="wifirow ${this._scanOpen === i ? 'wifirow--open' : ''}">
        <div class="wifirow__main">
          <span class="wifirow__ssid">${esc(n.ssid)}</span>
          <span class="chip ${n.signal >= 50 ? 'ok' : 'warn'}">${n.signal}%</span>
          <span class="chip mute">${esc(n.security || 'Open')}</span>
          ${n.in_use ? '<span class="chip info">使用中</span>'
            : `<button class="chip line" data-conn="${i}">連線</button>`}
        </div>
        ${this._scanOpen === i ? `
        <div class="wifirow__pw">
          <input type="password" class="mono" data-pw="${i}" placeholder="Wi-Fi 密碼${n.security === 'Open' ? '（開放網路可留空）' : ''}">
          <button class="btn btn--sm" data-join="${i}" style="width:96px">加入</button>
        </div>` : ''}
      </div>`).join('') ||
      `<div class="empty">${this._scanning ? '掃描中…' : '按「掃描」搜尋附近網路'}</div>`;

    const connRows = connections.map((c) => `
      <div class="wifirow">
        <div class="wifirow__main">
          <span class="wifirow__ssid">${esc(c.ssid || c.name)}</span>
          ${c.active ? '<span class="chip info">使用中</span>' : ''}
          ${c.name === 'SIGMA-SETUP' ? '<span class="chip mute">救援熱點</span>' : ''}
          <button class="switch ${c.autoconnect ? 'is-on' : ''}" data-auto="${esc(c.name)}"
                  title="開機自動連線" aria-label="自動連線 ${esc(c.name)}"><span class="switch__knob"></span></button>
          <button class="stopitem__rm" data-forget="${esc(c.name)}" ${c.active ? 'disabled' : ''} title="刪除">🗑</button>
        </div>
      </div>`).join('') || '<div class="empty">尚無已儲存連線</div>';

    $('#pane-network').innerHTML = `
      <div class="pane__bar"><span class="label">網路 · NETWORK</span></div>
      <div class="net-grid">
        <div class="card">
          <div style="display:flex;align-items:center;justify-content:space-between">
            <div class="card-title">Wi-Fi 狀態</div>
            <span class="chip ${status.connected ? 'ok' : apMode ? 'warn' : 'ng'}">${apMode ? 'AP 模式' : status.connected ? '已連線' : '未連線'}</span>
          </div>
          <div class="kv"><span class="k">連線中</span><span class="v">${esc(status.ssid || '—')}${status.signal ? ' · ' + esc(status.signal) + '%' : ''}</span></div>
          <div class="kv"><span class="k">wlan0 IP</span><span class="v">${esc(status.ip || '—')}</span></div>
          <div class="kv"><span class="k">eth0 IP</span><span class="v">${esc(status.eth_ip || '—')}</span></div>
          <hr class="hair">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px">
            <div>
              <div style="font-weight:700">設定熱點 · SIGMA-SETUP</div>
              <div class="note">開啟後 wlan0 改為 AP 模式，將離開目前 Wi-Fi。</div>
            </div>
            <button class="switch ${apMode ? 'is-on' : ''}" id="net-hotspot" aria-label="設定熱點"><span class="switch__knob"></span></button>
          </div>
          <div class="note-red">熱點僅供初次設定與救援；使用完請關閉，Pi 才能自動連回工作網路。</div>
        </div>
        <div class="card">
          <div style="display:flex;align-items:center;justify-content:space-between">
            <div class="card-title">掃描網路</div>
            <button class="btn btn--ghost btn--sm" id="net-scan">${this._scanning ? '掃描中…' : '重新掃描'}</button>
          </div>
          <div id="net-scanlist" style="display:flex;flex-direction:column;gap:8px">${scanRows}</div>
          <div class="note">依訊號排序；點「連線」輸入密碼加入並儲存為已知網路。</div>
        </div>
        <div class="card">
          <div style="display:flex;align-items:baseline;justify-content:space-between">
            <div class="card-title">已儲存連線</div><span class="meta">開機自動連線開關</span>
          </div>
          <div style="display:flex;flex-direction:column;gap:8px">${connRows}</div>
          <div class="note">救援熱點保持關閉（無網路 30 秒後系統自動開啟）；使用中的連線無法刪除。</div>
        </div>
        <div class="card">
          <div class="card-title">固定 IP · STATIC IP</div>
          <div style="display:flex;gap:10px">
            <div class="seg" id="net-iface">
              <button class="seg__opt ${iface === 'eth0' ? 'is-active' : ''}" data-if="eth0">eth0</button>
              <button class="seg__opt ${iface === 'wlan0' ? 'is-active' : ''}" data-if="wlan0">wlan0</button>
            </div>
            <div class="seg" id="net-method">
              <button class="seg__opt ${!manual ? 'is-active' : ''}" data-m="auto">DHCP</button>
              <button class="seg__opt ${manual ? 'is-active' : ''}" data-m="manual">手動</button>
            </div>
          </div>
          <div id="net-manual" ${manual ? '' : 'hidden'}>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
              <div class="field"><span class="field__label">位址 / CIDR</span>
                <input type="text" id="net-addr" class="mono" value="${esc(cfg.address || '')}" placeholder="192.168.1.20/24"></div>
              <div class="field"><span class="field__label">閘道</span>
                <input type="text" id="net-gw" class="mono" value="${esc(cfg.gateway || '')}" placeholder="192.168.1.1"></div>
            </div>
            <div class="field"><span class="field__label">DNS</span>
              <input type="text" id="net-dns" class="mono" value="${esc((cfg.dns || []).join(', '))}" placeholder="8.8.8.8, 1.1.1.1"></div>
          </div>
          <div class="note-red">套用後請至新位址重新連線；設錯需由 wlan0 救援熱點進入。</div>
          <button class="btn btn--block" id="net-apply">套用設定</button>
        </div>
      </div>`;

    // Static IP
    $$('#net-iface .seg__opt').forEach((b) => b.addEventListener('click', () => { this._iface = b.dataset.if; this.renderNetwork(); }));
    $$('#net-method .seg__opt').forEach((b) => b.addEventListener('click', () => {
      $('#net-manual').hidden = b.dataset.m !== 'manual';
      $$('#net-method .seg__opt').forEach((o) => o.classList.toggle('is-active', o === b));
    }));
    $('#net-apply').addEventListener('click', async () => {
      const method = $('#net-method .seg__opt.is-active').dataset.m;
      const body = { interface: iface, method };
      if (method === 'manual') {
        body.address = $('#net-addr').value.trim();
        body.gateway = $('#net-gw').value.trim();
        body.dns = $('#net-dns').value.split(',').map((s) => s.trim()).filter(Boolean);
      }
      try { const r = await api.ipconfigSet(body); toast(r.message || '已套用，約 1 秒後生效'); }
      catch (e) { toast('套用失敗：' + e.message, true); }
    });

    // Scan + connect
    $('#net-scan').addEventListener('click', async () => {
      this._scanning = true; this._scanOpen = null; this.renderNetwork();
      try {
        const r = await api.wifiScan();
        this._scanned = r.networks || [];
        if (r.error) toast('掃描失敗：' + r.error, true);
      } catch (e) { this._scanned = []; toast('掃描失敗：' + e.message, true); }
      this._scanning = false;
      if (this.tab === 'network') this.renderNetwork();
    });
    $$('#pane-network [data-conn]').forEach((b) => b.addEventListener('click', () => {
      this._scanOpen = +b.dataset.conn; this.renderNetwork();
    }));
    $$('#pane-network [data-join]').forEach((b) => b.addEventListener('click', async () => {
      const i = +b.dataset.join;
      const n = this._scanned[i];
      const password = $(`#pane-network [data-pw="${i}"]`).value;
      b.textContent = '連線中…';
      try {
        const r = await api.wifiConnect({ ssid: n.ssid, password });
        if (r.ok) { toast(`已連線 ${n.ssid}`); this._scanOpen = null; this._scanned = []; }
        else toast('連線失敗：' + (r.error || ''), true);
      } catch (e) { toast('連線失敗：' + e.message, true); }
      this.renderNetwork();
    }));

    // Saved connections
    $$('#pane-network [data-auto]').forEach((b) => b.addEventListener('click', async () => {
      const name = b.dataset.auto;
      const enable = !b.classList.contains('is-on');
      try {
        const r = await api.wifiAutoconnect(name, enable);
        if (r.ok) b.classList.toggle('is-on', enable);
        else toast('切換失敗：' + (r.error || ''), true);
      } catch (e) { toast('切換失敗：' + e.message, true); }
    }));
    $$('#pane-network [data-forget]').forEach((b) => b.addEventListener('click', async () => {
      if (b.disabled || !window.confirm(`刪除已儲存連線「${b.dataset.forget}」？`)) return;
      try {
        const r = await api.wifiDeleteConnection(b.dataset.forget);
        if (r.ok) { toast('已刪除'); this.renderNetwork(); }
        else toast('刪除失敗：' + (r.error || ''), true);
      } catch (e) { toast('刪除失敗：' + e.message, true); }
    }));

    // Hotspot toggle
    $('#net-hotspot').addEventListener('click', async () => {
      if (apMode) {
        try { await api.hotspotStop(); toast('熱點已關閉，恢復 Wi-Fi 連線'); } catch (e) { toast('關閉失敗：' + e.message, true); }
      } else {
        if (!window.confirm('開啟熱點會離開目前 Wi-Fi（改由熱點 10.42.0.1 或 eth0 連入）。確定開啟？')) return;
        try { await api.hotspotStart(); toast('設定熱點已開啟'); } catch (e) { toast('開啟失敗：' + e.message, true); }
      }
      setTimeout(() => { if (this.tab === 'network') this.renderNetwork(); }, 2000);
    });
  },

  // ══ 系統 (system) ══════════════════════════════════════════════
  async renderSystem() {
    let piUrl = '', grpc = '', info = {}, logs = { logs: [] };
    let offlineCfg = { return_retries: 2, reset_shelf_before_move: false };
    let ingest = { required: false, token_tail: '' };
    let snap = null;
    try { piUrl = (await api.getPiUrl()).url; } catch { /* */ }
    try { grpc = (await api.getGrpcAddress()).address; } catch { /* */ }
    try { offlineCfg = await api.getOfflineRouteSettings(); } catch { /* */ }
    try { ingest = await api.getIngest(); } catch { /* */ }
    try { info = await api.systemInfo(); } catch { /* */ }
    try { logs = await api.getLogs(1); } catch { /* */ }
    try { snap = (await api.snapshotStatus()).app; } catch { /* */ }

    const logRows = (logs.logs || []).slice(0, 12).map((l) => `
      <tr><td class="mono">${esc(mmddhhmm(l.executed_at))}</td>
        <td>${esc(l.button_name || '—')}</td><td>${esc(l.trigger || '')}</td>
        <td>${esc(l.action || '')}${l.template_name ? ' · ' + esc(l.template_name) : ''}</td>
        <td><span class="result result--${l.result_ok ? 'completed' : 'failed'}">${l.result_ok ? 'OK' : 'NG'}</span></td></tr>`).join('')
      || '<tr><td colspan="5" class="empty">尚無記錄</td></tr>';

    $('#pane-system').innerHTML = `
      <div class="pane__bar"><span class="label">系統 · SYSTEM</span></div>
      <div class="set-cols">
        <div class="set-col" style="flex:1">
        <div class="card">
          <div class="card-title">系統設定</div>
          <div class="field"><span class="field__label">回報位址 · PI URL（機器人回報進度的目標）</span>
            <input type="text" id="s-piurl" class="mono" value="${esc(piUrl)}" placeholder="http://192.168.1.20:8530"></div>
          <button class="btn btn--sm" id="s-piurl-save" style="width:120px">儲存位址</button>
          <div class="field" style="margin-top:14px"><span class="field__label">機上 gRPC 位址</span>
            <input type="text" id="s-grpc" class="mono" value="${esc(grpc)}" placeholder="100.94.1.1:26400"></div>
          <button class="btn btn--sm" id="s-grpc-save" style="width:120px">儲存位址</button>
          <hr class="hair" style="margin:14px 0">
          <div class="field"><span class="field__label">收尾重試上限（送回貨架／返回充電座，0–10；0 = 不重試）</span>
            <input type="number" id="s-return-retries" class="mono" min="0" max="10" value="${offlineCfg.return_retries}"></div>
          <div class="kv" style="margin-top:8px"><span class="k">搬運前先重設貨架位置</span>
            <span class="v"><button class="btn btn--sm" id="s-reset-shelf" data-on="${offlineCfg.reset_shelf_before_move ? '1' : '0'}">${offlineCfg.reset_shelf_before_move ? '已啟用' : '已停用'}</button></span></div>
          <button class="btn btn--sm" id="s-offline-save" style="width:120px;margin-top:10px">儲存收尾設定</button>
          <hr class="hair" style="margin:14px 0">
          <div class="kv"><span class="k">回報須帶 token${ingest.token_tail ? `（${esc(ingest.token_tail)}）` : ''}</span>
            <span class="v"><button class="btn btn--sm" id="s-ingest" data-on="${ingest.required ? '1' : '0'}">${ingest.required ? '已啟用' : '已停用'}</button></span></div>
          <div class="note">機器人端腳本都帶 token 之後再開；開啟後未帶 token 的回報一律拒收（401）。</div>
          <hr class="hair" style="margin:14px 0">
          <div class="kv"><span class="k">主機 IP</span><span class="v">${esc(info.host || '—')}</span></div>
          <div class="kv"><span class="k">wlan0 / eth0</span><span class="v">${esc(info.wifi_ip || '—')} / ${esc(info.eth_ip || '—')}</span></div>
          <div class="kv"><span class="k">版本</span><span class="v">v0.1.0 · DB V1</span></div>
        </div>
        ${this._appSnapshotCard(snap)}
        </div>
        <div class="card" style="flex:1.3">
          <div class="card-title">動作記錄 · ACTION LOGS</div>
          <table class="table">
            <thead><tr><th>時間</th><th>按鈕</th><th>觸發</th><th>動作</th><th>結果</th></tr></thead>
            <tbody>${logRows}</tbody>
          </table>
        </div>
      </div>`;

    $('#s-piurl-save').addEventListener('click', async () => {
      try { const r = await api.updatePiUrl({ url: $('#s-piurl').value.trim() }); $('#s-piurl').value = r.url; toast('已儲存回報位址'); }
      catch (e) { toast('儲存失敗：' + e.message, true); }
    });
    $('#s-grpc-save').addEventListener('click', async () => {
      try { const r = await api.updateGrpcAddress({ address: $('#s-grpc').value.trim() }); $('#s-grpc').value = r.address; toast('已儲存 gRPC 位址'); }
      catch (e) { toast('儲存失敗：' + e.message, true); }
    });
    $('#s-reset-shelf').addEventListener('click', (ev) => {
      const btn = ev.currentTarget;
      const on = btn.dataset.on === '1';
      btn.dataset.on = on ? '0' : '1';
      btn.textContent = on ? '已停用' : '已啟用';
    });
    $('#s-offline-save').addEventListener('click', async () => {
      const retries = parseInt($('#s-return-retries').value, 10);
      if (Number.isNaN(retries) || retries < 0 || retries > 10) { toast('重試上限需為 0–10', true); return; }
      try {
        const r = await api.updateOfflineRouteSettings({
          return_retries: retries,
          reset_shelf_before_move: $('#s-reset-shelf').dataset.on === '1',
        });
        $('#s-return-retries').value = r.return_retries;
        toast('已儲存收尾設定');
      } catch (e) { toast('儲存失敗：' + e.message, true); }
    });
    $('#s-ingest').addEventListener('click', async (ev) => {
      const btn = ev.currentTarget;
      const next = btn.dataset.on !== '1';
      try {
        const r = await api.updateIngest({ required: next });
        btn.dataset.on = r.required ? '1' : '0';
        btn.textContent = r.required ? '已啟用' : '已停用';
        toast(r.required ? '已開啟回報 token 驗證' : '已關閉回報 token 驗證');
      } catch (e) { toast('儲存失敗：' + e.message, true); }
    });
    const takeBtn = $('#s-snap-take');
    if (takeBtn) takeBtn.addEventListener('click', async () => {
      takeBtn.disabled = true;
      try {
        const r = await api.snapshotTake('app');
        toast(r.app ? `已存一代（${esc(r.app.gen)}）` : '內容未變，未新增代');
        this.renderSystem();
      } catch (e) { toast('快照失敗：' + e.message, true); takeBtn.disabled = false; }
    });
  },

  // ── app 資料快照（斷電韌性）────────────────────────────────
  _appSnapshotCard(s) {
    if (!s) return '';
    if (!s.enabled) {
      return `<div class="card">
        <div class="card-title">資料快照</div>
        <div class="note">未設定 APP_SNAPSHOT_DIR，資料快照未啟用。</div>
      </div>`;
    }
    const snap = s.last_snapshot;
    const err = s.last_error;
    return `<div class="card"${err ? ' style="background:var(--ng-bg);border-color:var(--brand-red)"' : ''}>
      <div class="card-title">資料快照</div>
      <div class="kv"><span class="k">最近快照</span><span class="v">${
        snap ? `${epochLocal(snap.ts)}　${esc(SNAP_REASON[snap.reason] || snap.reason || '')}` : '尚未產生'}</span></div>
      <div class="kv"><span class="k">保留代數</span><span class="v">${s.generations} 代</span></div>
      ${err ? `<div class="note-red">快照失敗：${esc(err)}</div>` : ''}
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <button class="btn btn--sm" id="s-snap-take">立即快照</button>
        ${s.generations ? `<a class="btn btn--ghost btn--sm" style="text-decoration:none" href="${api.snapshotDownloadUrl('app')}">下載最新一代</a>` : ''}
      </div>
      <div class="note">機器人、路線、綁定與設定全在 app.db；每次寫入都會存一代（同批壓成一代），最多留 5 代。SD 卡壞掉時世代會一起消失，重要的一代請下載到裝置外保存。</div>
    </div>`;
  },
};
