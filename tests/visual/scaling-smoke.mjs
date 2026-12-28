// Synthetic live UI proof. Supply an existing managed CDP browser; never launch Chrome.
import assert from 'node:assert/strict';
import {mkdir, writeFile} from 'node:fs/promises';
const {chromium} = await import(process.env.PLAYWRIGHT_MODULE);
const base = process.env.SWARM_TEST_URL;
const token = process.env.SWARM_TEST_BEARER;
const output = process.env.SWARM_TEST_OUTPUT;
assert(base && token && output && process.env.CDP_URL);
await mkdir(output, {recursive: true});
const version = await (await fetch(process.env.CDP_URL + '/json/version')).json();
const browser = await chromium.connectOverCDP(version.webSocketDebuggerUrl);
const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
try {
  const page = await context.newPage();
  const errors = [];
  const requests = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    assert(!request.url().includes(token));
    requests.push(new URL(request.url()).pathname + new URL(request.url()).search);
  });
  await page.addInitScript(() => {
    window.proofMessages = [];
    window.addEventListener('message', event => window.proofMessages.push(event.data));
  });
  await page.goto(base);
  await page.locator('#token').fill(token);
  await page.getByRole('button', {name: 'Connect', exact: true}).click();
  const frame = page.frameLocator('iframe');
  await page.locator('[data-shell-tab=trials]').click();
  // The trials table pages the service 100 trials at a time and says what it covers.
  const table = frame.locator('[data-trials-table]');
  const scope = table.locator('[data-table-scope]');
  await scope.filter({hasText: 'Live · 100 loaded of 10000 trials'}).waitFor();
  const first = await table.locator('tbody tr').first().innerText();
  await table.locator('[data-table-next]').click();
  await table.locator('[data-table-page]').filter({hasText: 'Page 2 of 4'}).waitFor();
  const second = await table.locator('tbody tr').first().innerText();
  assert.notEqual(first, second);
  await table.locator('[data-table-more]').click();
  await scope.filter({hasText: 'Live · 200 loaded of 10000 trials'}).waitFor();
  await table.locator('[data-table-q]').fill('candidate-07500');
  await scope.filter({hasText: '1 loaded of 1 matching trials'}).waitFor().catch(async error => {
    console.log(JSON.stringify({errors, requests, scope: await scope.allTextContents()}));
    throw error;
  });
  await table.locator('tbody tr').first().click();
  const drawer = frame.locator('#candidate-drawer');
  assert.equal(await drawer.locator('[data-drawer-id]').innerText(), 'candidate-07500');
  await page.screenshot({path: output + '/desktop-search.png'});
  await drawer.getByRole('button', {name: 'Focus lineage', exact: true}).click();
  await frame.locator('[data-panel=lineage] .op-meta').filter({hasText: 'Focus: candidate-07500'}).waitFor();
  await frame.locator('[data-lineage-filter]').fill('07500');
  assert.equal(await frame.locator('[data-candidate]:visible').count(), 1);
  await page.screenshot({path: output + '/desktop-lineage.png'});
  await page.setViewportSize({width: 390, height: 844});
  await page.locator('[data-shell-dock=trials]').click();
  await frame.locator('[data-trials-table] [data-table-q]').fill('candidate-09999');
  await frame.locator('[data-trials-table] [data-table-scope]')
    .filter({hasText: '1 loaded of 1 matching trials'}).waitFor();
  await page.screenshot({path: output + '/mobile-search.png'});
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  assert(!(await page.content()).includes(token));
  for (const f of page.frames()) assert(!(await f.content()).includes(token));
  assert(!(await page.evaluate(() => JSON.stringify(window.proofMessages))).includes(token));
  if (!(await page.locator('#shell-bar .wb-more').evaluate(el => el.open))) {
    await page.locator('#shell-bar .wb-more summary').click();
  }
  const before = requests.length;
  await page.locator('#auto-refresh').check();
  await page.waitForTimeout(3500); // observe one scheduled poll, not UI readiness
  await page.locator('#auto-refresh').uncheck();
  const polls = requests.slice(before);
  assert(polls.some(url => url.endsWith('/snapshot')));
  assert(!polls.some(url => url.includes('/trials')));
  assert.deepEqual(errors, []);
  await writeFile(output + '/proof.json', JSON.stringify({
    synthetic: true, trials: 10000, viewport: [1440, 1000, 390, 844],
    checks: ['next page', 'load more', 'search historical IDs', 'row opens the drawer',
      'focused bounded lineage', 'node filtering', 'mobile search',
      'counter-only auto-refresh', 'no bearer in HTML/URLs/messages', 'no JS errors'],
    pollRequests: polls,
  }, null, 2));
  console.log('Synthetic desktop/mobile paging proof passed');
} finally {
  await context.close();
  await browser.close();
}
