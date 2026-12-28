"""On-demand, authenticated evidence review for the shared-service shell."""

STYLE = """
#evidence-dialog{width:min(64rem,96vw);max-width:96vw}
#evidence-content{display:grid;gap:12px;overflow-wrap:anywhere}
#evidence-content pre{white-space:pre-wrap;max-height:28rem;overflow:auto}
#evidence-content details summary{cursor:pointer;display:flex;align-items:center;
justify-content:space-between;gap:8px;list-style:none}
#evidence-content details summary::-webkit-details-marker{display:none}
#evidence-content .ev-summary-title{font:500 13px/1.4 var(--op-mono);color:var(--op-ink)}
#evidence-tools{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
#evidence-query{min-width:10rem;flex:1}
#evidence-context{white-space:normal}
"""

HTML = """
<dialog class="op-dialog wb-evidence" id="evidence-dialog">
<div class="wb-drawer-head"><div class="wb-drawer-heading">
<h2>Campaign evidence</h2><p id="evidence-context" class="op-meta"></p></div>
<button type="button" class="op-button" id="evidence-close">Close</button></div>
<div class="wb-drawer-body">
<p>Full stored records, loaded on demand. Missing provenance is not reconstructed.
Reports are bounded previews; this view pages through the underlying evidence.</p>
<div id="evidence-tools">
<button type="button" class="op-button" id="evidence-trials">Trials &amp; attempts</button>
<button type="button" class="op-button" id="evidence-events">Events</button>
<button type="button" class="op-button" id="evidence-summary">Run summary &amp; files</button>
<input id="evidence-query" class="op-input" aria-label="Search evidence"
placeholder="Candidate ID, alias, or trial search">
<button type="button" class="op-button" id="evidence-search">Search</button>
</div>
<p id="evidence-status" role="status"></p>
<div id="evidence-content"></div>
<button type="button" class="op-button" id="evidence-more" hidden>Load more</button>
</div></dialog>
"""

SCRIPT = r"""
(() => {
  const dialog = document.querySelector('#evidence-dialog');
  const content = document.querySelector('#evidence-content');
  const note = document.querySelector('#evidence-status');
  const query = document.querySelector('#evidence-query');
  const more = document.querySelector('#evidence-more');
  let epoch = 0;
  let owner = null;
  let continuation = null;
  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function makeCopyButton(getText, label = 'Copy') {
    const btn = el('button', label, 'wb-copy-btn');
    btn.type = 'button';
    btn.title = 'Copy to clipboard';
    btn.addEventListener('click', event => {
      event.preventDefault();
      event.stopPropagation();
      const raw = typeof getText === 'function' ? getText() : String(getText || '');
      if (!raw) return;
      shellCopyText(raw).then(ok => {
        if (!ok) return;
        btn.dataset.copied = 'true';
        btn.textContent = 'Copied';
        clearTimeout(btn._t);
        btn._t = setTimeout(() => {
          delete btn.dataset.copied;
          btn.textContent = label;
        }, 1400);
      });
    });
    return btn;
  }
  function textBlock(label, text, open = false, cls = 'op-log') {
    const details = el('details');
    details.open = open;
    const sum = el('summary');
    sum.append(el('span', label, 'ev-summary-title'), makeCopyButton(() => text));
    details.append(sum, el('pre', text, cls));
    return details;
  }
  function jsonBlock(label, value, open = false) {
    const formatted = JSON.stringify(value, null, 2);
    return textBlock(label, formatted, open, 'op-log');
  }
  function start(clear = true) {
    const n = ++epoch;
    owner = {project: projectId, campaign: activeCampaignId};
    continuation = null;
    more.hidden = true;
    if (clear) content.replaceChildren();
    note.textContent = 'Loading…';
    document.querySelector('#evidence-context').textContent =
      owner.project + ' / ' + owner.campaign;
    return n;
  }
  function current(n) {
    return epoch === n && owner && owner.project === projectId &&
      owner.campaign === activeCampaignId && dialog.open;
  }
  function path() { return campaignBase(owner.campaign); }
  async function guarded(n, fn) {
    try { await fn(); }
    catch (error) {
      if (current(n)) { note.textContent = error.message; more.disabled = false; }
    }
  }
  function pageMore(n, fn) {
    if (!current(n)) return;
    continuation = fn;
    more.hidden = !fn;
    more.disabled = false;
  }
  function show() {
    if (!token || !projectId || !activeCampaignId) return false;
    closeSettings();
    if (!dialog.open) dialog.showModal();
    return true;
  }
  async function candidate(identifier) {
    if (!show()) return;
    const n = start();
    query.value = identifier;
    await guarded(n, async () => {
      const data = await read(path() + '/candidate?' +
        new URLSearchParams({identifier}));
      if (!current(n)) return;
      const diffText = data?.candidate?.diff;
      if (typeof diffText === 'string' && diffText.trim()) {
        content.append(textBlock('Unified diff', diffText, true, 'wb-diff'));
      }
      content.append(jsonBlock('Full candidate payload', data, !diffText));
      const related = el('button', 'Show matching trials & attempts', 'op-button');
      related.type = 'button';
      related.addEventListener('click', () => trials());
      content.append(related);
      note.textContent = 'Exact stored candidate. See matching trials for execution receipts.';
    });
  }
  async function attempts(trialId, cursor = null, n = start()) {
    await guarded(n, async () => {
      const params = new URLSearchParams({limit: '25'});
      if (cursor) params.set('cursor', cursor);
      const data = await read(path() + '/trials/' + encodeURIComponent(trialId) +
        '/evidence?' + params);
      if (!current(n)) return;
      if (!cursor) {
        const diffText = data?.candidate?.diff;
        if (typeof diffText === 'string' && diffText.trim()) {
          content.append(textBlock('Unified diff', diffText, true, 'wb-diff'));
        }
        content.append(jsonBlock('Trial', data.trial),
          jsonBlock('Full candidate (diff, parameters, recorded provenance)', data.candidate));
      }
      for (const attempt of data.attempts || []) {
        content.append(jsonBlock('Attempt ' + (attempt.attempt_id || attempt.id || '') +
          ' · ' + (attempt.observation?.status || attempt.status || attempt.state || 'active'),
          attempt, true));
      }
      note.textContent = 'Trial ' + trialId + ' · ' + data.total + ' stored attempts';
      pageMore(n, data.next_cursor ? () => attempts(trialId, data.next_cursor, n) : null);
    });
  }
  async function trials(cursor = null, n = start(), filter = query.value.trim()) {
    await guarded(n, async () => {
      const params = new URLSearchParams({limit: '25', q: filter});
      if (cursor) params.set('cursor', cursor);
      const data = await read(path() + '/trials?' + params);
      if (!current(n)) return;
      for (const trial of data.trials || []) {
        const card = el('section', undefined, 'op-panel');
        const id = trial.trial_id;
        const c = trial.candidate || {};
        card.append(el('h3', trial.candidate_alias || c.candidate_id || id));
        card.append(el('p', id + ' · ' + (trial.status || 'unknown'), 'op-meta'));
        const inspect = el('button', 'Inspect all attempts & full result', 'op-button');
        inspect.type = 'button';
        inspect.addEventListener('click', () => attempts(id));
        card.append(inspect, jsonBlock('Full trial row', trial));
        content.append(card);
      }
      note.textContent = data.total + ' matching trials · records loaded in pages of 25';
      pageMore(n, data.next_cursor ? () => trials(data.next_cursor, n, filter) : null);
    });
  }
  async function events(after = 0, campaignAfter = 0, n = start()) {
    await guarded(n, async () => {
      const data = await read(path() + '/events?' +
        new URLSearchParams({limit: '25', after: String(after),
          campaign_after: String(campaignAfter)}));
      if (!current(n)) return;
      const life = data.lifecycle || {};
      const camp = data.campaign || {};
      for (const [label, stream] of [['Service lifecycle', life], ['Campaign', camp]]) {
        for (const item of stream.items || []) {
          content.append(jsonBlock(label + ' · ' + (item.kind || 'event') +
            ' · ' + item.id, item));
        }
      }
      note.textContent = 'Stored lifecycle and campaign events; expand a row for its full payload.';
      const nextLife = life.next_after ?? life.next_cursor;
      const nextCamp = camp.next_after ?? camp.next_cursor;
      pageMore(n, nextLife != null || nextCamp != null
        ? () => events(nextLife ?? (life.items?.at(-1)?.id ?? after),
            nextCamp ?? (camp.items?.at(-1)?.id ?? campaignAfter), n) : null);
    });
  }
  async function summary() {
    const n = start();
    await guarded(n, async () => {
      for (const [label, suffix] of [['Campaign & provenance', ''],
          ['Recorded result', '/result'], ['Snapshot', '/snapshot'],
          ['Budget & usage', '/budget'], ['Artifact inventory', '/artifacts']]) {
        const data = await read(path() + suffix);
        if (!current(n)) return;
        content.append(jsonBlock(label, data));
      }
      note.textContent = 'Stored run evidence. Preview omissions are disclosed in the snapshot.';
    });
  }
  function close() {
    ++epoch;
    owner = null;
    continuation = null;
    content.replaceChildren();
    query.value = '';
    if (dialog.open) dialog.close();
  }
  document.querySelector('#evidence-open')?.addEventListener('click', () => {
    if (show()) { query.value = ''; trials(); }
  });
  document.querySelector('#evidence-close').addEventListener('click', close);
  document.querySelector('#evidence-trials').addEventListener('click', () => trials());
  document.querySelector('#evidence-events').addEventListener('click', () => events());
  document.querySelector('#evidence-summary').addEventListener('click', () => summary());
  document.querySelector('#evidence-search').addEventListener('click', () => trials());
  query.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); trials(); }
  });
  more.addEventListener('click', () => {
    if (!continuation) return;
    more.disabled = true;
    continuation();
  });
  dialog.addEventListener('cancel', close);
  dialog.addEventListener('click', event => { if (event.target === dialog) close(); });
  window.addEventListener('swarm-context-change', close);
  disconnectBtn.addEventListener('click', close);
  window.addEventListener('message', event => {
    if (event.source !== frame?.contentWindow) return;
    if (event.data?.type === 'swarm-evidence' &&
        typeof event.data.candidate_id === 'string' && event.data.candidate_id &&
        event.data.candidate_id.length <= 200) {
      candidate(event.data.candidate_id);
    } else if (event.data?.type === 'swarm-trial-evidence' &&
        typeof event.data.trial_id === 'string' && event.data.trial_id &&
        event.data.trial_id.length <= 200) {
      if (show()) attempts(event.data.trial_id);
    }
  });
})();
"""
