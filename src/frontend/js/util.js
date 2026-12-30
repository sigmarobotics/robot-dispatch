export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

export function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

/** ISO/SQL timestamp → "HH:MM" (local-ish, best effort, no TZ math). */
export function hhmm(ts) {
  if (!ts) return '';
  const m = String(ts).match(/(\d{2}):(\d{2})/);
  return m ? `${m[1]}:${m[2]}` : '';
}

/** ISO/SQL timestamp → "MM-DD HH:MM". */
export function mmddhhmm(ts) {
  if (!ts) return '';
  const d = String(ts).match(/(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
  return d ? `${d[1]}-${d[2]} ${d[3]}:${d[4]}` : String(ts);
}

/** Seconds since an ISO/SQL UTC timestamp (best effort). */
export function secondsAgo(ts) {
  if (!ts) return null;
  const norm = String(ts).replace(' ', 'T');
  const t = Date.parse(norm.endsWith('Z') || /[+-]\d\d:?\d\d$/.test(norm) ? norm : norm + 'Z');
  if (Number.isNaN(t)) return null;
  return Math.max(0, Math.round((Date.now() - t) / 1000));
}

let toastTimer;
export function toast(msg, isErr = false) {
  const t = $('#toast');
  if (!t) return;
  t.textContent = msg;
  t.className = 'toast show' + (isErr ? ' toast--err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = 'toast'; }, 2800);
}
