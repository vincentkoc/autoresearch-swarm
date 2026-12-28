// Shared-service browser contract; synthetic data only, no live credentials.
import assert from 'node:assert/strict';
import {createServer} from 'node:http';

export async function serviceReviewSmoke(cdp, shell, report, waitUntil) {
  const requests = [];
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
      candidate_id:'candidate-1',diff:fullDiff,source_revision:'synthetic-revision',
    });
    if (u.pathname.endsWith('/trials')) return send({
      trials:[{trial_id:'trial-1',candidate_alias:'clear-test-candidate',
        status:'completed',candidate:{candidate_id:'candidate-1',diff:fullDiff}}],
      total:1,next_cursor:null,
    });
    if (u.pathname.endsWith('/evidence')) return send({
      campaign_id:'new-replay',trial_id:'trial-1',
      candidate:{candidate_id:'candidate-1',diff:fullDiff},
      trial:{trial_id:'trial-1'},
      attempts:[{attempt_id:'attempt-1',status:'failed',
        error:'complete diagnostic sentinel',feedback:{metric_13:13}}],
      total:1,next_cursor:null,
    });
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
      }
    }
    await cdp.evaluate("document.querySelector('#evidence-open').click()");
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('clear-test-candidate')"),
      'Evidence trial list');
    await cdp.evaluate("document.querySelector('#evidence-content button').click()");
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('complete diagnostic sentinel')"),
      'Full attempt diagnostics');
    assert.ok(await cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('metric_13')"));
    assert.ok(await cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.length > 12000"));
    await cdp.evaluate("document.querySelector('#evidence-events').click()");
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('recorded-result')"),
      'Recorded events');
    assert.equal(await cdp.evaluate("document.querySelector('#evidence-content img') === null"),true);
    await cdp.evaluate("document.querySelector('#evidence-more').click()");
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent.includes('second-page-event')"),
      'Event pagination');
    await cdp.evaluate(`document.querySelector('#evidence-close').click();
      document.querySelector('#project-select').value='beta';
      document.querySelector('#project-select').dispatchEvent(new Event('change'));`);
    await waitUntil(() => cdp.evaluate(
      "document.querySelector('#evidence-content').textContent === ''"),
      'Old project evidence cleared');
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'),[]);
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}
