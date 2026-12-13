// PM Agent UI: plain JS, no build step.
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
// Meeting times are stored in UTC; show them in the viewer's time zone.
const localTime = (s, len = 16) => {
  const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(s) ? s : `${s}Z`);
  if (Number.isNaN(d.getTime())) return String(s ?? '').slice(0, len);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`.slice(0, len);
};
const state = { me: null, projectId: null, tab: null, editing: new Set() };

async function api(path, opts = {}) {
  const init = { method: opts.method || (opts.body !== undefined || opts.form ? 'POST' : 'GET'), headers: {} };
  if (opts.form) init.body = opts.form;
  else if (opts.body !== undefined) { init.body = JSON.stringify(opts.body); init.headers['Content-Type'] = 'application/json'; }
  const res = await fetch(path, init);
  if (res.status === 401) { showLogin(); throw new Error('Sign in required'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : data.detail ? JSON.stringify(data.detail) : `Server error (${res.status})`);
  return data;
}
function toast(msg, ms = 3500) { const t = $('#toast'); t.textContent = msg; t.classList.remove('hidden'); clearTimeout(t._h); t._h = setTimeout(() => t.classList.add('hidden'), ms); }
const pill = (text, cls = '') => `<span class="pill ${cls}">${esc(text)}</span>`;
const missing = (v, label = 'Missing') => (v ? esc(v) : `<span class="missing">${label}</span>`);

// ------------------------------------------------------------ auth + shell
function showLogin() { $('#app').classList.add('hidden'); $('#login').classList.remove('hidden'); }
$('#login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  try { await api('/api/login', { body: { email: f.get('email'), password: f.get('password') } }); $('#login-error').textContent = ''; boot(); }
  catch (err) { $('#login-error').textContent = err.message; }
});
$('#logout').onclick = async () => { await api('/api/logout', { body: {} }).catch(() => {}); showLogin(); };
$('#bell').onclick = async () => {
  const p = $('#notif-panel');
  if (!p.classList.contains('hidden')) return p.classList.add('hidden');
  const ns = await api('/api/notifications');
  p.innerHTML = ns.length ? ns.map((n) => `<div class="notif ${n.read_at ? '' : 'unread'}"><div>${esc(n.message)}</div><div class="muted">${esc(n.created_at)} · ${esc(n.delivered_via || 'app')}</div></div>`).join('') : '<div class="empty">No notifications</div>';
  p.classList.remove('hidden');
  await api('/api/notifications/read', { body: {} }); $('#unread').classList.add('hidden');
};
$('#project-select').onchange = (e) => { state.projectId = Number(e.target.value); render(); };

const TABS = {
  pm: [['review', 'Review'], ['meetings', 'Meetings'], ['record', 'Project record'], ['code', 'Code vs Jira'], ['progress', 'Progress'], ['history', 'History'], ['costs', 'Cost & trust'], ['privacy', 'Private meetings']],
  member: [['mine', 'My items'], ['minutes', 'Minutes'], ['progress', 'Progress']],
  sponsor: [['progress', 'Progress']],
};
TABS.admin = [...TABS.pm, ['admin', 'Admin']];

async function boot() {
  try { state.me = await api('/api/me'); } catch { return showLogin(); }
  $('#login').classList.add('hidden'); $('#app').classList.remove('hidden');
  $('#who').textContent = `${state.me.user.name} · ${state.me.user.role}`;
  const u = $('#unread'); u.textContent = state.me.unread; u.classList.toggle('hidden', !state.me.unread);
  const sel = $('#project-select');
  sel.innerHTML = state.me.projects.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join('') || '<option value="">No projects</option>';
  if (!state.me.projects.some((p) => p.id === state.projectId)) state.projectId = state.me.projects[0]?.id || null;
  sel.value = state.projectId || '';
  const tabs = TABS[state.me.user.role];
  if (!tabs.some(([k]) => k === state.tab)) state.tab = tabs[0][0];
  $('#tabs').innerHTML = tabs.map(([k, l]) => `<button data-tab="${k}" class="${k === state.tab ? 'active' : ''}">${l}</button>`).join('');
  $('#tabs').querySelectorAll('button').forEach((b) => (b.onclick = () => { state.tab = b.dataset.tab; boot(); }));
  render();
}

async function render() {
  const v = $('#view');
  if (!state.projectId && state.tab !== 'admin') { v.innerHTML = '<div class="empty">You are not a member of any project yet.</div>'; return; }
  try { await VIEWS[state.tab](v); } catch (e) { v.innerHTML = `<div class="card error">${esc(e.message)}</div>`; }
}

// ------------------------------------------------------------ review queue
const KIND_LABEL = { minutes: 'Minutes', action_item: 'Action item', raid: 'Risk & issue log', change_request: 'Possible change request', status_change: 'Status change', code_mismatch: 'Meeting / code mismatch' };

function sourcesHtml(d) {
  if (!d.sources?.length) return '';
  return `<div class="source">${d.sources.map((l) => `<div><span class="ln">L${l.idx}${l.ts ? ' · ' + esc(l.ts) : ''}</span><span class="sp">${esc(l.speaker || 'Unknown')}:</span> ${esc(l.text)}</div>`).join('')}</div>`;
}
function evidenceHtml(d) {
  if (!d.evidence?.length) return '';
  return `<details open><summary>GitHub evidence (${d.evidence.length})</summary><ul class="evidence">${d.evidence.map((e) => `<li>${pill(e.kind)} ${e.url ? `<a href="${esc(e.url)}" target="_blank" rel="noopener">${esc(e.ref)}</a>` : esc(e.ref)} ${pill(e.state, e.state === 'merged' ? 'ok' : e.state === 'open' ? 'warn' : '')} ${esc(e.title)}</li>`).join('')}</ul></details>`;
}
function fieldsHtml(d) {
  const p = d.payload;
  const dl = (rows) => `<dl class="fields">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
  switch (d.kind) {
    case 'minutes': return `<div>${esc(p.summary)}</div>${p.decisions?.length ? `<div><strong>Decisions</strong><ul>${p.decisions.map((x) => `<li>${esc(x.text)} <span class="muted">(L${x.source_lines.join(', L')})</span></li>`).join('')}</ul></div>` : '<div class="muted">No decisions recorded.</div>'}`;
    case 'action_item': return dl([['Task', esc(p.description)], ['Owner', missing(p.owner_name)], ['Due', p.due_date ? `${esc(p.due_date)} <span class="muted">("${esc(p.due_phrase)}")</span>` : missing(null)], ['Jira', p.existing_issue_key ? `adds to ${esc(p.existing_issue_key)}` : 'creates a new issue']]);
    case 'raid': return dl([['Type', esc(p.type)], ['Title', esc(p.title)], ['Detail', esc(p.description)], ['Severity', pill(p.severity, p.severity === 'high' ? 'bad' : p.severity === 'medium' ? 'warn' : '')], ['Owner', missing(p.owner_name)], ['Status', esc(p.status)], ['Entry', p.update_of_existing_id ? `updates existing entry #${p.update_of_existing_id}` : 'new entry']]);
    case 'change_request': return dl([['Request', esc(p.request)], ['Quote', `"${esc(p.quote)}"`], ['Impact', esc(p.impact)]]);
    case 'status_change': return dl([['Issue', p.issue_key ? esc(p.issue_key) : '<span class="missing">Choose an issue</span>'], ['Change', `${esc(p.current_status || '?')} → <strong>${esc(p.proposed_status)}</strong>`], ['Said', esc(p.statement)], ['Why this issue', esc(p.reasoning)], ...(p.alternatives?.length ? [['Other candidates', esc(p.alternatives.join(', '))]] : [])]);
    case 'code_mismatch': return dl([['Issue', esc(p.issue_key)], ['Problem', esc(p.detail)], ['Jira comment', esc(p.comment)]]);
  }
  return '';
}
function editFormHtml(d) {
  const p = d.payload; const f = [];
  const t = (k, label, v, area) => f.push(`<label>${label}${area ? `<textarea name="${k}">${esc(v)}</textarea>` : `<input name="${k}" value="${esc(v ?? '')}">`}</label>`);
  const s = (k, label, v, opts) => f.push(`<label>${label}<select name="${k}">${opts.map((o) => `<option ${o === v ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select></label>`);
  if (d.kind === 'minutes') { t('summary', 'Summary', p.summary, true); (p.decisions || []).forEach((x, i) => t(`decision_${i}`, `Decision ${i + 1}`, x.text)); }
  if (d.kind === 'action_item') { t('description', 'Task', p.description); t('owner_name', 'Owner (team member name)', p.owner_name); f.push(`<label>Due date<input type="date" name="due_date" value="${esc(p.due_date || '')}"></label>`); t('existing_issue_key', 'Existing Jira issue (blank = create new)', p.existing_issue_key); }
  if (d.kind === 'raid') { s('type', 'Type', p.type, ['risk', 'assumption', 'issue', 'dependency']); t('title', 'Title', p.title); t('description', 'Detail', p.description, true); s('severity', 'Severity', p.severity, ['low', 'medium', 'high']); t('owner_name', 'Owner', p.owner_name); s('status', 'Status', p.status, ['open', 'mitigating', 'closed']); }
  if (d.kind === 'change_request') { t('request', 'Request', p.request); t('quote', 'Quote', p.quote, true); t('impact', 'Impact', p.impact, true); }
  if (d.kind === 'status_change') { t('issue_key', 'Jira issue key', p.issue_key || p.alternatives?.[0] || ''); s('proposed_status', 'New status', p.proposed_status, ['To Do', 'In Progress', 'In Review', 'Done', 'Blocked']); }
  if (d.kind === 'code_mismatch') t('comment', 'Jira comment', p.comment, true);
  return `<form class="edit-form" data-id="${d.id}">${f.join('')}<div class="actions"><button class="primary" type="submit">Save changes</button><button type="button" data-cancel="${d.id}">Cancel</button></div></form>`;
}
function readEdit(form, d) {
  const fd = new FormData(form); const out = {};
  for (const [k, v] of fd.entries()) {
    if (k.startsWith('decision_')) continue;
    const val = typeof v === 'string' ? v.trim() : v;
    out[k] = val === '' ? null : val;
  }
  if (d.kind === 'minutes') out.decisions = (d.payload.decisions || []).map((x, i) => ({ ...x, text: fd.get(`decision_${i}`) || x.text }));
  return out;
}
function draftHtml(d) {
  const decided = ['approved', 'rejected'].includes(d.status);
  const conf = d.confidence != null ? `<span class="pill ${d.confidence >= 0.7 ? 'ok' : d.confidence >= 0.4 ? 'warn' : 'bad'} conf">match ${Math.round(d.confidence * 100)}%</span>` : '';
  const applyPill = d.apply_status === 'applied' ? pill('written to Jira', 'ok') : d.apply_status === 'failed' ? pill('write failed', 'bad') : '';
  const res = d.apply_result?.key ? ` <a href="#" class="muted">${esc(d.apply_result.key)}</a>` : '';
  return `<div class="card draft ${decided ? 'decided' : ''}" id="draft-${d.id}">
    <div>${decided ? '' : `<input type="checkbox" class="pick" value="${d.id}" aria-label="Select draft" ${d.needs_decision ? 'disabled title="Needs your decision first"' : ''}>`}</div>
    <div class="body">
      <div class="row"><span class="kind">${KIND_LABEL[d.kind]}</span>${conf}${d.needs_decision ? pill('needs your decision', 'warn') : ''}${d.status === 'edited' ? pill('edited', 'info') : ''}${d.status === 'approved' ? pill('approved', 'ok') : ''}${d.status === 'rejected' ? pill('rejected') : ''}${applyPill}${res}</div>
      <div class="title">${esc(d.title)}</div>
      ${state.editing.has(d.id) ? editFormHtml(d) : fieldsHtml(d)}
      ${d.warnings?.length ? `<div class="warnings">${d.warnings.map((w) => `<div class="warning">${esc(w)}</div>`).join('')}</div>` : ''}
      ${sourcesHtml(d)}
      ${evidenceHtml(d)}
      ${d.apply_error ? `<div class="warning">Jira write failed: ${esc(d.apply_error)}</div>` : ''}
      <div class="actions">
        ${!decided ? `<button class="primary" data-approve="${d.id}">Approve</button><button data-edit="${d.id}">Edit</button><button class="danger" data-reject="${d.id}">Reject</button>` : ''}
        ${d.apply_status === 'failed' ? `<button class="primary" data-retry="${d.id}">Retry write</button>` : ''}
      </div>
    </div></div>`;
}

const VIEWS = {};
VIEWS.review = async (v) => {
  const filter = state.reviewFilter || 'open';
  const drafts = await api(`/api/projects/${state.projectId}/drafts?status=${filter}`);
  const groups = new Map();
  for (const d of drafts) { const k = d.meeting_id ? `${d.meeting_title} · ${d.meeting_date?.slice(0, 10)}` : 'Code checks (not from a meeting)'; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(d); }
  v.innerHTML = `<div class="row"><h1>Review drafts</h1><div class="spacer"></div>
      <select id="rf">${[['open', 'Waiting for review'], ['failed', 'Failed Jira writes'], ['done', 'Decided'], ['all', 'All']].map(([k, l]) => `<option value="${k}" ${k === filter ? 'selected' : ''}>${l}</option>`).join('')}</select>
      <button id="sel-all">Select all</button><button class="primary" id="approve-sel">Approve selected</button></div>
    <p class="muted">Nothing goes to Jira or to anyone until you approve it. Every draft shows the meeting lines it came from.</p>
    ${drafts.length ? '' : '<div class="card empty">Nothing waiting. New meetings are picked up automatically.</div>'}
    ${[...groups].map(([k, ds]) => `<section class="meeting-group"><div class="row"><h2>${esc(k)}</h2>${pill(`${ds.length} drafts`)}</div>${ds.map(draftHtml).join('')}</section>`).join('')}`;
  $('#rf').onchange = (e) => { state.reviewFilter = e.target.value; render(); };
  $('#sel-all').onclick = () => v.querySelectorAll('.pick:not(:disabled)').forEach((c) => (c.checked = true));
  $('#approve-sel').onclick = async () => {
    const ids = [...v.querySelectorAll('.pick:checked')].map((c) => Number(c.value));
    if (!ids.length) return toast('Select drafts first');
    const btn = $('#approve-sel');
    btn.disabled = true;
    btn.textContent = `Approving ${ids.length}...`;
    toast(`Approving ${ids.length} drafts and writing to Jira...`, 60000);
    let r;
    try { r = await api('/api/drafts/approve-many', { body: { ids } }); } finally { btn.disabled = false; btn.textContent = 'Approve selected'; }
    const failed = r.filter((x) => !x.ok || x.draft?.apply_status === 'failed');
    toast(failed.length ? `${ids.length - failed.length} applied, ${failed.length} need attention` : `${ids.length} approved and written`);
    render();
  };
  const byId = Object.fromEntries(drafts.map((d) => [d.id, d]));
  v.querySelectorAll('[data-approve]').forEach((b) => (b.onclick = async () => {
    b.disabled = true; b.textContent = 'Writing to Jira...';
    try { const d = await api(`/api/drafts/${b.dataset.approve}/approve`, { body: {} }); toast(d.apply_status === 'failed' ? `Approved, but the write failed: ${d.apply_error}` : 'Approved and written'); }
    catch (e) { toast(e.message); }
    render();
  }));
  v.querySelectorAll('[data-reject]').forEach((b) => (b.onclick = async () => { await api(`/api/drafts/${b.dataset.reject}/reject`, { body: { note: '' } }); toast('Rejected'); render(); }));
  v.querySelectorAll('[data-retry]').forEach((b) => (b.onclick = async () => { b.disabled = true; const d = await api(`/api/drafts/${b.dataset.retry}/retry`, { body: {} }); toast(d.apply_status === 'applied' ? 'Written to Jira' : `Still failing: ${d.apply_error}`); render(); }));
  v.querySelectorAll('[data-edit]').forEach((b) => (b.onclick = () => { state.editing.add(Number(b.dataset.edit)); render(); }));
  v.querySelectorAll('[data-cancel]').forEach((b) => (b.onclick = () => { state.editing.delete(Number(b.dataset.cancel)); render(); }));
  v.querySelectorAll('form.edit-form').forEach((f) => (f.onsubmit = async (e) => {
    e.preventDefault(); const id = Number(f.dataset.id);
    try { await api(`/api/drafts/${id}/edit`, { body: readEdit(f, byId[id]) }); state.editing.delete(id); toast('Saved. Approve when ready.'); render(); }
    catch (err) { toast(err.message); }
  }));
};

// ------------------------------------------------------------ meetings
VIEWS.meetings = async (v) => {
  const [ms, unlinked] = await Promise.all([api(`/api/projects/${state.projectId}/meetings`), api('/api/meetings/unlinked')]);
  const statusPill = (s) => pill(s, { drafted: 'ok', failed: 'bad', processing: 'info', ingested: 'info' }[s] || '');
  v.innerHTML = `<div class="row"><h1>Meetings</h1><div class="spacer"></div><button id="poll">Check for new meetings</button></div>
    <p class="muted">Teams meetings with transcripts are picked up automatically. You can also bring in a transcript, a recording, or a Granola / Wispr Flow export.</p>
    <form id="upload" class="card grid cols-2">
      <label>Title <input name="title" required placeholder="Weekly project sync"></label>
      <label>Meeting date and time <input name="started_at" type="datetime-local" required></label>
      <label>Source <select name="source"><option value="upload">Transcript file / paste</option><option value="recording">Recorded audio</option><option value="granola">Granola export</option><option value="wispr">Wispr Flow export</option></select></label>
      <label>Attendees (comma separated) <input name="attendees"></label>
      <label>File (.vtt, .srt, .txt, .md, .json or audio) <input name="file" type="file" accept=".vtt,.srt,.txt,.md,.json,audio/*,video/webm"></label>
      <label>Or paste the transcript <textarea name="transcript" placeholder="Name: what they said"></textarea></label>
      <div class="row"><button class="primary" type="submit">Bring in meeting</button><button type="button" id="rec">Record a meeting</button><span id="rec-status" class="muted"></span></div>
    </form>
    ${unlinked.length ? `<h2>Not linked to a project</h2><table><tr><th>Meeting</th><th>Date</th><th></th></tr>${unlinked.map((m) => `<tr><td>${esc(m.title)}</td><td>${esc(localTime(m.started_at))}</td><td><button data-link="${m.id}">Link to this project</button></td></tr>`).join('')}</table>` : ''}
    <h2>This project</h2>
    ${ms.length ? `<table><tr><th>Meeting</th><th>Date</th><th>Source</th><th>Status</th><th class="num">Drafting time</th><th class="num">Waiting</th><th></th></tr>
      ${ms.map((m) => `<tr><td>${esc(m.title)}${m.error ? `<div class="error">${esc(m.error)}</div>` : ''}</td><td>${esc(localTime(m.started_at))}</td><td>${esc(m.source)}</td><td>${statusPill(m.status)}</td>
        <td class="num">${m.processing_seconds != null ? m.processing_seconds + ' s' : ''}</td><td class="num">${m.waiting}</td>
        <td class="row"><button data-tx="${m.id}">Transcript</button><button data-proc="${m.id}">Re-run</button><button class="danger" data-priv="${m.id}">Mark private</button></td></tr>`).join('')}</table>` : '<div class="card empty">No meetings yet.</div>'}
    <div id="tx"></div>`;
  const now = new Date(); now.setMinutes(now.getMinutes() - now.getTimezoneOffset());
  $('#upload [name=started_at]').value = now.toISOString().slice(0, 16);
  $('#poll').onclick = async () => { const r = await api('/api/poll', { body: {} }); toast(`${r.new_meetings.length} new meeting(s)`); render(); };
  $('#upload').onsubmit = async (e) => {
    e.preventDefault(); const fd = new FormData(e.target);
    if (state.recording) fd.set('file', state.recording, 'recording.webm');
    fd.set('started_at', new Date(fd.get('started_at')).toISOString());
    toast('Bringing in the meeting and drafting updates...', 60000);
    try { const r = await api(`/api/projects/${state.projectId}/meetings/upload`, { form: fd }); state.recording = null; toast(`Meeting added. Drafts will appear in Review shortly.`); render(); poll(r.meeting_ids); }
    catch (err) { toast(err.message); }
  };
  $('#rec').onclick = async (e) => {
    if (state.recorder) { state.recorder.stop(); return; }
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const chunks = []; const rec = new MediaRecorder(stream); state.recorder = rec;
    rec.ondataavailable = (ev) => chunks.push(ev.data);
    rec.onstop = () => { state.recording = new Blob(chunks, { type: 'audio/webm' }); stream.getTracks().forEach((t) => t.stop()); state.recorder = null; e.target.textContent = 'Record a meeting'; $('#rec-status').textContent = 'Recording ready; set the source to "Recorded audio" and bring it in.'; $('#upload [name=source]').value = 'recording'; };
    rec.start(); e.target.textContent = 'Stop recording'; $('#rec-status').textContent = 'Recording...';
  };
  v.querySelectorAll('[data-link]').forEach((b) => (b.onclick = async () => { await api(`/api/meetings/${b.dataset.link}/link`, { body: { project_id: state.projectId } }); toast('Linked; drafting now'); render(); }));
  v.querySelectorAll('[data-proc]').forEach((b) => (b.onclick = async () => { b.disabled = true; b.textContent = 'Drafting...'; try { const r = await api(`/api/meetings/${b.dataset.proc}/process`, { body: {} }); toast(r.ok ? `${r.drafts} drafts in ${r.seconds}s ($${r.cost_usd})` : r.error); } catch (err) { toast(err.message); } render(); }));
  v.querySelectorAll('[data-priv]').forEach((b) => (b.onclick = async () => {
    const series = confirm('Mark the whole recurring series private too? (OK = whole series, Cancel = just this meeting)');
    if (!confirm('This deletes the transcript and all drafts from this meeting, and it will never be read again. Continue?')) return;
    try { await api(`/api/meetings/${b.dataset.priv}/private`, { body: { scope: series ? 'series' : 'meeting' } }); toast('Meeting marked private and removed'); render(); } catch (err) { toast(err.message); }
  }));
  v.querySelectorAll('[data-tx]').forEach((b) => (b.onclick = async () => {
    const t = await api(`/api/meetings/${b.dataset.tx}/transcript`);
    $('#tx').innerHTML = `<h2>Transcript: ${esc(t.meeting.title)}</h2><div class="card transcript">${t.lines.map((l) => `<div><span class="muted">L${l.idx}${l.ts ? ' · ' + esc(l.ts) : ''}</span> <strong>${esc(l.speaker || 'Unknown')}:</strong> ${esc(l.text)}</div>`).join('')}</div>`;
    $('#tx').scrollIntoView({ behavior: 'smooth' });
  }));
};
async function poll(ids) {
  for (let i = 0; i < 60 && ids?.length; i++) {
    await new Promise((r) => setTimeout(r, 3000));
    const ms = await api(`/api/projects/${state.projectId}/meetings`);
    const mine = ms.filter((m) => ids.includes(m.id));
    if (mine.every((m) => ['drafted', 'failed'].includes(m.status))) { toast(mine.some((m) => m.status === 'failed') ? 'Drafting failed; see Meetings' : 'Drafts ready for review'); if (['meetings', 'review'].includes(state.tab)) render(); return; }
  }
}

// ------------------------------------------------------------ project record
VIEWS.record = async (v) => {
  const pid = state.projectId;
  const [items, raid, crs, minutes] = await Promise.all([api(`/api/projects/${pid}/action-items`), api(`/api/projects/${pid}/raid`), api(`/api/projects/${pid}/change-requests`), api(`/api/projects/${pid}/minutes`)]);
  const today = new Date().toISOString().slice(0, 10);
  v.innerHTML = `<h1>Project record</h1><p class="muted">Everything here was approved by the project manager.</p>
    <h2>Action items</h2>${items.length ? `<table><tr><th>Task</th><th>Owner</th><th>Due</th><th>Status</th><th>Jira</th></tr>${items.map((a) => `<tr><td>${esc(a.description)}</td><td>${missing(a.owner_name)}</td><td>${a.due_date ? esc(a.due_date) + (a.status === 'open' && a.due_date < today ? ' ' + pill('overdue', 'bad') : '') : missing(null)}</td><td>${pill(a.status, a.status === 'done' ? 'ok' : '')}</td><td>${esc(a.jira_key || '')}</td></tr>`).join('')}</table>` : '<div class="card empty">None yet</div>'}
    <h2>Risk and issue log</h2>${raid.length ? `<table><tr><th>Type</th><th>Entry</th><th>Severity</th><th>Owner</th><th>Status</th><th>Jira</th></tr>${raid.map((r) => `<tr><td>${esc(r.type)}</td><td><strong>${esc(r.title)}</strong><div class="muted">${esc(r.description)}</div></td><td>${pill(r.severity, r.severity === 'high' ? 'bad' : r.severity === 'medium' ? 'warn' : '')}</td><td>${missing(r.owner_name)}</td><td>${esc(r.status)}</td><td>${esc(r.jira_key || '')}</td></tr>`).join('')}</table>` : '<div class="card empty">Empty</div>'}
    <h2>Change requests</h2>${crs.length ? `<table><tr><th>Request</th><th>Quote</th><th>Impact</th><th>Status</th><th>Jira</th></tr>${crs.map((c) => `<tr><td>${esc(c.request)}</td><td>"${esc(c.quote)}"</td><td>${esc(c.impact)}</td><td>${esc(c.status)}</td><td>${esc(c.jira_key || '')}</td></tr>`).join('')}</table>` : '<div class="card empty">None</div>'}
    <h2>Minutes</h2>${minutesHtml(minutes)}`;
};
const minutesHtml = (minutes) => minutes.length ? minutes.map((m) => `<div class="card" style="margin-bottom:.6rem"><h3>${esc(m.title)} <span class="muted">${esc(localTime(m.started_at, 10))}</span></h3><p>${esc(m.summary)}</p>${m.decisions.length ? `<ul>${m.decisions.map((d) => `<li>${esc(d.text)}</li>`).join('')}</ul>` : ''}</div>`).join('') : '<div class="card empty">No approved minutes yet</div>';
VIEWS.minutes = async (v) => { v.innerHTML = `<h1>Minutes</h1>${minutesHtml(await api(`/api/projects/${state.projectId}/minutes`))}`; };

// ------------------------------------------------------------ team member
VIEWS.mine = async (v) => {
  const r = await api(`/api/projects/${state.projectId}/my-items`);
  const today = new Date().toISOString().slice(0, 10);
  const rows = [...r.action_items.map((a) => ({ key: a.jira_key, title: a.description, due: a.due_date, done: a.status === 'done', status: a.status })),
    ...r.jira_issues.map((i) => ({ key: i.key, title: i.summary, due: i.due_date, done: i.status_category === 'done', status: i.status }))];
  v.innerHTML = `<h1>My items</h1><p class="muted">Tap to update. Changes go straight to Jira.</p>
    ${rows.length ? `<div class="grid">${rows.map((x) => `<div class="card row"><div style="flex:1"><strong>${esc(x.title)}</strong><div class="muted">${esc(x.key || 'not in Jira')} · due ${x.due ? esc(x.due) : 'not set'} ${!x.done && x.due && x.due < today ? pill('overdue', 'bad') : ''}</div></div>${pill(x.status, x.done ? 'ok' : '')}
      ${x.key ? `<button data-k="${esc(x.key)}" data-s="In Progress">Started</button><button class="primary" data-k="${esc(x.key)}" data-s="Done">Done</button>` : ''}</div>`).join('')}</div>` : '<div class="card empty">Nothing assigned to you.</div>'}`;
  v.querySelectorAll('[data-k]').forEach((b) => (b.onclick = async () => { b.disabled = true; try { await api(`/api/projects/${state.projectId}/my-items/status`, { body: { key: b.dataset.k, status: b.dataset.s } }); toast(`${b.dataset.k} → ${b.dataset.s}`); } catch (e) { toast(e.message); } render(); }));
};

// ------------------------------------------------------------ progress (sponsor view)
VIEWS.progress = async (v) => {
  const o = await api(`/api/projects/${state.projectId}/overview`);
  const f = o.forecast;
  const health = { on_track: ['On track', 'ok'], at_risk: ['At risk', 'warn'], late: ['Late', 'bad'], done: ['Done', 'ok'], unknown: ['Not enough data', ''] }[f.health];
  v.innerHTML = `<div class="row"><h1>${esc(o.project.name)}</h1>${pill(health[0], health[1])}<div class="spacer"></div>${['pm', 'admin'].includes(state.me.user.role) ? '<button id="sync">Sync Jira and GitHub now</button>' : ''}</div>
    <div class="grid cols-4">
      <div class="card stat"><div class="num">${f.percent_complete}%</div><div class="lbl">complete (${f.done} of ${f.total} Jira issues)</div><div class="bar"><span style="width:${f.percent_complete}%"></span></div></div>
      <div class="card stat"><div class="num">${f.projected_finish || '—'}</div><div class="lbl">forecast finish${f.target_date ? ` · target ${esc(f.target_date)}` : ''}</div></div>
      <div class="card stat"><div class="num">${f.throughput_per_week}</div><div class="lbl">issues finished per week (last 2 weeks)</div></div>
      <div class="card stat"><div class="num">${f.overdue.length}</div><div class="lbl">overdue items</div></div>
    </div>
    ${o.waiting_drafts != null ? `<p class="muted">${o.waiting_drafts} drafts waiting for review${o.failed_writes ? `, ${o.failed_writes} failed Jira writes` : ''}.</p>` : ''}
    ${f.overdue.length ? `<h2>Overdue</h2><table><tr><th>Item</th><th>Due</th><th>Owner</th></tr>${f.overdue.map((x) => `<tr><td>${esc(x.key || '')} ${esc(x.summary)}</td><td>${esc(x.due)}</td><td>${missing(x.assignee)}</td></tr>`).join('')}</table>` : ''}
    ${o.high_risks.length ? `<h2>High risks</h2><table><tr><th>Entry</th><th>Status</th></tr>${o.high_risks.map((r) => `<tr><td>${esc(r.type)}: ${esc(r.title)}</td><td>${esc(r.status)}</td></tr>`).join('')}</table>` : ''}
    <h2>Recent decisions</h2>${o.recent_decisions.length ? o.recent_decisions.map((m) => `<div class="card" style="margin-bottom:.5rem"><strong>${esc(m.meeting)}</strong> <span class="muted">${esc(m.date)}</span><ul>${m.decisions.map((d) => `<li>${esc(d.text)}</li>`).join('')}</ul></div>`).join('') : '<div class="card empty">None yet</div>'}
    <p class="muted">Open change requests: ${o.open_change_requests}. Last sync: ${o.sync.map((s) => `${esc(s.system)} ${esc(s.synced_at)}${s.error ? ' (error)' : ''}`).join(', ') || 'never'}.</p>`;
  const s = $('#sync'); if (s) s.onclick = async () => { s.disabled = true; s.textContent = 'Syncing...'; const r = await api(`/api/projects/${state.projectId}/sync`, { body: {} }); toast(`Jira: ${r.jira}, GitHub: ${r.github}, mismatches: ${r.mismatch_drafts}, alerts: ${r.alerts.length}`); render(); };
};

// ------------------------------------------------------------ code vs jira
VIEWS.code = async (v) => {
  const r = await api(`/api/projects/${state.projectId}/code`);
  const byKey = {}; r.activity.forEach((a) => a.jira_keys.forEach((k) => (byKey[k] ||= []).push(a)));
  v.innerHTML = `<h1>Code vs Jira</h1><p class="muted">Pull requests, commits and issues linked to Jira by issue key in the title, branch or message.</p>
    <table><tr><th>Jira issue</th><th>Status</th><th>Assignee</th><th>GitHub</th></tr>${r.jira.map((i) => {
      const acts = byKey[i.key] || []; const openPr = acts.some((a) => a.kind === 'pr' && a.state === 'open'); const merged = acts.some((a) => a.kind === 'pr' && a.state === 'merged');
      const flag = i.status_category === 'done' && openPr && !merged ? pill('Jira done, PR open', 'bad') : i.status_category === 'new' && merged ? pill('PR merged, Jira not started', 'warn') : '';
      return `<tr><td><strong>${esc(i.key)}</strong> ${esc(i.summary)} ${flag}</td><td>${pill(i.status, i.status_category === 'done' ? 'ok' : '')}</td><td>${esc(i.assignee || '')}</td><td>${acts.slice(0, 6).map((a) => `<div>${pill(a.kind)} <a href="${esc(a.url)}" target="_blank" rel="noopener">${esc(a.ref)}</a> ${pill(a.state, a.state === 'merged' ? 'ok' : a.state === 'open' ? 'warn' : '')} ${esc(a.title.slice(0, 70))}</div>`).join('') || '<span class="muted">no activity</span>'}</td></tr>`;
    }).join('')}</table>`;
};

// ------------------------------------------------------------ history, costs, privacy
VIEWS.history = async (v) => {
  const h = await api(`/api/projects/${state.projectId}/history`);
  const diff = (o, f) => { if (!o || !f) return ''; const ks = Object.keys(f).filter((k) => JSON.stringify(o[k]) !== JSON.stringify(f[k])); return ks.map((k) => `<div><span class="muted">${esc(k)}:</span> <s>${esc(JSON.stringify(o[k]))}</s> → ${esc(JSON.stringify(f[k]))}</div>`).join(''); };
  v.innerHTML = `<h1>Change history</h1><p class="muted">Original draft, every edit, who approved it and when, and what was written.</p>
    <table><tr><th>When</th><th>Draft</th><th>Action</th><th>By</th><th>Detail</th></tr>${h.map((x) => `<tr><td>${esc(x.at)}</td><td>${esc(KIND_LABEL[x.kind])}: ${esc(x.title)}</td><td>${pill(x.action, { approved: 'ok', applied: 'ok', rejected: '', edited: 'info', apply_failed: 'bad' }[x.action] || '')}</td><td>${esc(x.actor || 'agent')}</td><td>${x.action === 'edited' ? diff(x.original, x.final) : esc(x.note || '')}</td></tr>`).join('')}</table>`;
};
VIEWS.costs = async (v) => {
  const m = await api(`/api/projects/${state.projectId}/metrics`);
  v.innerHTML = `<h1>Cost and trust</h1>
    <div class="grid cols-4">
      <div class="card stat"><div class="num">$${m.project_cost_usd.toFixed(2)}</div><div class="lbl">AI cost for this project</div></div>
      <div class="card stat"><div class="num">${m.approved_without_edits_pct ?? '—'}${m.approved_without_edits_pct != null ? '%' : ''}</div><div class="lbl">drafts approved without edits (${m.approved_without_edits} of ${m.approved})</div></div>
      <div class="card stat"><div class="num">${m.decided}</div><div class="lbl">drafts decided</div></div>
      <div class="card stat"><div class="num">${(m.input_tokens / 1000).toFixed(1)}k / ${(m.output_tokens / 1000).toFixed(1)}k</div><div class="lbl">tokens in / out</div></div>
    </div>
    <h2>Per meeting</h2><table><tr><th>Meeting</th><th>Status</th><th class="num">Drafting time</th><th class="num">Transcript to record</th><th class="num">AI cost</th></tr>
    ${m.meetings.map((x) => `<tr><td>${esc(x.title)} <span class="muted">${esc(localTime(x.started_at, 10))}</span></td><td>${esc(x.status)}</td><td class="num">${x.processing_seconds != null ? x.processing_seconds + ' s' : ''}</td><td class="num">${x.minutes_to_record != null ? x.minutes_to_record + ' min' : x.waiting ? `${x.waiting} waiting` : ''}</td><td class="num">$${x.cost_usd.toFixed(3)}</td></tr>`).join('')}</table>`;
};
VIEWS.privacy = async (v) => {
  const rules = await api('/api/private-rules');
  v.innerHTML = `<h1>Private meetings</h1><p class="muted">Private meetings are never read or stored. Rules are checked before any transcript is fetched.</p>
    <form id="rule" class="card row"><select name="kind"><option value="title">Title contains</option><option value="series">Recurring series id / join link</option><option value="meeting">Meeting id</option></select><input name="value" required placeholder="e.g. 1:1, HR, Board" style="flex:1"><button class="primary">Add rule</button></form>
    <h2>Rules</h2>${rules.length ? `<table><tr><th>Kind</th><th>Value</th><th>Added by</th><th></th></tr>${rules.map((r) => `<tr><td>${esc(r.kind)}</td><td>${esc(r.value)}</td><td>${esc(r.created_by_name || '')} ${esc(r.created_at)}</td><td><button class="danger" data-del="${r.id}">Remove</button></td></tr>`).join('')}</table>` : '<div class="card empty">No rules yet</div>'}`;
  $('#rule').onsubmit = async (e) => { e.preventDefault(); const fd = new FormData(e.target); await api('/api/private-rules', { body: { kind: fd.get('kind'), value: fd.get('value') } }); render(); };
  v.querySelectorAll('[data-del]').forEach((b) => (b.onclick = async () => { await api(`/api/private-rules/${b.dataset.del}`, { method: 'DELETE' }); render(); }));
};

// ------------------------------------------------------------ admin
VIEWS.admin = async (v) => {
  const [st, users, projects] = await Promise.all([api('/api/admin/status'), api('/api/admin/users'), api('/api/admin/projects')]);
  const conn = (n, s) => `<div class="card"><h3>${n} ${s.connected ? pill('MCP connected', 'ok') : pill('not connected', 'bad')} ${s.configured === false ? pill('credentials missing', 'warn') : ''}</h3><div class="muted">${(s.tools || []).join(', ') || esc(s.error || '')}</div></div>`;
  v.innerHTML = `<h1>Admin</h1>
    <h2>Connected systems</h2><div class="grid cols-2">${conn('Jira', st.jira)}${conn('GitHub', st.github)}${conn('Meetings', st.meetings)}
      <div class="card"><h3>Meeting sources and AI</h3><div>Teams transcripts: ${st.meetings.teams_configured ? pill('on', 'ok') : pill('off')} · Teams notifications: ${st.meetings.teams_webhook ? pill('on', 'ok') : pill('off')} · Audio transcription: ${st.meetings.audio_transcription ? pill('on', 'ok') : pill('off')}</div><div class="muted">AI provider: ${esc(st.llm.provider)} / ${esc(st.llm.model)}</div></div></div>
    <h2>Projects</h2>${projects.map((p) => projectForm(p, users)).join('')}${projectForm({}, users)}
    <h2>People</h2><table><tr><th>Name</th><th>Email</th><th>Role</th><th>Jira account</th><th>GitHub</th><th>Also called</th></tr>${users.map((u) => `<tr><td>${esc(u.name)}</td><td>${esc(u.email)}</td><td>${esc(u.role)}</td><td>${esc(u.jira_account_id || '')}</td><td>${esc(u.github_login || '')}</td><td>${esc(u.aliases || '')}</td></tr>`).join('')}</table>
    <form id="user" class="card grid cols-2" style="margin-top:.8rem"><h3>Add or update a person</h3><span></span>
      <label>Name<input name="name" required></label><label>Email<input name="email" type="email" required></label>
      <label>Role<select name="role"><option>member</option><option>pm</option><option>sponsor</option><option>admin</option></select></label><label>Password<input name="password" type="password" required></label>
      <label>Jira account id<input name="jira_account_id"></label><label>GitHub login<input name="github_login"></label>
      <label>Other names used in meetings<input name="aliases" placeholder="Sam, Sammy"></label><div><button class="primary">Save person</button></div></form>`;
  v.querySelectorAll('form.project').forEach((f) => (f.onsubmit = async (e) => {
    e.preventDefault(); const fd = new FormData(f); const body = Object.fromEntries([...fd.entries()].filter(([k]) => k !== 'member_ids'));
    body.member_ids = fd.getAll('member_ids').map(Number); if (f.dataset.id) body.id = Number(f.dataset.id);
    await api('/api/admin/projects', { body }); toast('Project saved'); boot();
  }));
  $('#user').onsubmit = async (e) => { e.preventDefault(); await api('/api/admin/users', { body: Object.fromEntries(new FormData(e.target)) }); toast('Saved'); render(); };
};
function projectForm(p, users) {
  const mem = new Set((p.members || []).map((m) => m.id));
  return `<form class="card grid cols-2 project" data-id="${p.id || ''}" style="margin-bottom:.8rem"><h3>${p.id ? esc(p.name) : 'New project'}</h3><span></span>
    <label>Name<input name="name" value="${esc(p.name || '')}" required></label><label>Jira project key<input name="jira_project_key" value="${esc(p.jira_project_key || '')}"></label>
    <label>GitHub repository (owner/name)<input name="github_repo" value="${esc(p.github_repo || '')}"></label><label>Meeting titles containing (comma separated)<input name="meeting_keywords" value="${esc(p.meeting_keywords || '')}"></label>
    <label>Start date<input type="date" name="start_date" value="${esc(p.start_date || '')}"></label><label>Target date<input type="date" name="target_date" value="${esc(p.target_date || '')}"></label>
    <label>Agreed scope (one deliverable per line)<textarea name="agreed_scope">${esc(p.agreed_scope || '')}</textarea></label>
    <label>Members<select name="member_ids" multiple size="6">${users.map((u) => `<option value="${u.id}" ${mem.has(u.id) ? 'selected' : ''}>${esc(u.name)} (${esc(u.role)})</option>`).join('')}</select></label>
    <div><button class="primary">${p.id ? 'Save project' : 'Create project'}</button></div></form>`;
}

boot();
