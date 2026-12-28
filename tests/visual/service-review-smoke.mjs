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
    if (/\/campaigns$/.test(u.pathname)) return send({
      items:[{campaign_id:'new-replay',runtime_state:'completed'},
        {campaign_id:'old-baseline',runtime_state:'completed'}],next_cursor:null,
    });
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
    assert.equal(await cdp.evaluate("document.querySelector('#campaign').value"),'new-replay');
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
      if (width < 760) {
        assert.ok(await cdp.evaluate(`['#project-select','#campaign'].every(selector => {
          const r=document.querySelector(selector).getBoundingClientRect();
          return r.width >= innerWidth-30 && r.height >= 36 && r.right <= innerWidth;
        })`),'Readable full-width project and campaign selectors at '+width);
      }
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
    await clickVisible('#evidence-open');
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
    await clickVisible('#evidence-content button');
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
    let expectedEvidenceResponses=0;
    async function holdAttempt() {
      expectedEvidenceResponses++;
      holdEvidence=true; pendingEvidence=null;
      await clickVisible('#evidence-open');
      await waitUntil(() => cdp.evaluate("document.querySelector('#evidence-content button') !== null"),'Trial list for delayed receipt');
      await clickVisible('#evidence-content button');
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
    await cdp.evaluate(`document.querySelector('#campaign').value='old-baseline';
      document.querySelector('#campaign').dispatchEvent(new Event('change'));`);
    await releaseAndCheck();
    await waitUntil(() => cdp.evaluate("document.querySelector('#status').textContent.includes('2 trials')"),'Changed campaign');
    await holdAttempt();
    await cdp.evaluate(`document.querySelector('#project-select').value='beta';
      document.querySelector('#project-select').dispatchEvent(new Event('change'));`);
    await releaseAndCheck();
    await waitUntil(() => cdp.evaluate("document.querySelector('#status').textContent.includes('2 trials')"),'Changed project');
    await holdAttempt();
    await cdp.evaluate("document.querySelector('#disconnect').click()");
    await releaseAndCheck();
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'),[]);
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}
