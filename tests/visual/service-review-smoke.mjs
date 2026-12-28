// Shared-service browser contract; synthetic data only, no live credentials.
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {writeFileSync} from 'node:fs';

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
