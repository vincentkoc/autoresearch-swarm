// Shared-service browser contract; synthetic data only, no live credentials.
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {writeFileSync} from 'node:fs';

// The synthetic demo's trials in insertion order: two early pending trials, then one per
// scored candidate. Searched like the service: trial ID, candidate ID or alias substring.
function syntheticTrials(count, url) {
  const q = (url.searchParams.get('q') || '').toLowerCase();
  const rows = ['failed', 'unscored', ...Array.from({length: count}, (_, i) => String(i))]
    .map(suffix => ({trial_id: 'synthetic-run-A-trial-' + suffix,
      candidate_id: 'synthetic-run-A-candidate-' + suffix, candidate_alias: suffix,
      status: /^\d/.test(suffix) ? 'completed' : 'pending',
      observed_status: /^\d/.test(suffix) ? 'ok' : null, score: null,
      candidate: {candidate_id: 'synthetic-run-A-candidate-' + suffix}}))
    .filter(row => !q || [row.trial_id, row.candidate_id, row.candidate_alias]
      .some(text => text.toLowerCase().includes(q)));
  return {trials: rows, total: rows.length, next_cursor: null};
}

export async function serviceReviewSmoke(cdp, shell, report, waitUntil) {
  const requests = [];
  let pageTwoFailures = 1;
  let holdEvidence = false;
  let pendingEvidence = null;
  const fullDiff = '--- a/target.py\n+++ b/target.py\n' + '+full diff line\n'.repeat(1000);
  const server = createServer((req, res) => {
    const u = new URL(req.url, 'http://localhost');
    if (u.pathname === '/') return res.end(shell);
    if (req.headers.authorization !== 'Bearer synthetic-admin-token') {
      res.writeHead(401); return res.end();
    }
    requests.push(u.pathname + u.search);
    res.setHeader('Content-Type', 'application/json');
    const send = data => res.end(JSON.stringify(data));
    if (u.pathname === '/v1/projects') return send({projects: [
      {project_id:'alpha'}, {project_id:'beta'},
    ]});
    // List and detail share the service's public campaign view.
    const now = Date.now() / 1000;
    const campaigns = [{campaign_id:'new-replay',runtime_state:'completed',
      desired_state:'completed',summary:{trials:2,confirmed_score:0.867901},
      updated_at:now - (27 * 3600 + 120)},
      {campaign_id:'old-baseline',runtime_state:'failed',desired_state:'failed',
        request:{max_trials:12},updated_at:now - 300}];
    if (/\/campaigns$/.test(u.pathname)) return send({items:campaigns,next_cursor:null});
    const detail = campaigns.find(c => u.pathname.endsWith('/campaigns/' + c.campaign_id));
    if (detail) return send(detail);
    if (u.pathname.endsWith('/snapshot')) return send({
      campaign_revision:'fixed',meter:{trials:2},observed_cohorts:[],
    });
    if (u.pathname.endsWith('/report')) {
      res.setHeader('Content-Type','text/html'); return res.end(report);
    }
    if (u.pathname.endsWith('/events')) {
      const page = Number(u.searchParams.get('campaign_after') || 0);
      return send({lifecycle:{items:[],next_cursor:null},
        campaign:{items:[{id:page ? 26:1,kind:page ? 'second-page-event':'recorded-result',
          payload:'<img src=x onerror=alert(1)>'}],next_cursor:page ? null:1}});
    }
    if (u.pathname.endsWith('/candidate')) return send({
      campaign_id:'new-replay',candidate_id:'candidate-1',candidate_alias:'clear-test-candidate',
      candidate:{candidate_id:'candidate-1',diff:fullDiff,source_revision:'synthetic-revision'},
    });
    if (u.pathname.endsWith('/trials')) {
      const second = u.searchParams.has('cursor');
      if (second && pageTwoFailures-- > 0) { res.writeHead(503); return send({detail:'Retry page'}); }
      return send({
        trials:[{trial_id:second ? 'trial-2':'trial-1',candidate_alias:second ? 'second-candidate':'clear-test-candidate',
          status:'completed',candidate:{candidate_id:second ? 'candidate-2':'candidate-1',diff:fullDiff}}],
        total:2,next_cursor:second ? null:'trial-page-2',
      });
    }
    if (u.pathname.endsWith('/evidence')) {
      const respond = () => send({
      campaign_id:'new-replay',trial_id:'trial-1',
      candidate:{candidate_id:'candidate-1',diff:fullDiff},
      trial:{trial_id:'trial-1'},
      attempts:[{attempt_id:'attempt-1',number:1,observation:{status:'failed',
        error:'complete diagnostic sentinel',feedback:{metric_13:13}}}],
      total:1,next_cursor:null,
      });
      if (holdEvidence) { pendingEvidence = respond; return; }
      return respond();
    }
    if (u.pathname.endsWith('/artifacts')) return send({items:[]});
    return send({runtime_state:'completed',desired_state:'completed'});
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  try {
    const nav = await cdp.send('Page.navigate',{
      url:'http://127.0.0.1:'+server.address().port+'/',
    });
    await waitUntil(() => cdp.loaded.has(nav.loaderId),'Service shell load');
    await cdp.evaluate(`document.querySelector('#token').value='synthetic-admin-token';
      document.querySelector('form').requestSubmit()`);
    await waitUntil(() => cdp.evaluate(
      "!document.querySelector('iframe').hidden && document.querySelector('#status').textContent.includes('2 trials')"),
      'Service login and report');
    assert.equal(await cdp.evaluate("document.querySelector('#workspace-camp').textContent"),'new-replay');
    assert.equal(await cdp.evaluate("document.querySelector('#workspace-proj').textContent"),'alpha / ');
    assert.ok(requests.some(p => p.includes('order=newest')));
    const embedded = await waitUntil(async () => {
      const {targetInfos} = await cdp.send('Target.getTargets');
      return targetInfos.find(t => t.type==='iframe');
    },'Service report frame');
    const {sessionId} = await cdp.send('Target.attachToTarget',{
      targetId:embedded.targetId,flatten:true,
    });
    await cdp.send('Runtime.enable',{},sessionId);
    for (const width of [1440,390,320]) {
      await cdp.send('Emulation.setDeviceMetricsOverride',{
        width,height:900,deviceScaleFactor:1,mobile:width<760,
      });
      // Compact header: workspace trigger and Settings stay hittable without overflow.
      assert.ok(await cdp.evaluate(`(() => {
        const bar=document.querySelector('#shell-bar');
        return bar.scrollWidth <= bar.clientWidth + 1 &&
          ['#workspace-open','#settings-open'].every(selector => {
            const node=document.querySelector(selector);
            const r=node.getBoundingClientRect();
            const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
            return r.width>=28 && r.height>=28 && r.left>=0 && r.right<=innerWidth &&
              (hit===node || node.contains(hit));
          });
      })()`),'Compact header controls at '+width);
      await cdp.evaluate("document.querySelector('#workspace-open').click()");
      await waitUntil(() => cdp.evaluate("document.querySelector('#workspace-drawer').open"),
        'Workspace drawer at '+width);
      const ws=await cdp.evaluate(`(async () => {
        const drawer=document.querySelector('#workspace-drawer');
        await Promise.all(drawer.getAnimations().map(a => a.finished.catch(() => {})));
        const d=drawer.getBoundingClientRect();
        const rows=[...document.querySelectorAll('#campaign-list .wb-camp-item')];
        const first=rows[0].getBoundingClientRect();
        const hit=document.elementFromPoint(first.left+first.width/2,first.top+first.height/2);
        return {inView:d.left>=-1 && d.right<=innerWidth+1 && d.top>=-1 && d.bottom<=innerHeight+1,
          rows:rows.map(r => r.textContent), current:rows[0].getAttribute('aria-current'),
          states:rows.map(r => r.querySelector('.wb-state-sq').dataset.state),
          projects:[...document.querySelectorAll('#project-picker option')].map(o => o.value),
          picked:document.querySelector('#project-picker').value,
          hittable:rows[0]===hit || rows[0].contains(hit)};
      })()`);
      assert.ok(ws.inView && ws.hittable, 'Workspace drawer fits and is hittable at '+width);
      assert.deepEqual(ws.projects,['alpha','beta']);
      assert.equal(ws.picked,'alpha');
      assert.deepEqual(ws.states,['completed','failed']);
      assert.equal(ws.current,'true');
      assert.ok(ws.rows[0].includes('2 trials') && ws.rows[0].includes('best 0.8679'), ws.rows[0]);
      assert.ok(ws.rows[1].includes('max 12 trials'), ws.rows[1]);
      assert.ok(ws.rows[0].includes('updated 1d 3h ago'), ws.rows[0]);
      assert.ok(ws.rows[1].includes('updated 5m ago'), ws.rows[1]);
      // Search matches other projects as well as campaigns.
      await cdp.evaluate(`{ const f=document.querySelector('#workspace-filter');
        f.value='bet'; f.dispatchEvent(new Event('input')); }`);
      assert.deepEqual(await cdp.evaluate(
        "[...document.querySelectorAll('#project-matches [data-project-id]')].map(b => b.dataset.projectId)"),
        ['beta']);
      await cdp.evaluate(`{ const f=document.querySelector('#workspace-filter');
        f.value=''; f.dispatchEvent(new Event('input')); }`);
      if (width === 1440) {
        const shot=await cdp.send('Page.captureScreenshot',{format:'png'});
        writeFileSync('artifacts/report-view/service-workspace-desktop.png',Buffer.from(shot.data,'base64'));
      }
      await cdp.evaluate(`{ const f=document.querySelector('#workspace-filter');
        f.value='old'; f.dispatchEvent(new Event('input')); }`);
      assert.equal(await cdp.evaluate("document.querySelectorAll('#campaign-list .wb-camp-item').length"),1);
      assert.equal(await cdp.evaluate("document.querySelector('#campaign-count').textContent"),'1 / 2');
      await cdp.evaluate(`{ const f=document.querySelector('#workspace-filter');
        f.value=''; f.dispatchEvent(new Event('input'));
        document.querySelector('#workspace-close').click(); }`);
      await cdp.evaluate("document.querySelector('#settings-open').click()");
      await waitUntil(() => cdp.evaluate("document.querySelector('#settings-drawer').open"),
        'Settings drawer at '+width);
      const settings=await cdp.evaluate(`(async () => {
        const drawer=document.querySelector('#settings-drawer');
        await Promise.all(drawer.getAnimations().map(a => a.finished.catch(() => {})));
        const d=drawer.getBoundingClientRect();
        return {fits:d.left>=-1 && d.right<=innerWidth+1 && d.bottom<=innerHeight+1,
          box:d.toJSON(), viewport:[innerWidth,innerHeight],
          widths:['#evidence-open','#audit-open','#refresh','#disconnect'].map(s =>
            document.querySelector(s).getBoundingClientRect().width)};
      })()`);
      assert.ok(settings.fits && settings.widths.every(w => w > 0),
        'Settings drawer fits at '+width+': '+JSON.stringify(settings));
      if (width === 390) {
        const shot=await cdp.send('Page.captureScreenshot',{format:'png'});
        writeFileSync('artifacts/report-view/service-settings-mobile.png',Buffer.from(shot.data,'base64'));
      }
      await cdp.evaluate("document.querySelector('#settings-close').click()");
      for (const tab of ['overview','trials','lineage','brain']) {
        const attr=width<760 ? 'data-shell-dock':'data-shell-tab';
        assert.ok(await cdp.evaluate(`(() => {
          const node=document.querySelector('[${attr}=${tab}]');
          const r=node.getBoundingClientRect();
          const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
          return r.width>0 && r.height>0 && r.bottom<=innerHeight &&
            r.left>=0 && r.right<=innerWidth && (hit===node || node.contains(hit));
        })()`), 'Visible, hittable '+tab+' at '+width);
        await cdp.evaluate(`document.querySelector('[${attr}=${tab}]').click()`);
        await waitUntil(async () => {
          const r=await cdp.send('Runtime.evaluate',{
            expression:`!document.querySelector('[data-panel=${tab}]').hidden`,
            returnByValue:true,
          },sessionId);
          return r.result.value;
        },'Service '+tab+' at '+width);
        if (tab === 'lineage' && width === 320) {
          const shot=await cdp.send('Page.captureScreenshot',{format:'png'});
          writeFileSync('artifacts/report-view/service-lineage-mobile.png',Buffer.from(shot.data,'base64'));
        }
      }
    }
    async function clickVisible(selector) {
      assert.ok(await cdp.evaluate(`(() => {
        const node=document.querySelector(${JSON.stringify(selector)});
        node.scrollIntoView({block:'center'});
        const r=node.getBoundingClientRect();
        const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
        return r.width>0 && r.height>0 && r.left>=0 && r.right<=innerWidth &&
          r.top>=0 && r.bottom<=innerHeight && (hit===node || node.contains(hit));
      })()`),'Visible and hittable '+selector);
      await cdp.evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
    }
    async function openEvidence() {
      await cdp.evaluate("document.querySelector('#settings-open').click()");
      await waitUntil(() => cdp.evaluate("document.querySelector('#settings-drawer').open"),'Settings open');
      await cdp.evaluate(`Promise.all(document.querySelector('#settings-drawer').getAnimations()
        .map(a => a.finished.catch(() => {}))).then(() => true)`);
      await clickVisible('#evidence-open');
      await waitUntil(() => cdp.evaluate("!document.querySelector('#settings-drawer').open"),
        'Settings closes behind evidence');
    }
    await openEvidence();
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('clear-test-candidate')"),
      'Evidence trial list');
    await cdp.evaluate("document.querySelector('#evidence-query').value='A'; document.querySelector('#evidence-search').click()");
    await waitUntil(() => requests.some(p=>p.includes('q=A')),'Search A');
    await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-content').textContent.includes('clear-test-candidate')"),'Search results');
    await cdp.evaluate("document.querySelector('#evidence-query').value='B'");
    await clickVisible('#evidence-more');
    await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-status').textContent.includes('Retry page') && !document.querySelector('#evidence-more').disabled"),'Retry enabled');
    await clickVisible('#evidence-more');
    await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-content').textContent.includes('second-candidate')"),'Retry page success');
    assert.equal(await cdp.evaluate("document.querySelectorAll('#evidence-content section').length"),2);
    assert.ok(requests.filter(p=>p.includes('cursor=trial-page-2')).every(p=>p.includes('q=A')));
    await clickVisible('#evidence-content section button.op-button');
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('complete diagnostic sentinel')"),
      'Full attempt diagnostics');
    assert.ok(await cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('metric_13')"));
    assert.ok(await cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.length > 12000"));
    const evidenceShot=await cdp.send('Page.captureScreenshot',{format:'png'});
    writeFileSync('artifacts/report-view/service-full-evidence.png',Buffer.from(evidenceShot.data,'base64'));
    await cdp.evaluate("document.querySelector('#evidence-events').click()");
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('recorded-result')"),
      'Recorded events');
    assert.equal(await cdp.evaluate("document.querySelector('#evidence-content img') === null"),true);
    await clickVisible('#evidence-more');
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('second-page-event')"),
      'Event pagination');
    await clickVisible('#evidence-close');
    // Exercise the real credential-free iframe bridge and nested candidate envelope.
    await cdp.send('Runtime.evaluate',{expression:
      "parent.postMessage({type:'swarm-evidence',candidate_id:'candidate-1'},'*')"},sessionId);
    await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-content').textContent.includes('synthetic-revision')"),'Full candidate bridge');
    assert.ok(requests.some(p=>p.includes('/candidate?identifier=candidate-1')));
    await clickVisible('#evidence-close');
    // Contextual trial evidence opens the complete attempt view directly.
    await cdp.send('Runtime.evaluate',{expression:
      "parent.postMessage({type:'swarm-trial-evidence',trial_id:'trial-1'},'*')"},sessionId);
    await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-content').textContent.includes('complete diagnostic sentinel')"),'Trial evidence bridge');
    assert.ok(await cdp.evaluate("document.querySelector('#evidence-content .wb-copy-btn') !== null"),
      'Evidence blocks expose copy buttons');
    await clickVisible('#evidence-close');
    // A live trials-table row opens the drawer; Full evidence opens that trial's attempts.
    await cdp.evaluate("document.querySelector('[data-shell-dock=trials], [data-shell-tab=trials]').click()");
    const rowOpened = await waitUntil(async () => (await cdp.send('Runtime.evaluate', {
      expression: `(() => {
        const tr = document.querySelector('[data-trials-table] tr[data-row="trial-1"]');
        if (!tr) return false;
        tr.querySelector('.wb-cell-cand').click();
        const drawer = document.querySelector('#candidate-drawer');
        return {open: drawer.open, id: drawer.querySelector('[data-drawer-id]').textContent,
          pos: drawer.querySelector('[data-drawer-pos]').textContent,
          evidence: !drawer.querySelector('[data-full-evidence]').hidden};
      })()`, returnByValue: true}, sessionId)).result.value, 'Live trial row');
    assert.deepEqual(rowOpened, {open: true, id: 'candidate-1', pos: 'live trial', evidence: true},
      'A live row outside the capture opens in the candidate drawer');
    const before = requests.filter(p => p.includes('/trials/trial-1/evidence')).length;
    await cdp.send('Runtime.evaluate', {expression:
      "document.querySelector('#candidate-drawer [data-full-evidence]').click()"}, sessionId);
    await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-content').textContent.includes('complete diagnostic sentinel')"),
      'Row evidence through the trial bridge');
    assert.ok(requests.filter(p => p.includes('/trials/trial-1/evidence')).length > before);
    await clickVisible('#evidence-close');
    await cdp.send('Runtime.evaluate', {expression:
      "document.querySelector('#candidate-drawer [data-close-dialog]').click()"}, sessionId);
    // Sandboxed report copies through the shell; only its own frame may request writes.
    const copyText='exact <&> λ\n  trailing ';
    await cdp.evaluate(`window.__copied=[];
      Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
        writeText:async text => { window.__copied.push(text); }}});
      window.postMessage({type:'swarm-copy',id:8,text:'forged'},'*');`);
    await cdp.send('Runtime.evaluate',{expression:`window.__copyResult=null;
      addEventListener('message', e => { if (e.data?.type==='swarm-copy-result') window.__copyResult=e.data; });
      parent.postMessage({type:'swarm-copy',id:7,text:${JSON.stringify(copyText)}},'*');`},sessionId);
    await waitUntil(async () => (await cdp.send('Runtime.evaluate',{
      expression:'window.__copyResult && window.__copyResult.id === 7 && window.__copyResult.ok',
      returnByValue:true},sessionId)).result.value,'Copy bridge result');
    assert.deepEqual(await cdp.evaluate('window.__copied'),[copyText]);
    let expectedEvidenceResponses=0;
    async function holdAttempt() {
      expectedEvidenceResponses++;
      holdEvidence=true; pendingEvidence=null;
      await openEvidence();
      await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-content section button.op-button') !== null"),'Trial list for delayed receipt');
      await cdp.evaluate("document.querySelector('#evidence-content section button.op-button').click()");
      await waitUntil(() => pendingEvidence,'Pending evidence response');
    }
    async function releaseAndCheck() {
      const respond=pendingEvidence; pendingEvidence=null; holdEvidence=false; respond();
      await waitUntil(() => cdp.evaluate("!document.querySelector('#evidence-dialog').open && document.querySelector('#evidence-content').textContent === ''"),'Stale evidence cleared');
      await waitUntil(() => cdp.evaluate('window.__evidenceResponses === '+expectedEvidenceResponses),
        'Delayed evidence response consumed');
      assert.equal(await cdp.evaluate("document.querySelector('#evidence-content').textContent"),'');
    }
    await cdp.evaluate(`window.__evidenceResponses=0;
      const originalJson=Response.prototype.json;
      Response.prototype.json=async function() {
        const value=await originalJson.call(this);
        if(this.url.includes('/evidence?')) window.__evidenceResponses++;
        return value;
      };`);
    await holdAttempt();
    await cdp.evaluate(`document.querySelector('#workspace-open').click();
      document.querySelector('[data-campaign-id="old-baseline"]').click();`);
    await releaseAndCheck();
    await waitUntil(() => cdp.evaluate("document.querySelector('#status').textContent.includes('2 trials')"),'Changed campaign');
    assert.equal(await cdp.evaluate("document.querySelector('#workspace-camp').textContent"),'old-baseline');
    assert.equal(await cdp.evaluate("document.querySelector('#workspace-drawer').open"),false);
    await holdAttempt();
    await cdp.evaluate(`document.querySelector('#workspace-open').click();
      { const p=document.querySelector('#project-picker');
        p.value='beta'; p.dispatchEvent(new Event('change')); }`);
    await releaseAndCheck();
    await waitUntil(() => cdp.evaluate("document.querySelector('#status').textContent.includes('2 trials')"),'Changed project');
    assert.equal(await cdp.evaluate("document.querySelector('#workspace-proj').textContent"),'beta / ');
    await holdAttempt();
    await cdp.evaluate("document.querySelector('#disconnect').click()");
    await releaseAndCheck();
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'),[]);
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

// Open-access deployments load straight into the workbench and never send a credential.
export async function serviceOpenAccessSmoke(cdp, shell, report, waitUntil) {
  const credentials = [];
  const server = createServer((req, res) => {
    const u = new URL(req.url, 'http://localhost');
    if (u.pathname === '/') return res.end(shell);
    if (req.headers.authorization !== undefined) credentials.push(u.pathname);
    res.setHeader('Content-Type', 'application/json');
    const send = data => res.end(JSON.stringify(data));
    const campaign = {campaign_id:'open-run',runtime_state:'completed',desired_state:'completed',
      summary:{trials:2},updated_at:Date.now() / 1000 - 90};
    if (u.pathname === '/v1/projects') return send({projects:[{project_id:'alpha'},{project_id:'beta'}]});
    if (/\/campaigns$/.test(u.pathname)) return send({items:[campaign],next_cursor:null});
    if (u.pathname.endsWith('/snapshot')) return send({campaign_revision:'r',meter:{trials:2},observed_cohorts:[]});
    if (u.pathname.endsWith('/report')) { res.setHeader('Content-Type','text/html'); return res.end(report); }
    if (u.pathname.endsWith('/events')) return send({lifecycle:{items:[],next_cursor:null},campaign:{items:[],next_cursor:null}});
    return send(campaign);
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  try {
    const nav = await cdp.send('Page.navigate',{url:'http://127.0.0.1:'+server.address().port+'/'});
    await waitUntil(() => cdp.loaded.has(nav.loaderId),'Open shell load');
    await waitUntil(() => cdp.evaluate(
      "!document.querySelector('iframe').hidden && document.querySelector('#status').textContent.includes('2 trials')"),
      'Open access loads without sign-in');
    const state = await cdp.evaluate(`({
      login: document.querySelector('#login-wrap').hidden,
      camp: document.querySelector('#workspace-camp').textContent,
      scope: document.querySelector('#session-scope').textContent,
      disconnect: document.querySelector('#disconnect').hidden,
      projects: [...document.querySelectorAll('#project-picker option')].map(o => o.value),
    })`);
    assert.equal(state.login, true, 'No sign-in form');
    assert.equal(state.camp, 'open-run');
    assert.ok(state.scope.startsWith('Open access · no sign-in'), state.scope);
    assert.equal(state.disconnect, true, 'Nothing to disconnect');
    assert.deepEqual(state.projects, ['alpha', 'beta']);
    assert.deepEqual(credentials, [], 'No Authorization header is sent');
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'), []);
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

// Live refresh, sticky display preferences and offline resilience on the real service shell.
export async function serviceLiveSmoke(cdp, shell, report, earlier, waitUntil) {
  const live = {html: earlier, trials: 45, revision: 1, runtime: 'running', outage: false,
    revoked: false};
  const snapshots = [];
  const errorsBefore = cdp.errors.length;
  const server = createServer((req, res) => {
    const u = new URL(req.url, 'http://localhost');
    if (u.pathname === '/') return res.end(shell);
    if (req.headers.authorization !== 'Bearer synthetic-live-token') {
      res.writeHead(401); return res.end();
    }
    if (u.pathname.endsWith('/snapshot')) {
      snapshots.push({at: Date.now(), code: live.outage ? 503 : live.revoked ? 401 : 200});
    }
    if (live.outage) {
      res.writeHead(503, {'Content-Type': 'application/json'});
      return res.end(JSON.stringify({detail: 'Service unavailable'}));
    }
    if (live.revoked) { res.writeHead(401); return res.end(); }
    res.setHeader('Content-Type', 'application/json');
    const send = data => res.end(JSON.stringify(data));
    const campaign = {campaign_id: 'live-run', runtime_state: live.runtime,
      desired_state: live.runtime, summary: {trials: live.trials}, updated_at: Date.now() / 1000 - 30};
    if (u.pathname === '/v1/projects') return send({projects: [{project_id: 'alpha'}]});
    if (/\/campaigns$/.test(u.pathname)) return send({items: [campaign], next_cursor: null});
    if (u.pathname.endsWith('/snapshot')) return send({campaign_revision: live.revision,
      meter: {trials: live.trials}, observed_cohorts: []});
    if (u.pathname.endsWith('/report')) {
      res.setHeader('Content-Type', 'text/html'); return res.end(live.html);
    }
    if (u.pathname.endsWith('/events')) return send({lifecycle: {items: [], next_cursor: null},
      campaign: {items: [], next_cursor: null}});
    if (u.pathname.endsWith('/trials')) return send(syntheticTrials(live.trials, u));
    return send(campaign);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const url = 'http://127.0.0.1:' + server.address().port + '/';
  const conn = () => cdp.evaluate(`({state: document.querySelector('#conn-state').dataset.state || '',
    text: document.querySelector('#conn-state').textContent,
    hidden: document.querySelector('#conn-state').hidden})`);
  async function open() {
    const nav = await cdp.send('Page.navigate', {url});
    await waitUntil(() => cdp.loaded.has(nav.loaderId), 'Live shell load');
  }
  async function signIn() {
    await cdp.evaluate(`document.querySelector('#token').value='synthetic-live-token';
      document.querySelector('form').requestSubmit()`);
    await waitUntil(() => cdp.evaluate(`(() => {
      const frame = document.querySelector('iframe.wb-shell-frame');
      return Boolean(frame && !frame.hidden && !frame.dataset.preload && frame.hasAttribute('srcdoc'));
    })()`), 'Live report shown');
  }
  async function iframeIds() {
    const {targetInfos} = await cdp.send('Target.getTargets');
    return targetInfos.filter(info => info.type === 'iframe').map(info => info.targetId);
  }
  async function frameSession(exclude = []) {
    const target = await waitUntil(async () => {
      const {targetInfos} = await cdp.send('Target.getTargets');
      return targetInfos.find(info => info.type === 'iframe' && !exclude.includes(info.targetId));
    }, 'Live report frame');
    const {sessionId} = await cdp.send('Target.attachToTarget', {targetId: target.targetId, flatten: true});
    await cdp.send('Runtime.enable', {}, sessionId);
    return {targetId: target.targetId, async eval(expression) {
      const result = await cdp.send('Runtime.evaluate',
        {expression, returnByValue: true, awaitPromise: true}, sessionId);
      assert.equal(result.exceptionDetails, undefined, JSON.stringify(result.exceptionDetails));
      return result.result.value;
    }};
  }
  async function shot(name) {
    const {data} = await cdp.send('Page.captureScreenshot', {format: 'png'});
    writeFileSync('artifacts/report-view/' + name, Buffer.from(data, 'base64'));
  }
  try {
    await cdp.send('Emulation.setDeviceMetricsOverride',
      {width: 1440, height: 900, deviceScaleFactor: 1, mobile: false});
    // Start from an empty origin even if an earlier server reused this port.
    await open();
    await cdp.evaluate('localStorage.clear()');
    await open();
    await signIn();
    // Sticky settings: theme, tab and auto-refresh survive a reload; credentials never do.
    await cdp.evaluate(`{ const theme = document.querySelector('#swarm-theme');
      theme.value = 'night'; theme.dispatchEvent(new Event('change'));
      document.querySelector('[data-shell-tab=trials]').click();
      const auto = document.querySelector('#auto-refresh');
      auto.checked = false; auto.dispatchEvent(new Event('change')); }`);
    const stored = await cdp.evaluate('JSON.stringify(Object.fromEntries(Object.entries(localStorage)))');
    const entries = JSON.parse(stored);
    assert.deepEqual(Object.keys(entries), ['swarm-workbench-prefs'], 'One namespaced key');
    assert.deepEqual(JSON.parse(entries['swarm-workbench-prefs']),
      {theme: 'night', autoRefresh: false, tab: 'trials'}, 'Display preferences only');
    for (const secret of ['synthetic-live-token', 'Bearer', 'alpha', 'live-run']) {
      assert.ok(!stored.includes(secret), 'Storage never holds ' + secret);
    }
    const reloaded = await iframeIds();
    await open();
    assert.deepEqual(await cdp.evaluate(`({
      night: document.body.classList.contains('overprint-night'),
      pop: document.body.classList.contains('overprint-pop'),
      theme: document.querySelector('#swarm-theme').value,
      auto: document.querySelector('#auto-refresh').checked,
      token: document.querySelector('#token').value,
      login: !document.querySelector('#login-wrap').hidden,
    })`), {night: true, pop: false, theme: 'night', auto: false, token: '', login: true},
    'Reload restores display preferences and asks for the credential again');
    await signIn();
    assert.equal(await cdp.evaluate(
      "document.querySelector('[data-shell-tab][aria-selected=true]').dataset.shellTab"), 'trials');
    const view = await frameSession(reloaded);
    assert.deepEqual(await view.eval(`({night: document.body.classList.contains('overprint-night'),
      trials: !document.querySelector('[data-panel=trials]').hidden})`), {night: true, trials: true},
    'The sandboxed report receives the stored theme and tab');
    await shot('service-sticky-night.png');

    // Live Elapsed ticks every second while the campaign runs and freezes once it completes.
    await cdp.evaluate(`{ const auto = document.querySelector('#auto-refresh');
      auto.checked = true; auto.dispatchEvent(new Event('change')); }`);
    const elapsed = () => view.eval(`(() => {
      const el = document.querySelector('[data-elapsed-origin]');
      return {text: el.textContent, ticking: el.hasAttribute('data-ticking'),
        final: el.dataset.elapsedFinal, numerals: getComputedStyle(el).fontVariantNumeric};
    })()`);
    const seconds = text => text.split(':').reduce((total, part) => total * 60 + Number(part), 0);
    await waitUntil(async () => (await elapsed()).ticking, 'Elapsed ticks while running');
    const started = await elapsed();
    await new Promise(resolve => setTimeout(resolve, 2_200));
    const advanced = await elapsed();
    const step = seconds(advanced.text) - seconds(started.text);
    assert.ok(step >= 1 && step <= 4, 'Elapsed advances live: ' + JSON.stringify([started, advanced]));
    assert.equal(started.numerals, 'tabular-nums', 'Ticking digits keep their width');
    live.runtime = 'completed';
    await waitUntil(async () => !(await elapsed()).ticking, 'Elapsed stops once completed', 8_000);
    const frozen = await elapsed();
    await new Promise(resolve => setTimeout(resolve, 2_000));
    assert.equal(frozen.text, frozen.final, 'A completed campaign shows its captured elapsed time');
    assert.equal((await elapsed()).text, frozen.text, 'A completed campaign stays fixed');

    // Seamless live refresh: a new capture swaps in place, keeping the reader's place.
    await cdp.evaluate("document.querySelector('[data-shell-tab=overview]').click()");
    await waitUntil(() => view.eval("!document.querySelector('[data-panel=overview]').hidden"),
      'Overview before refresh');
    const before = await view.eval(`(() => {
      const main = document.querySelector('.wb-main');
      const scroller = main.scrollHeight > main.clientHeight ? main : document.scrollingElement;
      scroller.scrollTop = 240;
      document.querySelectorAll('.wb-rank-row')[2].click();
      return {main: main.scrollTop, page: document.scrollingElement.scrollTop,
        ranks: document.querySelectorAll('.wb-rank-row').length,
        cid: document.querySelector('#candidate-drawer [data-drawer-id]').textContent,
        open: document.querySelector('#candidate-drawer').open,
        arrived: document.querySelectorAll('[data-arrived]').length};
    })()`);
    assert.ok(before.main + before.page > 0 && before.open && before.arrived === 0, JSON.stringify(before));
    await cdp.evaluate(`window.__frameGaps = 0; window.__reveals = 0;
      new MutationObserver(records => {
        const shown = [...document.querySelectorAll('iframe.wb-shell-frame')]
          .filter(f => !f.hidden && !f.dataset.preload && f.hasAttribute('srcdoc'));
        if (shown.length !== 1) window.__frameGaps++;
        for (const record of records) {
          if (record.attributeName === 'data-preload' && !record.target.dataset.preload) {
            window.__reveals++;
          }
        }
      }).observe(document.body, {subtree: true, childList: true, attributes: true,
        attributeFilter: ['hidden', 'srcdoc', 'data-preload']});`);
    Object.assign(live, {html: report, trials: 48, revision: 2});
    await waitUntil(() => cdp.evaluate(`(() => {
      const pill = document.querySelector('#live-pill');
      return !pill.hidden && /^updated \\d{1,2}:\\d\\d:\\d\\d · \\+3 trials$/.test(pill.textContent);
    })()`), 'Live update pill', 10_000);
    const swapped = await frameSession([...reloaded, view.targetId]);
    const after = await swapped.eval(`(() => {
      const main = document.querySelector('.wb-main');
      return {overview: !document.querySelector('[data-panel=overview]').hidden,
        main: main.scrollTop, page: document.scrollingElement.scrollTop,
        open: document.querySelector('#candidate-drawer').open,
        cid: document.querySelector('#candidate-drawer [data-drawer-id]').textContent,
        night: document.body.classList.contains('overprint-night'),
        ranks: [...document.querySelectorAll('.wb-rank-row[data-arrived]')]
          .map(row => row.dataset.selectCandidate).sort(),
        dots: document.querySelectorAll('[data-observation][data-arrived]').length,
        rows: document.querySelectorAll('tr[data-row][data-arrived]').length,
        // The hidden Trials panel has not played its arrival yet, so its rows still carry it.
        waiting: document.querySelectorAll('tr[data-row].wb-arrive').length,
        unmarked: document.querySelectorAll('.wb-rank-row:not([data-arrived])').length};
    })()`);
    assert.deepEqual(after, {overview: true, main: before.main, page: before.page, open: true,
      cid: before.cid, night: true,
      ranks: ['synthetic-run-A-candidate-45', 'synthetic-run-A-candidate-46',
        'synthetic-run-A-candidate-47'], dots: 3, rows: 3, waiting: 3, unmarked: before.ranks},
    'Tab, scroll, drawer and theme carry over; only new rows and points arrive');
    await shot('service-live-swap-desktop.png');
    assert.deepEqual(await cdp.evaluate('[window.__frameGaps, window.__reveals]'), [0, 1],
      'The visible report is never hidden or blanked during the swap');
    assert.equal(await cdp.evaluate("document.querySelectorAll('iframe.wb-shell-frame').length"), 1);
    await waitUntil(() => swapped.eval(
      "document.querySelectorAll('[data-panel=overview] .wb-arrive').length === 0"),
      'Visible arrivals play once');
    await swapped.eval("document.querySelector('#candidate-drawer [data-close-dialog]').click()");
    await cdp.evaluate("document.querySelector('[data-shell-tab=trials]').click()");
    await waitUntil(() => swapped.eval(
      "document.querySelectorAll('tr.wb-arrive').length === 0 && document.querySelectorAll('tr[data-arrived]').length === 3"),
      'Trial rows play their arrival once when shown');
    // The live table pages the trials API through the shell and names its scope honestly.
    const liveTable = await waitUntil(() => swapped.eval(`(() => {
      const t = document.querySelector('[data-trials-table]');
      const scope = t.querySelector('[data-table-scope]').textContent;
      return scope.startsWith('Live') && {scope,
        arrived: [...t.querySelectorAll('tr[data-arrived]')].map(tr => tr.dataset.row).sort()};
    })()`), 'Live trial page in the table');
    assert.deepEqual(liveTable, {
      scope: 'Live · 50 loaded of 50 trials · sort and filters apply to loaded rows',
      arrived: ['synthetic-run-A-trial-45', 'synthetic-run-A-trial-46', 'synthetic-run-A-trial-47'],
    }, 'New live trials, and only those, arrive in the table');
    await shot('service-live-trials-desktop.png');
    await cdp.evaluate("document.querySelector('[data-shell-tab=overview]').click()");

    // Offline: keep the last good view and credential, back off, then recover by itself.
    await cdp.evaluate("document.querySelector('iframe.wb-shell-frame').dataset.smoke = 'kept'");
    live.outage = true;
    await waitUntil(async () => (await conn()).state === 'offline', 'Offline indicator', 8_000);
    assert.match((await conn()).text, /^Offline — retrying in [123]s$/);
    await waitUntil(async () => /retrying in [456]s$/.test((await conn()).text),
      'Second failure doubles the retry delay', 8_000);
    const kept = await cdp.evaluate(`(() => {
      const frames = [...document.querySelectorAll('iframe.wb-shell-frame')];
      return {count: frames.length, kept: frames[0].dataset.smoke,
        visible: !frames[0].hidden && frames[0].hasAttribute('srcdoc'),
        signedIn: document.querySelector('#login-wrap').hidden,
        token: token === 'synthetic-live-token'};
    })()`);
    assert.deepEqual(kept, {count: 1, kept: 'kept', visible: true, signedIn: true, token: true},
      'Transient failures never wipe the view or the credential');
    await shot('service-offline-desktop.png');
    await cdp.send('Emulation.setDeviceMetricsOverride',
      {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});

    await waitUntil(async () => /^Offline · \d+s$/.test((await conn()).text),
      'Phones show the short countdown', 3_000);
    const header = await cdp.evaluate(`(() => {
      const bar = document.querySelector('#shell-bar');
      const state = document.querySelector('#conn-state').getBoundingClientRect();
      const settings = document.querySelector('#settings-open').getBoundingClientRect();
      const conn = document.querySelector('#conn-state');
      return {fits: bar.scrollWidth <= bar.clientWidth + 1, shown: state.width > 0,
        clear: state.right <= settings.left + 1, settings: settings.right <= innerWidth,
        whole: conn.scrollWidth <= conn.clientWidth + 1,
        widths: [...bar.querySelectorAll(':scope > *, :scope > * > *')]
          .filter(node => node.getBoundingClientRect().width > 0)
          .map(node => (node.id || node.className) + ':' + Math.round(node.getBoundingClientRect().width))};
    })()`);
    const {widths, ...fit} = header;
    assert.deepEqual(fit, {fits: true, shown: true, clear: true, settings: true, whole: true},
      'Offline state fits the phone header untruncated: ' + widths.join(' '));
    await shot('service-offline-mobile.png');

    await cdp.send('Emulation.setDeviceMetricsOverride',
      {width: 1440, height: 900, deviceScaleFactor: 1, mobile: false});
    live.outage = false;
    await waitUntil(async () => (await conn()).text === 'Reconnected', 'Reconnected', 10_000);
    const failed = snapshots.filter(item => item.code === 503).map(item => item.at);
    const recovered = snapshots.find(item => item.code === 200 && item.at > failed.at(-1));
    assert.equal(failed.length, 2, 'Two failed polls before recovery');
    assert.ok(failed[1] - failed[0] >= 2_500, 'First retry waits about 3s');
    assert.ok(recovered.at - failed[1] >= 5_500, 'Second retry waits about 6s');
    assert.equal(await cdp.evaluate("document.querySelector('iframe.wb-shell-frame').dataset.smoke"),
      'kept', 'An unchanged snapshot keeps the same report after reconnecting');

    // Access problems surface as such and stop polling, without blanking the report.
    live.revoked = true;
    await waitUntil(async () => (await conn()).state === 'auth', 'Auth problem', 8_000);
    assert.match((await conn()).text, /^Access denied \(401\)/);
    const polled = snapshots.length;
    await new Promise(resolve => setTimeout(resolve, 3_500));
    assert.equal(snapshots.length, polled, 'No polling after 401');
    assert.equal(await cdp.evaluate(`(() => {
      const frame = document.querySelector('iframe.wb-shell-frame');
      return frame.dataset.smoke === 'kept' && !frame.hidden;
    })()`), true, 'The report stays readable after 401');
    live.revoked = false;
    await cdp.evaluate("document.querySelector('#refresh').click()");
    await waitUntil(async () => (await conn()).text === 'Reconnected', 'Refresh after 401', 8_000);
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'), []);
    const thrown = cdp.errors.slice(errorsBefore).filter(entry => entry.exceptionId !== undefined);
    assert.deepEqual(thrown, [], 'No exceptions in the shell or either report frame');
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

// Deep links: a shared URL opens its project, campaign, tab and candidate after sign-in,
// survives a reload, and Back returns to the previous campaign. No credential is in the URL.
export async function serviceDeepLinkSmoke(cdp, shell, report, waitUntil) {
  const now = Date.now() / 1000;
  const projects = {
    alpha: [{campaign_id: 'new-run', runtime_state: 'completed', desired_state: 'completed',
      summary: {trials: 48}, updated_at: now - 60},
    {campaign_id: 'old-run', runtime_state: 'completed', desired_state: 'completed',
      summary: {trials: 48}, updated_at: now - 600}],
    beta: [{campaign_id: 'beta-run', runtime_state: 'completed', desired_state: 'completed',
      summary: {trials: 48}, updated_at: now - 60}],
  };
  const server = createServer((req, res) => {
    const u = new URL(req.url, 'http://localhost');
    if (u.pathname === '/') return res.end(shell);
    if (req.headers.authorization !== 'Bearer synthetic-link-token') {
      res.writeHead(401); return res.end();
    }
    res.setHeader('Content-Type', 'application/json');
    const send = data => res.end(JSON.stringify(data));
    if (u.pathname === '/v1/projects') {
      return send({projects: Object.keys(projects).map(project_id => ({project_id}))});
    }
    const match = /^\/v1\/projects\/([^/]+)\/campaigns(?:\/([^/]+))?(\/.*)?$/.exec(u.pathname);
    const items = match ? projects[decodeURIComponent(match[1])] || [] : [];
    if (match && !match[2]) return send({items, next_cursor: null});
    const campaign = match && items.find(item => item.campaign_id === decodeURIComponent(match[2]));
    if (!campaign) { res.writeHead(404); return send({detail: 'Campaign not found'}); }
    if (!match[3]) return send(campaign);
    if (match[3] === '/snapshot') {
      return send({campaign_revision: 'r', meter: {trials: 48}, observed_cohorts: []});
    }
    if (match[3] === '/report') {
      res.setHeader('Content-Type', 'text/html'); return res.end(report);
    }
    if (match[3] === '/events') return send({lifecycle: {items: [], next_cursor: null},
      campaign: {items: [], next_cursor: null}});
    if (match[3] === '/trials') return send(syntheticTrials(48, u));
    return send({trials: [], total: 0, next_cursor: null});
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = 'http://127.0.0.1:' + server.address().port + '/';
  const cid = 'synthetic-run-A-candidate-3';
  const linked = '#/p/alpha/c/old-run/lineage?candidate=' + encodeURIComponent(cid);
  async function load(url) {
    const nav = await cdp.send('Page.navigate', {url});
    await waitUntil(() => cdp.loaded.has(nav.loaderId), 'Deep link load');
  }
  async function signIn() {
    await cdp.evaluate(`document.querySelector('#token').value='synthetic-link-token';
      document.querySelector('form').requestSubmit()`);
    await waitUntil(() => cdp.evaluate(`(() => {
      const frame = document.querySelector('iframe.wb-shell-frame');
      return Boolean(frame && !frame.hidden && !frame.dataset.preload && frame.hasAttribute('srcdoc'));
    })()`), 'Linked report shown');
  }
  const place = () => cdp.evaluate(`({camp: document.querySelector('#workspace-camp').textContent,
    proj: document.querySelector('#workspace-proj').textContent,
    tab: document.querySelector('[data-shell-tab][aria-selected=true]').dataset.shellTab,
    hash: location.hash, leaked: location.href.includes('synthetic-link-token')})`);
  async function drawer(exclude = []) {
    const target = await waitUntil(async () => {
      const {targetInfos} = await cdp.send('Target.getTargets');
      return targetInfos.find(info => info.type === 'iframe' && !exclude.includes(info.targetId));
    }, 'Linked report frame');
    const {sessionId} = await cdp.send('Target.attachToTarget', {targetId: target.targetId, flatten: true});
    await cdp.send('Runtime.enable', {}, sessionId);
    const read = async () => (await cdp.send('Runtime.evaluate', {returnByValue: true, expression: `({
      lineage: !document.querySelector('[data-panel=lineage]').hidden,
      open: document.querySelector('#candidate-drawer').open,
      id: document.querySelector('#candidate-drawer [data-drawer-id]').textContent})`},
    sessionId)).result.value;
    return {targetId: target.targetId, state: await waitUntil(async () => {
      const state = await read();
      return state.open ? state : false;
    }, 'Linked candidate drawer')};
  }
  const iframeIds = async () => (await cdp.send('Target.getTargets')).targetInfos
    .filter(info => info.type === 'iframe').map(info => info.targetId);
  try {
    await cdp.send('Emulation.setDeviceMetricsOverride',
      {width: 1440, height: 900, deviceScaleFactor: 1, mobile: false});
    let stale = await iframeIds();
    await load(base + linked);
    assert.equal(await cdp.evaluate('location.hash'), linked, 'The link waits for sign-in');
    await signIn();
    const expected = {camp: 'old-run', proj: 'alpha / ', tab: 'lineage', hash: linked, leaked: false};
    assert.deepEqual(await place(), expected, 'Deep link opens project, campaign and tab');
    let opened = await drawer(stale);
    assert.deepEqual(opened.state, {lineage: true, open: true, id: cid}, 'And the candidate drawer');
    await cdp.send('Page.captureScreenshot', {format: 'png'}).then(({data}) =>
      writeFileSync('artifacts/report-view/service-deep-link.png', Buffer.from(data, 'base64')));

    // Reload keeps the place; the credential is asked for again and never stored in the URL.
    stale = await iframeIds();
    const loads = cdp.loaded.size;
    await cdp.send('Page.reload', {});
    await waitUntil(() => cdp.loaded.size > loads, 'Deep link reload');
    await waitUntil(() => cdp.evaluate("!document.querySelector('#login-wrap').hidden"),
      'Reload asks for the credential again');
    assert.equal(await cdp.evaluate("document.querySelector('#token').value"), '');
    assert.equal(await cdp.evaluate('location.hash'), linked, 'Reload keeps the link');
    await signIn();
    assert.deepEqual(await place(), expected, 'Reload returns to the same place');
    opened = await drawer(stale);
    assert.equal(opened.state.id, cid, 'Reload reopens the candidate');

    // Switching campaign pushes history; Back restores the previous campaign and candidate.
    stale = await iframeIds();
    // A real click, as a reader makes it: history entries need user activation to stay
    // reachable with Back.
    await cdp.evaluate("document.querySelector('#workspace-open').click()");
    await waitUntil(() => cdp.evaluate("document.querySelector('#workspace-drawer').open"),
      'Workspace drawer');
    const row = await cdp.evaluate(`(async () => {
      const drawer = document.querySelector('#workspace-drawer');
      await Promise.all(drawer.getAnimations().map(a => a.finished.catch(() => {})));
      const r = document.querySelector('[data-campaign-id="new-run"]').getBoundingClientRect();
      return {x: r.left + r.width / 2, y: r.top + r.height / 2};
    })()`);
    for (const type of ['mousePressed', 'mouseReleased']) {
      await cdp.send('Input.dispatchMouseEvent', {type, ...row, button: 'left', clickCount: 1});
    }
    await waitUntil(async () => (await place()).camp === 'new-run', 'Campaign switch');
    await waitUntil(async () => (await place()).hash === '#/p/alpha/c/new-run/lineage',
      'Campaign switch updates the link');
    await waitUntil(() => cdp.evaluate(`(() => {
      const frame = document.querySelector('iframe.wb-shell-frame');
      return Boolean(frame && !frame.hidden && !frame.dataset.preload && frame.hasAttribute('srcdoc'));
    })()`), 'Switched report shown');
    stale = await iframeIds();
    // The browser's own Back: step to the previous joint-history entry.
    const {currentIndex, entries} = await cdp.send('Page.getNavigationHistory');
    const previous = entries[currentIndex - 1];
    assert.equal(new URL(previous.url).hash, linked,
      'The campaign switch added one entry: ' + JSON.stringify(entries.slice(-3).map(e => e.url)));
    await cdp.send('Page.navigateToHistoryEntry', {entryId: previous.id});
    await waitUntil(async () => (await place()).camp === 'old-run', 'Back restores the campaign');
    await waitUntil(async () => (await place()).hash === linked, 'Back keeps the full link');
    assert.deepEqual(await place(), expected, 'Back restores the full link');
    opened = await drawer(stale);
    assert.equal(opened.state.id, cid, 'Back reopens the candidate');

    // Tab changes replace the entry rather than adding history.
    const depth = await cdp.evaluate('history.length');
    await cdp.evaluate("document.querySelector('[data-shell-tab=brain]').click()");
    await waitUntil(async () => (await place()).hash.startsWith('#/p/alpha/c/old-run/brain'),
      'Tab change updates the link');
    assert.equal(await cdp.evaluate('history.length'), depth, 'Tab changes do not add history');

    // An unknown campaign says so and falls back to the newest one.
    await load(base + '?fresh=1#/p/alpha/c/missing-run/overview');
    await signIn();
    const missing = await cdp.evaluate(`({camp: document.querySelector('#workspace-camp').textContent,
      note: document.querySelector('#route-note').textContent,
      shown: !document.querySelector('#route-note').hidden, hash: location.hash})`);
    assert.deepEqual(missing, {camp: 'new-run', note: 'Campaign missing-run not found · showing newest',
      shown: true, hash: '#/p/alpha/c/new-run/overview'}, 'Unknown campaign falls back clearly');

    // Trials-table state rides in the same link: search, sort, focused row and compared pair.
    const tableLink = '#/p/alpha/c/old-run/trials?q=candidate-4&sort=-score' +
      '&row=synthetic-run-A-trial-40&compare=synthetic-run-A-trial-4%2Csynthetic-run-A-trial-46';
    async function tableFrame(exclude) {
      const target = await waitUntil(async () => {
        const {targetInfos} = await cdp.send('Target.getTargets');
        return targetInfos.find(info => info.type === 'iframe' && !exclude.includes(info.targetId));
      }, 'Table link frame');
      const {sessionId} = await cdp.send('Target.attachToTarget', {targetId: target.targetId, flatten: true});
      await cdp.send('Runtime.enable', {}, sessionId);
      const read = async () => (await cdp.send('Runtime.evaluate', {returnByValue: true, expression: `(() => {
        const t = document.querySelector('[data-trials-table]');
        return {trials: !document.querySelector('[data-panel=trials]').hidden,
          live: t.querySelector('[data-table-scope]').textContent.startsWith('Live'),
          q: t.querySelector('[data-table-q]').value,
          sort: t.querySelector('th[data-sort-key=score]').getAttribute('aria-sort'),
          rows: t.querySelectorAll('tbody tr[data-row]').length,
          current: t.querySelector('tr[data-current]')?.dataset.row || '',
          picked: [...t.querySelectorAll('tr[data-picked]')].map(tr => tr.dataset.picked + ':' + tr.dataset.row).sort(),
          compare: [...t.querySelectorAll('[data-compare-label-a], [data-compare-label-b]')]
            .map(el => el.textContent.split(' · ').slice(0, 2).join(' · '))};
      })()`}, sessionId)).result.value;
      return {targetId: target.targetId, sessionId,
        state: await waitUntil(async () => { const s = await read(); return s.live && s.rows ? s : false; },
          'Linked table state')};
    }
    const expectedTable = {trials: true, live: true, q: 'candidate-4', sort: 'descending', rows: 9,
      current: 'synthetic-run-A-trial-40',
      picked: ['a:synthetic-run-A-trial-4', 'b:synthetic-run-A-trial-46'],
      compare: ['A · 4', 'B · 46']};
    stale = await iframeIds();
    await load(base + '?table=1' + tableLink);
    await signIn();
    let table = await tableFrame(stale);
    assert.deepEqual(table.state, expectedTable, 'The link restores the table after sign-in');
    assert.equal(await cdp.evaluate('location.hash'), tableLink, 'The shell keeps the table link');
    await cdp.send('Page.captureScreenshot', {format: 'png'}).then(({data}) =>
      writeFileSync('artifacts/report-view/service-table-link.png', Buffer.from(data, 'base64')));
    // Changing the table replaces the entry; reload brings the new state back.
    const tableDepth = await cdp.evaluate('history.length');
    await cdp.send('Runtime.evaluate', {expression: `(() => {
      const t = document.querySelector('[data-trials-table]');
      const m = t.querySelector('[data-table-model]');
      m.value = 'openai:gpt-5.4-mini'; m.dispatchEvent(new Event('change'));
    })()`}, table.sessionId);
    await waitUntil(async () => (await cdp.evaluate('location.hash')).includes('&model=openai%3Agpt-5.4-mini&'),
      'Table change reaches the link');
    assert.equal(await cdp.evaluate('history.length'), tableDepth, 'Table changes do not add history');
    const changed = await cdp.evaluate('location.hash');
    assert.ok(!changed.includes('synthetic-link-token'));
    stale = await iframeIds();
    const tableLoads = cdp.loaded.size;
    await cdp.send('Page.reload', {});
    await waitUntil(() => cdp.loaded.size > tableLoads, 'Table link reload');
    await signIn();
    table = await tableFrame(stale);
    assert.equal(await cdp.evaluate('location.hash'), changed, 'Reload keeps the table link');
    assert.deepEqual([table.state.q, table.state.sort, table.state.rows, table.state.current],
      ['candidate-4', 'descending', 3, 'synthetic-run-A-trial-40'],
      'Reload restores the model filter with the rest of the table');
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'), []);
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}
