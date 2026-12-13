'use strict';

/*
 * Read-only page for one Pi: its Arduino status and its recent commands. It sends no command:
 * everything that moves the rig is done from the PC Motion Control Center (one place, one set of
 * confirmations). Same look as the control center, but it reads this Pi's own API:
 *   GET /api/status  the Arduino's state (asks it `?`, which moves nothing)
 *   GET /api/log     the last commands sent to this Pi, from anywhere, with the Arduino's answers
 */

// ===== Config =====

const STATUS_POLL_MS = 10000;
const BUSY_POLL_MS = 2000;      // poll faster while a command runs, to follow its answer
const LINES_SHOWN = 20;         // Arduino lines shown per command
const STATUS_TEXT = { online: 'Online', busy: 'Busy', 'no-arduino': 'No Arduino', offline: 'Offline', checking: 'Checking' };

// ===== State =====

const state = {
  busy: false,         // a command is running on this Pi (sent from the PC, ACQUA, …)
  checking: false,
};

// ===== Utilities =====

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const clock = (d) => d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });

/** GET wrapper: never throws, always times out. Resolves to { ok, status, data, error }. */
async function api(path, timeoutMs = 10000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(path, { signal: ctrl.signal });
    const text = await resp.text();
    let data;
    try { data = JSON.parse(text); } catch {
      return { ok: false, status: resp.status, data: {}, error: `Pi returned HTTP ${resp.status} (not JSON)` };
    }
    const ok = resp.ok && data.status === 'success';
    return { ok, status: resp.status, data, error: ok ? null : (data.error || `HTTP ${resp.status}`) };
  } catch (e) {
    return { ok: false, status: 0, data: {},
             error: e.name === 'AbortError' ? `No answer after ${Math.round(timeoutMs / 1000)} s` : 'Cannot reach this Pi' };
  } finally {
    clearTimeout(timer);
  }
}

// ===== Status =====

function showStatus(kind, fields) {
  $('#badge').className = `badge ${kind}`;
  $('#badge').textContent = STATUS_TEXT[kind];
  $('#nav-dot').className = 'st ' + (kind === 'online' || kind === 'busy' ? 'ok' : kind === 'checking' ? '' : 'dead');
  const text = { online: 'Connected', 'no-arduino': 'Not responding',
                 busy: fields.running ? `Running ${fields.running.command} (${fields.running.seconds}s)` : 'Busy' }[kind];
  $('#s-status').textContent = text || STATUS_TEXT[kind];
  if ('rig' in fields) $('#s-rig').textContent = fields.rig || '–';
  if ('err' in fields) $('#s-err').textContent = fields.err || '–';
  if ('hb' in fields) {
    const hb = fields.hb;
    // Heartbeats are only read while a command runs, so this can be old or missing.
    $('#s-hb').textContent = hb ? `${hb.arduino_state} · ${hb.seconds_ago}s ago` : '–';
  }
}

async function checkStatus() {
  if (state.checking) return;
  state.checking = true;
  $('#btn-refresh').disabled = true;
  const res = await api('/api/status', 15000);
  state.checking = false;
  $('#btn-refresh').disabled = false;
  if (!res.ok) { state.busy = false; showStatus('offline', { err: res.error }); return; }
  const d = res.data;
  state.busy = d.arduino_status === 'busy';
  if (state.busy) showStatus('busy', { hb: d.heartbeat, running: d.running });
  else showStatus(d.arduino_status === 'connected' ? 'online' : 'no-arduino',
                  { rig: d.rig_name, err: d.arduino_error, hb: d.heartbeat });
}

// ===== Recent commands =====

/** OK -> Done; ERROR -> why, as far as the answer tells (same labels as the PC control center). */
function resultLabel(result, lines) {
  if (result === 'OK') return { text: 'Done', cls: 'ok' };
  // "?" answered with the rig name but no OK / ERROR line: an answer all the same
  if (result == null) return lines.length ? { text: 'Answered, no OK', cls: 'warn' } : { text: 'No answer', cls: 'fail' };
  const text = lines.join(' ');
  if (/max travel\s*=\s*-\d/i.test(text)) return { text: 'Not calibrated', cls: 'warn' };
  if (/range must be|exceeded max travel/i.test(text)) return { text: 'Out of range', cls: 'warn' };
  return { text: 'Error', cls: 'fail' };
}

/** One /api/log entry: a running command, a connection error, or the Arduino's result. */
function entryLabel(e) {
  if (e.running) return { text: `Running… ${Math.floor(e.seconds)}s`, cls: 'idle' };
  if (e.error) return { text: e.error, cls: 'fail' };
  return resultLabel(e.result, e.lines);
}

function linesHtml(lines) {
  if (!lines.length) return '';
  const more = lines.length > LINES_SHOWN ? `\n… ${lines.length - LINES_SHOWN} more lines` : '';
  return `<pre>${esc(lines.slice(0, LINES_SHOWN).join('\n') + more)}</pre>`;
}

async function loadLog() {
  const el = $('#hist');
  const res = await api('/api/log');
  if (!res.ok) { el.innerHTML = `<div class="empty">Cannot read the command log: ${esc(res.error)}</div>`; return; }
  const log = res.data.log;
  if (!log.length) { el.innerHTML = '<div class="empty">No commands since this Pi started</div>'; return; }
  el.innerHTML = log.map((e) => {
    const label = entryLabel(e);
    const spin = e.running ? '<span class="spin"></span>' : '';
    return `
      <div class="it">
        <div class="lh"><code>${esc(e.command)}</code><span class="sp"></span>${spin}<span class="res ${label.cls}">${esc(label.text)}</span><time>${clock(new Date(e.at * 1000))}</time></div>
        ${linesHtml(e.lines)}
      </div>`;
  }).join('');
}

// ===== Events =====

async function refresh() {
  await Promise.all([checkStatus(), loadLog()]);
}

document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-action]');
  if (el && !el.disabled && el.dataset.action === 'refresh') refresh();
});

document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });

// ===== Start =====

/** Poll every 10 s, or every 2 s while a command runs. */
function schedulePoll() {
  setTimeout(async () => {
    if (!document.hidden) await refresh();
    schedulePoll();
  }, state.busy ? BUSY_POLL_MS : STATUS_POLL_MS);
}

refresh();
schedulePoll();
