import { api } from './api.js';
import { ws } from './ws.js';
import { $, $$, esc, hhmm, mmddhhmm, secondsAgo, toast } from './util.js';

const RESULT_LABEL = {
  completed: '完成', failed: '失敗', cancelled: '取消', interrupted: '中斷',
};

export const operations = {
  robots: [],
  templatesById: {},
  picked: [],          // ordered stop names for ad-hoc dispatch
  routeType: 'shelf',
  laps: 1,
  pointsRobot: null,   // robot id whose locations/shelves are loaded
  locations: [],
  shelves: [],
  historyPage: 1,
  selectedRun: null,
  _tab: 'dispatch',

  init() {
    // Sub-tabs (自選點位 / 儲存路線)
    $$('#pane-dispatch .subtabs__tab').forEach((b) =>
      b.addEventListener('click', () => this.showSub(b.dataset.sub)));

    // Type toggle
    $$('#type-seg .seg__opt').forEach((b) =>
      b.addEventListener('click', () => this.setType(b.dataset.type)));

    // Lap stepper
    $('#lap-dec').addEventListener('click', () => this.setLaps(this.laps <= 1 ? 1 : this.laps - 1));
    $('#lap-inc').addEventListener('click', () => this.setLaps(this.laps === 0 ? 1 : this.laps + 1));
    $('#lap-inf').addEventListener('click', () => this.setLaps(this.laps === 0 ? 1 : 0));

    $('#adhoc-dispatch').addEventListener('click', () => this.dispatchAdhoc());
    $('#robot-select').addEventListener('change', () => this.loadPoints());

    // Live route events
    ['route:offline_started', 'route:offline_report', 'route:cancelled', 'route:queued']
      .forEach((ev) => ws.on(ev, () => { if (this._tab === 'runs') this.loadRuns(); }));

    // "最後回報 X 秒前" ticker
    setInterval(() => { if (this._tab === 'runs') this._tickMeta(); }, 1000);

    this.renderOrder();
    this.setType('shelf');
    this.setLaps(1);
  },

  setRobots(robots) {
    this.robots = robots || [];
    // Dispatch summary line
    const busy = this.robots.filter((r) => r.active_run_id).length;
    const sum = $('#dispatch-summary');
    if (sum) sum.textContent = `${this.robots.length} 台機器人 · ${busy} 台執行中`;
    // Robot select
    const sel = $('#robot-select');
    if (sel && document.activeElement !== sel) {
      const cur = sel.value;
      sel.innerHTML = '<option value="">自動輪派</option>' +
        this.robots.map((r) => `<option value="${esc(r.id)}">${esc(r.name)}</option>`).join('');
      sel.value = cur;
    }
    if (!this.pointsRobot && this.robots.length) this.loadPoints();
  },

  show(tab) {
    this._tab = tab;
    if (tab === 'dispatch') { this.loadTemplates(); this.loadPoints(); }
    if (tab === 'runs') this.loadRuns();
    if (tab === 'history') this.loadHistory();
  },

  // ── Dispatch: sub-tabs / ad-hoc controls ───────────────────────
  showSub(sub) {
    $$('#pane-dispatch .subtabs__tab').forEach((b) => b.classList.toggle('is-active', b.dataset.sub === sub));
    $('#sub-adhoc').hidden = sub !== 'adhoc';
    $('#sub-saved').hidden = sub !== 'saved';
    if (sub === 'saved') this.loadTemplates();
  },

  setType(type) {
    this.routeType = type;
    $$('#type-seg .seg__opt').forEach((b) => b.classList.toggle('is-active', b.dataset.type === type));
    $('#shelf-field').hidden = type !== 'shelf';
  },

  setLaps(n) {
    this.laps = n;
    $('#lap-val').textContent = n === 0 ? '∞' : String(n);
    $('#lap-inf').classList.toggle('is-active', n === 0);
  },

  renderOrder() {
    const list = $('#order-list');
    if (!this.picked.length) {
      list.innerHTML = '<div class="order-empty">尚未選擇點位</div>';
    } else {
      list.innerHTML = this.picked.map((name, i) => `
        <div class="order-item">
          <span class="order-item__num">${i + 1}</span>
          <span class="order-item__name">${esc(name)}</span>
          <button class="order-item__rm" data-name="${esc(name)}">✕</button>
        </div>`).join('');
      $$('.order-item__rm', list).forEach((b) =>
        b.addEventListener('click', () => this.togglePoint(b.dataset.name)));
    }
    $('#order-count').textContent = this.picked.length ? `${this.picked.length} 站` : '';
    this.renderPoints();
  },

  togglePoint(name) {
    const idx = this.picked.indexOf(name);
    if (idx >= 0) this.picked.splice(idx, 1);
    else this.picked.push(name);
    this.renderOrder();
  },

  async loadPoints() {
    const sel = $('#robot-select');
    const rid = (sel && sel.value) || (this.robots.find((r) => r.enabled) || {}).id;
    if (!rid) { this.locations = []; this.shelves = []; this.pointsRobot = null; this.renderPoints(); this.renderShelves(); return; }
    if (rid === this.pointsRobot) return;
    this.pointsRobot = rid;
    try {
      const [loc, shv] = await Promise.all([api.getLocations(rid), api.getShelves(rid)]);
      this.locations = (loc && loc.ok) ? loc.locations : [];
      this.shelves = (shv && shv.ok) ? shv.shelves : [];
    } catch { this.locations = []; this.shelves = []; }
    this.renderPoints();
    this.renderShelves();
  },

  renderPoints() {
    const wrap = $('#points');
    if (!this.locations.length) {
      wrap.innerHTML = '<div class="order-empty">無可用點位（機器人離線或無地點）</div>';
    } else {
      wrap.innerHTML = this.locations.map((l) => {
        const n = this.picked.indexOf(l.name);
        return `<button class="point ${n >= 0 ? 'is-picked' : ''}" data-name="${esc(l.name)}">
          ${esc(l.name)}${n >= 0 ? `<span class="point__badge">${n + 1}</span>` : ''}</button>`;
      }).join('');
      $$('.point', wrap).forEach((b) => b.addEventListener('click', () => this.togglePoint(b.dataset.name)));
    }
    $('#points-src').textContent = this.pointsRobot ? `來自 ${this.pointsRobot}` : '';
  },

  renderShelves() {
    const sel = $('#shelf-select');
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = '<option value="">—</option>' +
      this.shelves.map((s) => `<option value="${esc(s.name)}">${esc(s.name)}</option>`).join('');
    sel.value = cur;
  },

  async dispatchAdhoc() {
    if (!this.picked.length) return toast('請先選擇至少一個點位', true);
    const shelf = $('#shelf-select').value;
    if (this.routeType === 'shelf' && !shelf) return toast('棚車路線需選擇棚車', true);
    const robot = $('#robot-select').value;
    const body = {
      stops: this.picked.map((name) => ({ name })),
      route_type: this.routeType,
      loop_laps: this.laps,
    };
    if (this.routeType === 'shelf') body.shelf_name = shelf;
    if (robot) body.pinned_robot_id = robot;
    await this._dispatch(body);
    this.picked = [];
    this.renderOrder();
  },

  async _dispatch(body) {
    let res;
    try { res = await api.dispatch(body); }
    catch (e) { return toast('派遣失敗：' + e.message, true); }
    if (!res.ok) return toast('派遣失敗：' + (res.error || ''), true);
    if (res.status === 'queued') toast('無空閒機器人，已排入佇列');
    else toast('已派遣至 ' + (res.robot_id || '機器人'));
    window.App.switchTab('runs');
  },

  // ── Dispatch: saved templates ──────────────────────────────────
  async loadTemplates() {
    let tpls = [];
    try { tpls = await api.listTemplates(); } catch { /* ignore */ }
    this.templatesById = Object.fromEntries(tpls.map((t) => [t.id, t.name]));
    const grid = $('#template-grid');
    if (!grid) return;
    const lapTag = (n) => (n === 0 ? '∞ 圈' : `${n} 圈`);
    grid.innerHTML = tpls.map((t) => {
      const typeTag = t.route_type === 'shelf'
        ? `棚車 · ${esc(t.shelf_name || '—')}` : '地點';
      const stops = (t.stops || []).map((s) => esc(s.name)).join(' · ');
      return `<div class="card">
        <div class="card__title">${esc(t.name)}</div>
        <div class="card__tags">
          <span class="tag tag--type">${typeTag}</span>
          <span class="tag">${(t.stops || []).length} 站</span>
          <span class="tag">${lapTag(t.loop_laps)}</span>
        </div>
        <div class="card__stops">${stops}</div>
        <button class="btn btn--block" data-tpl="${esc(t.id)}">出發</button>
      </div>`;
    }).join('') + `
      <div class="card card--add" id="tpl-add">
        <div style="font-size:26px">＋</div><div>新增路線</div>
        <div class="label">設定 · 路線</div>
      </div>`;
    $$('#template-grid [data-tpl]').forEach((b) =>
      b.addEventListener('click', () => this._dispatch({ template_id: b.dataset.tpl })));
    const add = $('#tpl-add');
    if (add) add.addEventListener('click', () => window.App.showGroup('settings'));
  },

  // ── Active runs ────────────────────────────────────────────────
  async loadRuns() {
    let runs = [];
    try { runs = await api.listRuns(); } catch { /* ignore */ }
    const active = runs.filter((r) => r.status === 'offline_running');
    const queued = runs.filter((r) => r.status === 'queued');

    const activeWrap = $('#runs-active');
    if (!active.length && !queued.length) {
      activeWrap.innerHTML = '<div class="empty">目前沒有執行中的路線</div>';
      $('#runs-queued').innerHTML = '';
      return;
    }

    // Fetch per-run detail (stop logs) for status rendering.
    const details = await Promise.all(active.map((r) => api.getRun(r.id).catch(() => null)));
    activeWrap.innerHTML = details.filter(Boolean).map((d) => this._runCard(d)).join('') || '';
    $$('[data-cancel]', activeWrap).forEach((b) =>
      b.addEventListener('click', () => this._cancel(b.dataset.cancel)));

    $('#runs-queued').innerHTML = queued.map((q) => `
      <div class="queued-row">
        <div>
          <span class="badge badge--queued">佇列 · 等待機器人釋出</span>
          <div class="queued-row__title">${esc(this._runName(q))}</div>
        </div>
        <button class="btn btn--ghost btn--sm" data-cancel="${esc(q.id)}">移出佇列</button>
      </div>`).join('');
    $$('#runs-queued [data-cancel]').forEach((b) =>
      b.addEventListener('click', () => this._cancel(b.dataset.cancel)));
  },

  _runName(run) {
    const tpl = run.template_id && this.templatesById[run.template_id];
    const base = tpl || '自選路線';
    return run.robot_id ? `${base} · ${run.robot_id}` : base;
  },

  _runCard(d) {
    const lap = d.current_lap || 1;
    const total = d.total_laps === 0 ? '∞' : d.total_laps;
    const logs = d.stop_logs || [];
    const rows = (d.stops || []).map((s, i) => {
      const log = logs.find((l) => l.lap === lap && l.stop_index === i);
      let cls = 'stop-row--pending', text = '待前往';
      if (log && log.confirmed_at) { cls = 'stop-row--done'; text = `搖晃確認 ${hhmm(log.confirmed_at)}`; }
      else if (log && log.timed_out) { cls = 'stop-row--timeout'; text = `逾時續行 ${hhmm(log.departed_at || log.arrived_at)}`; }
      else if (log && log.arrived_at) { cls = 'stop-row--done'; text = `到站 ${hhmm(log.arrived_at)}`; }
      else if (i === d.current_stop) { cls = 'stop-row--moving'; text = '前往中'; }
      return `<div class="stop-row ${cls}">
        <span class="stop-row__idx">${String(i + 1).padStart(2, '0')}</span>
        <span class="stop-row__name">${esc(s.name)}</span>
        <span class="stop-row__status">${text}</span>
      </div>`;
    }).join('');
    const ago = secondsAgo(d.last_report_at);
    return `<div class="run-card" data-run="${esc(d.id)}" data-report="${esc(d.last_report_at || '')}">
      <div class="run-card__head">
        <div>
          <span class="badge badge--run">離線執行中</span>
          <div class="run-card__title">${esc(this._runName(d))}</div>
        </div>
        <div class="run-card__laps"><b>${lap}</b>/ ${total} 圈</div>
      </div>
      <div class="stops">${rows}</div>
      <div class="run-card__foot">
        <span class="run-card__meta"><span class="dot">●</span> 最後回報 <span class="ago">${ago == null ? '—' : ago + ' 秒前'}</span></span>
        <button class="btn btn--danger" data-cancel="${esc(d.id)}">取消路線</button>
      </div>
    </div>`;
  },

  _tickMeta() {
    $$('#runs-active .run-card').forEach((card) => {
      const ago = secondsAgo(card.dataset.report);
      const el = card.querySelector('.ago');
      if (el) el.textContent = ago == null ? '—' : ago + ' 秒前';
    });
  },

  async _cancel(runId) {
    try { await api.cancelRun(runId); toast('已取消'); }
    catch (e) { toast('取消失敗：' + e.message, true); }
    this.loadRuns();
  },

  // ── History ────────────────────────────────────────────────────
  async loadHistory() {
    let data = { runs: [], total: 0, page: 1, per_page: 20 };
    try { data = await api.history(this.historyPage); } catch { /* ignore */ }
    if (!Object.keys(this.templatesById).length) await this.loadTemplates();

    const body = $('#history-body');
    body.innerHTML = data.runs.map((r) => {
      const laps = r.total_laps === 0 ? `${r.current_lap}/∞` : `${r.current_lap}/${r.total_laps}`;
      const res = RESULT_LABEL[r.status] || r.status;
      return `<tr data-run="${esc(r.id)}">
        <td>${mmddhhmm(r.completed_at || r.started_at)}</td>
        <td>${esc(this._runName(r).split(' · ')[0])}</td>
        <td>${esc(r.robot_id || '—')}</td>
        <td>${laps}</td>
        <td><span class="result result--${esc(r.status)}">${esc(res)}</span></td>
      </tr>`;
    }).join('') || '<tr><td colspan="5" class="empty">尚無記錄</td></tr>';
    $$('#history-body tr[data-run]').forEach((tr) =>
      tr.addEventListener('click', () => this.showRunDetail(tr.dataset.run)));

    const pages = Math.max(1, Math.ceil(data.total / data.per_page));
    $('#history-pager').innerHTML = `
      <span>第 ${data.page} 頁 · 共 ${data.total} 筆</span>
      <button ${data.page <= 1 ? 'disabled' : ''} data-pg="prev">上一頁</button>
      <button ${data.page >= pages ? 'disabled' : ''} data-pg="next">下一頁</button>`;
    const prev = $('#history-pager [data-pg="prev"]');
    const next = $('#history-pager [data-pg="next"]');
    if (prev) prev.addEventListener('click', () => { this.historyPage--; this.loadHistory(); });
    if (next) next.addEventListener('click', () => { this.historyPage++; this.loadHistory(); });
  },

  async showRunDetail(runId) {
    let d;
    try { d = await api.getRun(runId); } catch { return; }
    this.selectedRun = runId;
    $$('#history-body tr').forEach((tr) => tr.classList.toggle('is-selected', tr.dataset.run === runId));
    $('#history-wrap').classList.add('has-detail');

    const logs = d.stop_logs || [];
    const confirmed = logs.filter((l) => l.confirmed_at).length;
    const timeouts = logs.filter((l) => l.timed_out).length;
    const laps = [...new Set(logs.map((l) => l.lap))].sort((a, b) => a - b);
    const totalLaps = d.total_laps === 0 ? '∞' : d.total_laps;

    const lapHtml = laps.map((lp) => {
      const stops = logs.filter((l) => l.lap === lp).sort((a, b) => a.stop_index - b.stop_index);
      const rows = stops.map((l) => {
        const cls = l.timed_out ? 'lap-stop--timeout' : '';
        const status = l.confirmed_at ? `搖晃確認 ${hhmm(l.confirmed_at)}`
          : (l.timed_out ? `逾時續行 ${hhmm(l.departed_at)}` : '');
        return `<div class="lap-stop ${cls}">
          <span>${esc(l.location_name)}</span>
          <span class="lap-stop__t">到站 ${hhmm(l.arrived_at)}　${status}</span>
        </div>`;
      }).join('');
      return `<div class="lap-block"><div class="lap-block__title">LAP ${lp} · 第 ${lp} 圈</div>${rows}</div>`;
    }).join('') || '<div class="empty">無到站記錄</div>';

    $('#history-detail').hidden = false;
    $('#history-detail').innerHTML = `
      <div class="detail__head">
        <div class="detail__title">${esc(this._runName(d))}</div>
        <button class="detail__close" id="detail-close">✕</button>
      </div>
      <div class="detail__summary">
        <span class="result result--${esc(d.status)}">${esc(RESULT_LABEL[d.status] || d.status)}</span>
        <span class="tag">${totalLaps} 圈</span>
        <span class="tag">${logs.length} 站</span>
        <span class="tag">確認 ${confirmed}</span>
        <span class="tag">逾時 ${timeouts}</span>
      </div>
      ${lapHtml}`;
    $('#detail-close').addEventListener('click', () => {
      $('#history-detail').hidden = true;
      $('#history-wrap').classList.remove('has-detail');
      $$('#history-body tr').forEach((tr) => tr.classList.remove('is-selected'));
      this.selectedRun = null;
    });
  },
};
