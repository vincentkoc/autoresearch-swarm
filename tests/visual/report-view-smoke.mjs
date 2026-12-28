// Real-browser qualification of the synthetic report only. Node 22+, no npm packages.
import assert from 'node:assert/strict';
import {
  serviceDeepLinkSmoke, serviceLiveSmoke, serviceOpenAccessSmoke, serviceReviewSmoke,
} from './service-review-smoke.mjs';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';

// Overrides allow the same synthetic proof on a desktop with Chrome installed.
const demo = process.env.REPORT_VIEW_HTML
  ? pathToFileURL(resolve(process.env.REPORT_VIEW_HTML))
  : new URL('../../examples/hill_climb/synthetic-demo.html', import.meta.url);
const output = process.env.REPORT_VIEW_OUTPUT_DIR
  ? pathToFileURL(resolve(process.env.REPORT_VIEW_OUTPUT_DIR) + '/')
  : new URL('../../artifacts/report-view/', import.meta.url);
const title = 'SYNTHETIC DEMO · campaign cockpit';
const controller = new AbortController();
const { signal } = controller;
let viewportWidth = 1440;
const deadline = setTimeout(() => controller.abort(new Error('Browser smoke exceeded 240s')), 240_000);
const interrupt = () => controller.abort(new Error('Browser smoke interrupted'));
process.once('SIGINT', interrupt);
process.once('SIGTERM', interrupt);

async function bounded(promise, label, milliseconds = 5_000) {
  signal.throwIfAborted();
  let timer;
  let abort;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`${label} timed out`)), milliseconds);
        abort = () => reject(signal.reason);
        signal.addEventListener('abort', abort, { once: true });
      }),
    ]);
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', abort);
  }
}

class CDP {
  constructor(url) {
    this.socket = new WebSocket(url);
    this.nextId = 0;
    this.pending = new Map();
    this.errors = [];
    this.loaded = new Set();
    this.opened = new Promise((resolve, reject) => {
      this.socket.addEventListener('open', resolve, { once: true });
      this.socket.addEventListener('error', () => reject(new Error('Chrome CDP connection failed')), { once: true });
    });
    this.socket.addEventListener('message', ({ data }) => {
      const message = JSON.parse(data);
      if (message.id) {
        const pending = this.pending.get(message.id);
        if (!pending) return;
        if (message.error) pending.reject(new Error(JSON.stringify(message.error)));
        else pending.resolve(message.result);
      } else if (message.method === 'Page.lifecycleEvent' && message.params.name === 'load') {
        this.loaded.add(message.params.loaderId);
      } else if (message.method === 'Runtime.exceptionThrown') {
        this.errors.push(message.params.exceptionDetails);
      } else if (message.method === 'Log.entryAdded' && message.params.entry.level === 'error') {
        this.errors.push(message.params.entry);
      }
    });
    this.socket.addEventListener('close', () => {
      for (const pending of this.pending.values()) pending.reject(new Error('Chrome CDP closed'));
    });
  }

  async send(method, params = {}, sessionId) {
    const id = ++this.nextId;
    try {
      return await bounded(new Promise((resolve, reject) => {
        this.pending.set(id, { resolve, reject });
        this.socket.send(JSON.stringify({ id, method, params, ...(sessionId ? {sessionId} : {}) }));
      }), method);
    } finally {
      this.pending.delete(id);
    }
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true,
    });
    assert.equal(result.exceptionDetails, undefined, JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
}

async function waitUntil(check, label, milliseconds = 15_000, diagnostic = () => '') {
  const until = Date.now() + milliseconds;
  while (Date.now() < until) {
    signal.throwIfAborted();
    const value = await check();
    if (value) return value;
    await delay(100, undefined, { signal });
  }
  throw new Error(`${label} timed out${diagnostic()}`);
}

async function settle(cdp) {
  await cdp.evaluate(`document.fonts.ready.then(() => new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(() => resolve(true)))))`);
}

async function assertMobileLayout(cdp) {
  const state = await cdp.evaluate(`(() => {
    const content = document.querySelector('body > .wb-main, body > .wb-shell-frame');
    const dock = document.querySelector('body > .wb-dock');
    return {
      content: content.getBoundingClientRect().toJSON(),
      dock: dock.getBoundingClientRect().toJSON(),
      header: document.querySelector('header').getBoundingClientRect().toJSON(),
      documentHeight: document.documentElement.scrollHeight,
      viewportHeight: innerHeight,
    };
  })()`);
  assert.ok(state.content.top >= state.header.bottom - 1, 'Content starts below the header');
  assert.ok(state.content.bottom <= state.dock.top + 1,
    `Mobile navigation has a separate row, not a content overlay: ${JSON.stringify(state)}`);
  assert.ok(state.dock.bottom <= state.viewportHeight + 1, 'Dock stays inside the viewport');
  assert.ok(state.documentHeight <= state.viewportHeight + 1, 'Only the report content scrolls');
}

async function assertReachableRanks(cdp) {
  const reachable = await cdp.evaluate(`(() => {
    const main = document.querySelector('body > .wb-main');
    const rows = [...document.querySelectorAll('[data-panel=overview] .wb-rank-row')];
    const samples = [rows[0], rows[Math.floor(rows.length / 2)], rows.at(-1)];
    const result = samples.every(row => {
      row.scrollIntoView({block: 'center'});
      const box = row.getBoundingClientRect(), viewport = main.getBoundingClientRect();
      const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
      return box.top >= viewport.top && box.bottom <= viewport.bottom && row.contains(hit);
    });
    main.scrollTop = 0;
    return result;
  })()`);
  assert.equal(reachable, true, 'First, middle and last result rows remain visible and hittable');
}

async function assertLineageToolbar(cdp, width) {
  const state = await cdp.evaluate(`(() => {
    const view = document.querySelector('[data-panel=lineage] .wb-view:not([hidden])');
    return {
      input: view.querySelector('[data-lineage-filter]').getBoundingClientRect().toJSON(),
      button: view.querySelector('[data-browse-all]').getBoundingClientRect().toJSON(),
      label: view.querySelector('[data-browse-all]').textContent,
    };
  })()`);
  assert.equal(state.label, 'Browse trials', 'Browsing does not claim omitted candidates');
  const size = width < 760 ? 44 : 40;
  assert.ok(state.input.height >= size && state.button.height >= size, 'Usable control heights');
  // One aligned row at every width, so the graph keeps the screen height on phones.
  assert.ok(Math.abs(state.input.bottom - state.button.bottom) < 1, 'Controls align on one row');
  assert.ok(state.button.left >= state.input.right + 8 && state.button.right <= width + 1,
    'Filter and Browse sit side by side inside the viewport');
  if (width < 760) assert.ok(state.input.width >= 120, 'Phone filter stays usable');
}

async function assertPanel(cdp, panel, width) {
  const state = await cdp.evaluate(`(() => {
    const visible = element => !element.hidden && getComputedStyle(element).display !== 'none'
      && element.getBoundingClientRect().height > 0;
    return {
      title: document.title,
      background: getComputedStyle(document.body).backgroundColor,
      width: innerWidth,
      headerHeight: document.querySelector('header').getBoundingClientRect().height,
      documentWidth: document.documentElement.scrollWidth,
      bodyWidth: document.body.scrollWidth,
      panels: Object.fromEntries([...document.querySelectorAll('[data-panel]')]
        .map(element => [element.dataset.panel, visible(element)])),
      selected: [...document.querySelectorAll('[data-tab][aria-selected="true"]')]
        .map(element => element.dataset.tab),
      nodes: document.querySelectorAll('.lineage [data-candidate]').length,
      svgText: document.querySelectorAll('svg text').length,
      // Every visible run of text is set at 12px or larger, charts and lineage included.
      smallType: [...document.querySelectorAll('body *')].filter(element => {
        if (!element.checkVisibility() || element.closest('[hidden]')) return false;
        const own = [...element.childNodes].some(node => node.nodeType === 3 && node.data.trim());
        return own && parseFloat(getComputedStyle(element).fontSize) < 12;
      }).map(element => element.className + ':' + element.textContent.trim().slice(0, 24)),
      primary: [...document.querySelectorAll('[data-tone=primary]')]
        .filter(element => element.checkVisibility()).length,
      menuOpen: document.querySelector('details.wb-more').open,
      dock: getComputedStyle(document.querySelector('.wb-dock')).display,
      greyEdges: document.querySelectorAll('.lineage path[stroke="#bbc1bd"]').length,
      tealEdges: document.querySelectorAll('.lineage path[stroke="#168273"]').length,
      failed: document.body.textContent.includes('synthetic-run-A-trial-failed'),
      unscored: document.body.textContent.includes('synthetic-run-A-trial-unscored'),
      links: [...document.querySelectorAll('a')].map(a => a.href),
    };
  })()`);
  assert.equal(state.title, title);
  assert.equal(state.background, 'rgb(250, 250, 248)', 'Off-white body background');
  assert.equal(state.width, width);
  assert.ok(state.headerHeight <= 60, 'One-row header bar at every width');
  if (width === 1440) {
    assert.ok(state.links.includes('https://github.com/vincentkoc/autoresearch-swarm'));
    assert.equal(state.menuOpen, true, 'Secondary actions sit inline on desktop');
    assert.equal(state.dock, 'none', 'No dock on desktop');
  } else {
    assert.equal(state.menuOpen, false, 'Secondary actions fold into the overflow menu on mobile');
    assert.equal(state.dock, 'grid', 'Mobile dock visible');
    await assertMobileLayout(cdp);
    if (panel === 'overview') await assertReachableRanks(cdp);
  }
  if (panel === 'lineage') await assertLineageToolbar(cdp, width);
  assert.equal(state.svgText, 0, 'No scaled SVG text: axis and node labels are HTML type');
  assert.deepEqual(state.smallType, [], 'Nothing is set below 12px');
  assert.ok(state.primary <= 1, 'At most one primary call to action on screen');
  assert.ok(state.documentWidth <= width, `Document overflow: ${JSON.stringify(state)}`);
  assert.ok(state.bodyWidth <= width, `Body overflow: ${JSON.stringify(state)}`);
  assert.deepEqual(state.panels, {
    overview: panel === 'overview',
    trials: panel === 'trials',
    lineage: panel === 'lineage',
    brain: panel === 'brain',
  });
  assert.deepEqual(state.selected, [panel]);
  assert.equal(state.nodes, 50, 'All scored and unscored candidates remain in the campaign');
  assert.equal(state.greyEdges + state.tealEdges, 49, 'All captured parent paths remain');
  assert.ok(state.greyEdges > 0 && state.tealEdges > 0, 'Muted branches and highlighted ancestry');
  assert.ok(state.failed && state.unscored, 'Failed and unscored trials remain visible in evidence');
  assert.deepEqual(cdp.errors, [], 'No page exceptions, CSP violations or browser log errors');
}

async function key(cdp, name, text) {
  const code = name.length === 1 ? 'Key' + name.toUpperCase() : name;
  const windowsVirtualKeyCode = name === 'Enter' ? 13 : name.toUpperCase().charCodeAt(0);
  await cdp.send('Input.dispatchKeyEvent', {
    type: 'keyDown', key: name, code, windowsVirtualKeyCode, ...(text ? {text} : {}),
  });
  await cdp.send('Input.dispatchKeyEvent', {type: 'keyUp', key: name, code, windowsVirtualKeyCode});
}

// SVG geometry bounds omit stroke paint: a zero-length round-capped path has
// a zero-area getBoundingClientRect even when its non-scaling dot is visible.
// Probe the actual stroke at screen-pixel offsets, including diagonal radii.
function roundMarkerStrokes(plot) {
  const dots = [...plot.querySelectorAll('[data-dot=mark]')];
  return dots.length > 0 && dots.every(dot => {
    const matrix = dot.getScreenCTM();
    if (!matrix) return false;
    const center = dot.getPointAtLength(0).matrixTransform(matrix);
    const inverse = matrix.inverse();
    return Array.from({ length: 8 }, (_, index) => index * Math.PI / 4).every(angle =>
      [3.5, 4.5].every(radius => {
        const point = new DOMPoint(
          center.x + radius * Math.cos(angle), center.y + radius * Math.sin(angle),
        ).matrixTransform(inverse);
        return dot.isPointInStroke(point) === (radius === 3.5);
      }));
  });
}

// The progress chart is the native Overprint plot: HTML ticks and a stretched, text-free SVG.
async function testChart(cdp, width) {
  const chart = await cdp.evaluate(`(() => {
    const plot = document.querySelector('.score .op-plot');
    const svg = plot.querySelector('.op-graph > svg');
    const box = svg.getBoundingClientRect();
    const graph = plot.querySelector('.op-graph').getBoundingClientRect();
    const roundMarkerStrokes = ${roundMarkerStrokes.toString()};
    const size = selector => parseFloat(getComputedStyle(plot.querySelector(selector)).fontSize);
    return {
      aspect: svg.getAttribute('preserveAspectRatio'),
      fills: Math.abs(box.width - graph.width) < 1 && Math.abs(box.height - graph.height) < 1,
      height: box.height,
      round: roundMarkerStrokes(plot),
      yTick: size('.op-scale span'), xTick: size('.op-ticks span'),
      yTicks: plot.querySelectorAll('.op-scale span').length,
      xTicks: [...plot.querySelectorAll('.op-ticks span')].map(tick => tick.textContent),
      labels: [...plot.querySelectorAll('.wb-plot-label')].map(label => label.textContent),
      inside: [...plot.querySelectorAll('.op-ticks span, .wb-plot-label')].every(label => {
        const rect = label.getBoundingClientRect();
        return rect.left >= -1 && rect.right <= innerWidth + 1;
      }),
      nonScaling: [...svg.querySelectorAll('path, line')]
        .every(stroke => stroke.getAttribute('vector-effect') === 'non-scaling-stroke'),
      // Visible key labels; provider marks are labelled images, not text.
      key: [...document.querySelectorAll('[data-panel=overview] .chart-key > span')]
        .map(item => [...item.childNodes].filter(node => node.nodeType === 3)
          .map(node => node.textContent).join('')),
      selection: plot.querySelectorAll('[data-series=recorded-selection]').length,
      keyTitle: document.querySelector('[data-panel=overview] .chart-key > span[title]')?.title,
    };
  })()`);
  assert.equal(chart.aspect, 'none');
  assert.ok(chart.fills, 'SVG fills the plot box with no letterboxed gutters');
  assert.ok(chart.height >= 180 && chart.height <= 280, 'Plot height follows the clamp');
  assert.ok(chart.round, 'Dots stay circular when the plot is stretched');
  // Negative controls prove this is not just a style/attribute presence check.
  for (const [property, value] of [['vector-effect', 'none'], ['stroke-width', '2px']]) {
    const accepted = await cdp.evaluate(`(() => {
      const plot = document.querySelector('.score .op-plot');
      const dot = plot.querySelector('[data-dot=mark]');
      const original = dot.getAttribute('style');
      try {
        dot.style.setProperty(${JSON.stringify(property)}, ${JSON.stringify(value)}, 'important');
        return (${roundMarkerStrokes.toString()})(plot);
      } finally {
        if (original === null) dot.removeAttribute('style');
        else dot.setAttribute('style', original);
      }
    })()`);
    assert.equal(accepted, false, `Marker check rejects ${property}: ${value}`);
  }
  assert.ok(chart.yTick >= 12 && chart.xTick >= 12, `Axis type is legible at ${width}px`);
  assert.ok(chart.yTicks >= 3 && chart.xTicks.length >= 3);
  assert.ok(chart.xTicks.every(tick => /^\d+:\d\d$/.test(tick)), 'Clock ticks');
  assert.deepEqual(chart.labels.map(label => label.split(' ')[0]), ['best', 'baseline']);
  assert.ok(chart.inside, 'Axis and series labels stay inside the viewport');
  assert.ok(chart.nonScaling, 'Strokes keep their width when the plot stretches');
  // One entry per provider:model; the full operator name stays in the tooltip.
  assert.deepEqual(chart.key, ['Best observed', 'Baseline', 'openai:gpt-5.4-mini',
    'openrouter:anthropic/claude-sonnet'], 'Key in the chart head');
  assert.equal(chart.keyTitle, 'llm-code-diff@openai:gpt-5.4-mini');
  assert.equal(chart.selection, 0, 'No selection trace without recorded selections');
}

// Candidate drawer: opens from the leaderboard, steps with Next/Prev and J/K, follows parents.
async function testCandidateDrawer(cdp) {
  const read = () => cdp.evaluate(`(async () => {
    const drawer = document.querySelector('#candidate-drawer');
    // Measure the settled drawer, not a frame of its entrance animation.
    await Promise.all(drawer.getAnimations({subtree: true}).map(a => a.finished.catch(() => {})));
    const body = drawer.querySelector('.wb-drawer-body').getBoundingClientRect();
    const diff = drawer.querySelector('[data-drawer-diff]').getBoundingClientRect();
    return {
      open: drawer.open,
      title: drawer.querySelector('[data-drawer-title]').textContent,
      id: drawer.querySelector('[data-drawer-id]').textContent,
      pos: drawer.querySelector('[data-drawer-pos]').textContent,
      prev: drawer.querySelector('[data-drawer-prev]').disabled,
      parents: [...drawer.querySelectorAll('.wb-chip-link')].map(chip => chip.dataset.selectCandidate),
      width: drawer.getBoundingClientRect().width,
      box: drawer.getBoundingClientRect().toJSON(),
      viewportHeight: innerHeight,
      gap: Math.round(body.bottom - diff.bottom),
    };
  })()`);
  const order = await cdp.evaluate(`[...document.querySelectorAll('[data-registry="0"] [data-record]')]
    .map(record => record.dataset.record)`);
  assert.equal(order.length, 50, 'One registry record per captured candidate');
  await cdp.evaluate("document.querySelector('.wb-rank-row').click()");
  let state = await read();
  assert.equal(state.open, true, 'Leaderboard row opens the candidate drawer');
  assert.equal(state.id, order[0]);
  assert.match(state.title, /^47 · 2\.567 · -0\.003 vs parent$/, 'Short ID, score and change in the title');
  assert.equal(state.pos, '1 / 50');
  assert.equal(state.prev, true, 'No previous candidate before the leader');
  assert.ok(state.width <= Math.min(viewportWidth, 36 * 16) + 1, 'Drawer width is bounded');
  assert.ok(state.box.left >= -1 && state.box.right <= viewportWidth + 1
    && state.box.top >= -1 && state.box.bottom <= state.viewportHeight + 1,
    'Candidate drawer stays inside the viewport: ' + JSON.stringify([state.box, state.viewportHeight]));
  await key(cdp, 'j', 'j');
  state = await read();
  assert.equal(state.id, order[1], 'J steps to the next candidate in leaderboard order');
  assert.equal(state.pos, '2 / 50');
  await key(cdp, 'k', 'k');
  assert.equal((await read()).id, order[0], 'K steps back');
  await cdp.evaluate("document.querySelector('#candidate-drawer [data-drawer-next]').click()");
  assert.equal((await read()).id, order[1], 'Next button matches J');
  await cdp.evaluate("document.querySelector('#candidate-drawer [data-drawer-prev]').click()");
  state = await read();
  assert.equal(state.parents.length, 1, 'Captured parent offered as a chip');
  await cdp.evaluate("document.querySelector('#candidate-drawer .wb-chip-link').click()");
  const parent = await read();
  assert.equal(parent.id, state.parents[0], 'Parent chip jumps straight to the parent');
  assert.equal(parent.open, true);
  await cdp.evaluate("document.querySelector('#candidate-drawer [data-close-dialog]').click()");
  assert.equal((await read()).open, false);
}

async function testDrawers(cdp) {
  await cdp.evaluate("document.querySelector('[data-open-audit]').click()");
  assert.equal(await cdp.evaluate("document.querySelector('#audit-drawer').open"), true,
    'Audit slide-over opens cleanly');
  await cdp.evaluate("document.querySelector('#audit-drawer [data-close-dialog]').click()");
  assert.equal(await cdp.evaluate("document.querySelector('#audit-drawer').open"), false,
    'Audit slide-over closes cleanly');
}

// What a reader sees on screen, for reviewing layout at a glance.
async function viewShot(cdp, name) {
  const {data} = await cdp.send('Page.captureScreenshot', {format: 'png'});
  await mkdir(output, {recursive: true});
  await writeFile(new URL(name, output), Buffer.from(data, 'base64'));
}

async function screenshot(cdp, name) {
  const { cssContentSize } = await cdp.send('Page.getLayoutMetrics');
  assert.ok(cssContentSize.height > 0 && cssContentSize.height <= 20_000, 'Bounded screenshot height');
  const { data } = await cdp.send('Page.captureScreenshot', {
    format: 'png', captureBeyondViewport: true,
    clip: { x: 0, y: 0, width: cssContentSize.width, height: cssContentSize.height, scale: 1 },
  });
  const png = Buffer.from(data, 'base64');
  assert.equal(png.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
  await writeFile(new URL(name, output), png);
}

// Clipboard writes are intercepted only at the browser API boundary; UI handlers stay real.
async function testExactCopiesAndBrain(cdp) {
  const state = await cdp.evaluate('(' + (async function () {
    const writes = [];
    const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {
      writeText: async text => { writes.push(text); },
    }});
    const clickCopy = async selector => {
      document.querySelector(selector).click();
      await Promise.resolve();
      return writes.at(-1);
    };
    const result = {};
    try {
      result.overviewDiff = await clickCopy('[data-copy-diff-cid]');
      document.querySelector('.wb-rank-row').click();
      result.id = await clickCopy('[data-copy-id]');
      result.diff = await clickCopy('[data-copy-drawer-diff]');
      result.params = await clickCopy('[data-copy-drawer-params]');
      const execCopy = document.execCommand;
      const clipboardWrite = navigator.clipboard.writeText;
      try {
        navigator.clipboard.writeText = async () => { throw new Error('Synthetic denial'); };
        document.execCommand = command => {
          const ta = document.querySelector('#candidate-drawer textarea');
          result.fallbackText = ta?.value;
          result.fallbackInModal = command === 'copy' && document.activeElement === ta;
          return result.fallbackInModal;
        };
        document.querySelector('[data-copy-drawer-diff]').focus();
        await clickCopy('[data-copy-drawer-diff]');
        result.fallbackClean = !document.querySelector('#candidate-drawer textarea');
        result.focusRestored = document.activeElement.matches('[data-copy-drawer-diff]');
      } finally {
        document.execCommand = execCopy;
        navigator.clipboard.writeText = clipboardWrite;
      }
      document.querySelector('#candidate-drawer [data-close-dialog]').click();
      document.querySelector('[data-tab=brain]').click();
      const wrap = document.querySelector('[data-program-switcher]');
      const versions = [...wrap.querySelectorAll('[data-prog-ver]')];
      result.labels = versions.map(b => b.textContent);
      result.before = await clickCopy('[data-copy-program]');
      result.formatted = wrap.querySelector('[data-prog-md-view]').innerHTML;
      result.rawHidden = getComputedStyle(wrap.querySelector('[data-prog-raw-view]')).display === 'none';
      versions[1].click();
      result.after = await clickCopy('[data-copy-program]');
      document.querySelector('[data-prog-mode=raw]').click();
      result.raw = wrap.querySelector('[data-prog-raw-view]').textContent;
      result.formattedHidden = getComputedStyle(wrap.querySelector('[data-prog-md-view]')).display === 'none';
      result.rawVisible = wrap.querySelector('[data-prog-raw-view]').checkVisibility();
      result.unsafeTags = wrap.querySelectorAll('[data-prog-md-view] script, [data-prog-md-view] img').length;
      versions[0].click();
      result.back = await clickCopy('[data-copy-program]');
      result.labelsAfter = versions.map(b => b.textContent);
      result.shortButtons = versions.every(b => b.textContent.length < 40 && b.getBoundingClientRect().height <= 32);
      result.width = document.documentElement.scrollWidth;
      document.querySelector('[data-prog-mode=formatted]').click();
      document.querySelector('[data-tab=overview]').click();
      return result;
    } finally {
      if (original) Object.defineProperty(navigator, 'clipboard', original);
      else delete navigator.clipboard;
    }
  }).toString() + ')()');
  const diff = " \n--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n" + ("+print('synthetic <&> λ')" + "x".repeat(750) + "\n").repeat(400) + '\n ';
  assert.ok(diff.length > 200_000, 'Large copy fixture exceeds message-size pitfalls');
  assert.equal(state.overviewDiff, diff, 'Overview copies exact captured diff, not its 26-line preview');
  assert.equal(state.diff, diff, 'Drawer copies the entire captured diff including whitespace');
  assert.equal(state.fallbackText, diff, 'Clipboard rejection falls back without changing text');
  assert.ok(state.fallbackInModal && state.fallbackClean && state.focusRestored,
    'Fallback textarea is focusable inside the modal, cleaned up, and focus is restored');
  assert.equal(state.id, 'synthetic-run-A-candidate-47', 'Copy uses canonical ID');
  assert.deepEqual(JSON.parse(state.params), Object.fromEntries(Array.from({length: 20}, (_, i) => ['parameter-' + i, [i, 'λ<&>']])));
  const active = '\r\n# Synthetic strategy\r\n\r\n**Keep** `exact text`.\r\n\r\n- Measure first\r\n- Keep evidence\r\n';
  const draft = '# Draft\n\n<!--<script>\n</ScRiPt><img src=x onerror=alert(1)>\n\n```py\nx < 3\n```\n';
  assert.equal(state.before, active);
  assert.equal(state.after, draft);
  assert.equal(state.raw, draft);
  assert.equal(state.back, active);
  assert.deepEqual(state.labels, ['v0 · 50% · active', 'v1 · 75% · best']);
  assert.deepEqual(state.labelsAfter, state.labels, 'Switching versions never replaces button text with Markdown');
  assert.match(state.formatted, /<h1>Synthetic strategy<\/h1>/);
  assert.match(state.formatted, /<strong>Keep<\/strong>/);
  assert.ok(state.rawHidden && state.formattedHidden && state.rawVisible && state.shortButtons);
  assert.equal(state.unsafeTags, 0, 'Markdown never produces executable tags');
  assert.ok(state.width <= viewportWidth, 'Program-only Brain layout fits the viewport');
}

async function testLineageLogoLayout(cdp) {
  for (const theme of ['overprint-pop', 'overprint-night']) {
    const state = await cdp.evaluate('(' + (function (theme) {
      const root = document.documentElement;
      root.dataset.theme = theme;
      const nodes = [...document.querySelectorAll('.lineage .op-node')];
      const sample = node => {
        const name = node.querySelector('.wb-node-name');
        const marks = node.querySelector('.wb-llm-marks');
        const nameStyle = getComputedStyle(name);
        const parentStyle = getComputedStyle(node.querySelector('b'));
        const icons = [...marks.querySelectorAll('svg')].map(svg => {
          const box = svg.getBoundingClientRect();
          return {width: box.width, height: box.height, color: getComputedStyle(svg).color};
        });
        return {nameHeight: name.getBoundingClientRect().height,
          background: nameStyle.backgroundColor, color: nameStyle.color,
          parentColor: parentStyle.color, row: nameStyle.gridRowStart,
          marksDisplay: getComputedStyle(marks).display, icons};
      };
      const details = document.querySelector('.wb-lineage-details');
      return {selected: sample(nodes.find(n => n.getAttribute('aria-pressed') === 'true')),
        unselected: sample(nodes.find(n => n.getAttribute('aria-pressed') !== 'true')),
        collapsed: !details.open, summary: details.querySelector('summary').textContent,
        drawersHidden: [...document.querySelectorAll('dialog:not([open])')].every(d => getComputedStyle(d).display === 'none')};
    }).toString() + ')(' + JSON.stringify(theme) + ')');
    for (const node of [state.selected, state.unselected]) {
      assert.equal(node.background, 'rgba(0, 0, 0, 0)', 'Name is not a filled status chip');
      assert.equal(node.color, node.parentColor, 'Name inherits selected/unselected contrast');
      assert.equal(node.row, 'auto');
      assert.ok(node.nameHeight > 12 && node.nameHeight < 21, 'Name keeps text line height, not the vendor span height');
      assert.equal(node.marksDisplay, 'flex', 'Inline flex marks are blockified as a flex item');
      assert.equal(node.icons.length, 2, 'Model and host marks render');
      for (const icon of node.icons) {
        assert.equal(icon.width, 13);
        assert.equal(icon.height, 13);
        assert.equal(icon.color, node.parentColor);
      }
    }
    assert.ok(state.collapsed && state.drawersHidden);
    assert.equal(state.summary, 'Capture details');
  }
  await cdp.evaluate("document.documentElement.dataset.theme = 'overprint-pop'");
}

// Trials & diffs: one table that fills the view, sorts, filters, pages, moves by keyboard,
// opens rows in the drawer and compares two picked rows.
const TABLE = '[data-panel=trials] .wb-view:not([hidden]) [data-trials-table]';
async function tableState(cdp) {
  return cdp.evaluate(`(() => {
    const t = document.querySelector('${TABLE}');
    const rows = [...t.querySelectorAll('tbody tr[data-row]')];
    const num = text => text === '—' ? null : Number(text);
    return {
      rows: rows.length,
      keys: rows.map(tr => tr.dataset.row),
      cids: rows.map(tr => tr.dataset.rowCandidate),
      scores: rows.map(tr => num(tr.querySelector('.wb-cell-score').textContent)),
      models: rows.map(tr => tr.querySelector('.wb-op-label').textContent),
      statuses: rows.map(tr => tr.querySelector('.wb-cell-status').textContent),
      page: t.querySelector('[data-table-page]').textContent,
      scope: t.querySelector('[data-table-scope]').textContent,
      sorts: Object.fromEntries([...t.querySelectorAll('th[data-sort-key]')]
        .map(th => [th.dataset.sortKey, th.getAttribute('aria-sort')])),
      compare: !t.querySelector('[data-compare-root]').hidden,
      labels: [...t.querySelectorAll('[data-compare-label-a], [data-compare-label-b]')]
        .map(el => el.textContent),
      cells: t.querySelectorAll('[data-compare-strip] .wb-delta-cell:not(.wb-delta-none)').length,
      current: t.querySelector('tr[data-current]')?.dataset.row || '',
      q: t.querySelector('[data-table-q]').value,
      status: t.querySelector('[data-table-status]').value,
      model: t.querySelector('[data-table-model]').value,
    };
  })()`);
}
async function tableDo(cdp, script) {
  await cdp.evaluate(`(() => { const t = document.querySelector('${TABLE}'); ${script} })()`);
}
async function testTrialsTable(cdp, width) {
  let state = await tableState(cdp);
  assert.equal(state.rows, 25, 'One page of 25 rows');
  assert.equal(state.page, 'Page 1 of 2');
  assert.match(state.scope, /^Offline capture · 50 captured candidates$/);
  assert.equal(state.sorts.rank, 'ascending', 'Rank is the opening order');
  assert.equal(state.cids[0], 'synthetic-run-A-candidate-47', 'Leader first');
  // Layout: full width, the remaining window height, a sticky head over an internal scroll.
  const layout = await cdp.evaluate(`(async () => {
    const t = document.querySelector('${TABLE}');
    const scroll = t.querySelector('[data-table-scroll]');
    const main = document.querySelector('.wb-main');
    const view = t.closest('.wb-view').getBoundingClientRect();
    const box = scroll.getBoundingClientRect();
    const result = {width: box.width, view: view.width, top: box.top, bottom: box.bottom,
      inner: scroll.scrollHeight > scroll.clientHeight,
      overflow: scroll.scrollHeight - scroll.clientHeight,
      page: document.documentElement.scrollHeight - innerHeight,
      mainOver: main.scrollHeight - main.clientHeight, height: innerHeight,
      dock: document.querySelector('.wb-dock').getBoundingClientRect().top};
    scroll.scrollTop = Math.min(200, scroll.scrollHeight - scroll.clientHeight);
    scroll.scrollLeft = 400;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const head = t.querySelector('thead th:nth-child(5)').getBoundingClientRect();
    const first = t.querySelector('tbody tr td:nth-child(1)').getBoundingClientRect();
    const second = t.querySelector('tbody tr td:nth-child(2)').getBoundingClientRect();
    const inner = scroll.getBoundingClientRect();
    Object.assign(result, {headTop: head.top - inner.top, firstLeft: first.left - inner.left,
      secondLeft: second.left - inner.left, sideways: scroll.scrollWidth > scroll.clientWidth,
      scrolledTop: scroll.scrollTop, scrolledLeft: scroll.scrollLeft});
    scroll.scrollTop = 0;
    scroll.scrollLeft = 0;
    return result;
  })()`);
  assert.ok(Math.abs(layout.width - layout.view) <= 1, 'Table fills the view width: ' + JSON.stringify(layout));
  assert.ok(layout.inner && layout.scrolledTop > 0,
    'The table body scrolls internally: ' + JSON.stringify(layout));
  assert.ok(Math.abs(layout.headTop) <= 1, 'Header row stays at the top while the body scrolls');
  assert.ok(layout.page <= 1 && layout.mainOver <= 1,
    'No page-level scroll is needed to reach or use the table at ' + width + ': ' + JSON.stringify(layout));
  assert.ok(layout.bottom <= (width < 760 ? layout.dock : layout.height) + 1, 'Table ends inside the window');
  if (width < 760) {
    assert.ok(layout.sideways && layout.scrolledLeft > 0, 'Phones scroll the table sideways');
    assert.ok(Math.abs(layout.firstLeft) <= 1 && Math.abs(layout.secondLeft - 64) <= 1,
      'Rank and candidate columns stay put while the row scrolls: ' + JSON.stringify(layout));
  }
  // Sort: score ascending is best first for a minimized loss, then descending.
  await tableDo(cdp, "t.querySelector('[data-sort=score]').click()");
  state = await tableState(cdp);
  assert.equal(state.sorts.score, 'ascending');
  assert.equal(state.sorts.rank, 'none');
  assert.deepEqual(state.scores, [...state.scores].sort((a, b) => a - b), 'Scores ascend');
  await tableDo(cdp, "t.querySelector('[data-sort=score]').click()");
  state = await tableState(cdp);
  assert.equal(state.sorts.score, 'descending');
  assert.deepEqual(state.scores, [...state.scores].sort((a, b) => b - a), 'Scores descend');
  // Filters: model, status and text search narrow the rows and say so.
  await tableDo(cdp, `const m = t.querySelector('[data-table-model]');
    m.value = 'openai:gpt-5.4-mini'; m.dispatchEvent(new Event('change'));`);
  state = await tableState(cdp);
  assert.equal(state.rows, 8, 'Model filter');
  assert.ok(state.models.every(model => model === 'openai:gpt-5.4-mini'));
  assert.match(state.scope, /^Offline capture · 8 shown · 50 captured candidates$/);
  await tableDo(cdp, `const m = t.querySelector('[data-table-model]');
    m.value = ''; m.dispatchEvent(new Event('change'));
    const s = t.querySelector('[data-table-status]');
    s.value = 'rejected'; s.dispatchEvent(new Event('change'));`);
  state = await tableState(cdp);
  assert.deepEqual(state.cids, ['synthetic-run-A-candidate-failed'], 'Status filter');
  await tableDo(cdp, `const s = t.querySelector('[data-table-status]');
    s.value = ''; s.dispatchEvent(new Event('change'));
    const q = t.querySelector('[data-table-q]');
    q.value = 'candidate-4'; q.dispatchEvent(new Event('input'));`);
  state = await tableState(cdp);
  assert.equal(state.rows, 9, 'Search matches candidate-4 and 40-47');
  await tableDo(cdp, `const q = t.querySelector('[data-table-q]');
    q.value = ''; q.dispatchEvent(new Event('input'));
    t.querySelector('[data-sort=rank]').click();`);
  // Pagination.
  const firstPage = (await tableState(cdp)).keys;
  await tableDo(cdp, "t.querySelector('[data-table-next]').click()");
  state = await tableState(cdp);
  assert.equal(state.page, 'Page 2 of 2');
  assert.equal(state.rows, 25);
  assert.ok(state.keys.every(k => !firstPage.includes(k)), 'Page two holds the other rows');
  await tableDo(cdp, "t.querySelector('[data-table-prev]').click()");
  // Fixed mark slot: one-mark and two-mark model names start at the same x.
  await tableDo(cdp, "t.querySelector('[data-sort=model]').click()");
  const marks = await cdp.evaluate(`(() => {
    const t = document.querySelector('${TABLE}');
    const cells = [...t.querySelectorAll('tbody .wb-op-cell')];
    const at = cell => cell.querySelector('.wb-op-label').getBoundingClientRect().left;
    const one = cells.find(c => c.querySelectorAll('svg').length === 1);
    const two = cells.find(c => c.querySelectorAll('svg').length === 2);
    const ranks = [...document.querySelectorAll('[data-panel=overview] .wb-rank-row')];
    const name = row => row.querySelector('.wb-rank-id > span[title]');
    const rankOne = ranks.find(r => r.querySelectorAll('svg').length === 1);
    const rankTwo = ranks.find(r => r.querySelectorAll('svg').length === 2);
    return {table: one && two ? at(one) - at(two) : null,
      slots: [...new Set([...document.querySelectorAll('.wb-mark-slot')]
        .filter(slot => slot.checkVisibility()).map(slot => slot.getBoundingClientRect().width))],
      rankOne: Boolean(rankOne), rankTwo: Boolean(rankTwo),
      rankNames: rankOne && rankTwo ? [name(rankOne).offsetLeft, name(rankTwo).offsetLeft] : null};
  })()`);
  assert.equal(marks.table, 0, 'One- and two-mark rows start the model name at one x');
  assert.deepEqual(marks.slots, [40], 'Every visible mark slot is the same 40px wide');
  assert.ok(marks.rankOne && marks.rankTwo && marks.rankNames[0] === marks.rankNames[1],
    'Leaderboard names line up after one or two marks: ' + JSON.stringify(marks));
  await tableDo(cdp, "t.querySelector('[data-sort=rank]').click()");
  // Keyboard: focus a row, ↓ moves the row focus, Enter opens it in the drawer.
  await tableDo(cdp, "t.querySelector('tbody tr[data-row]').focus()");
  await cdp.send('Input.dispatchKeyEvent', {type: 'keyDown', key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40});
  await cdp.send('Input.dispatchKeyEvent', {type: 'keyUp', key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40});
  const focused = await cdp.evaluate(`({row: document.activeElement.dataset.row || '',
    cid: document.activeElement.dataset.rowCandidate || '',
    tab: document.activeElement.tabIndex})`);
  state = await tableState(cdp);
  assert.equal(focused.row, state.keys[1], 'Arrow down moves focus to the next row');
  assert.equal(focused.tab, 0, 'Roving tabindex follows the focused row');
  assert.equal(state.current, state.keys[1]);
  await key(cdp, 'Enter', '\r');
  const opened = await cdp.evaluate(`({open: document.querySelector('#candidate-drawer').open,
    id: document.querySelector('#candidate-drawer [data-drawer-id]').textContent})`);
  assert.deepEqual(opened, {open: true, id: focused.cid}, 'Enter opens the focused row');
  await cdp.evaluate("document.querySelector('#candidate-drawer [data-close-dialog]').click()");
  // A click opens a row; its drawer carries the diff copy, metrics and evidence hooks.
  await tableDo(cdp, "t.querySelectorAll('tbody tr[data-row]')[2].querySelector('.wb-cell-cand').click()");
  const clicked = await cdp.evaluate(`({open: document.querySelector('#candidate-drawer').open,
    id: document.querySelector('#candidate-drawer [data-drawer-id]').textContent,
    metrics: document.querySelectorAll('#candidate-drawer [data-drawer-kvs] .wb-metric').length})`);
  assert.deepEqual(clicked, {open: true, id: state.cids[2], metrics: 1}, 'Row click opens the drawer');
  await cdp.evaluate("document.querySelector('#candidate-drawer [data-close-dialog]').click()");
  // Compare: tick one row, Shift-click another; the delta strip and both diffs appear.
  await tableDo(cdp, "t.querySelectorAll('tbody tr[data-row]')[0].querySelector('[data-pick]').click()");
  state = await tableState(cdp);
  assert.ok(state.compare, 'One pick opens the compare panes');
  assert.equal(state.labels[1], 'B · pick a second row');
  await tableDo(cdp, `t.querySelectorAll('tbody tr[data-row]')[3].querySelector('.wb-cell-status')
    .dispatchEvent(new MouseEvent('click', {bubbles: true, shiftKey: true}))`);
  state = await tableState(cdp);
  assert.ok(state.labels[0].startsWith('A · 47 · ') && state.labels[1].startsWith('B · '),
    'A and B panes: ' + JSON.stringify(state.labels));
  assert.equal(state.cells, 1, 'Directional delta for the shared metric');
  assert.equal(await cdp.evaluate("document.querySelector('#candidate-drawer').open"), false,
    'Shift-click compares instead of opening');
  if (width === 1440 || width === 390) {
    await viewShot(cdp, `trials-table-${width}.png`);
  }
  await tableDo(cdp, "t.querySelector('[data-compare-clear]').click()");
  assert.equal((await tableState(cdp)).compare, false, 'Clear hides the compare panes');
  if (width === 320) await viewShot(cdp, 'trials-table-320.png');
}

// An exported report keeps the table's search, sort, row and compared pair in its own hash.
async function testTableHash(cdp) {
  await tableDo(cdp, `const q = t.querySelector('[data-table-q]');
    q.value = 'candidate-4'; q.dispatchEvent(new Event('input'));
    t.querySelector('[data-sort=score]').click();
    t.querySelector('[data-sort=score]').click();
    const rows = t.querySelectorAll('tbody tr[data-row]');
    rows[0].querySelector('[data-pick]').click();`);
  await tableDo(cdp, `t.querySelectorAll('tbody tr[data-row]')[2].querySelector('[data-pick]').click();
    t.querySelectorAll('tbody tr[data-row]')[1].focus();
    t.querySelectorAll('tbody tr[data-row]')[1].dispatchEvent(
      new KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true}));`);
  const before = await tableState(cdp);
  const hash = await cdp.evaluate('location.hash');
  assert.match(hash, /^#trials\?q=candidate-4&sort=-score&row=[^&]+&compare=[^&]+%2C[^&]+$/, hash);
  assert.ok(!/token|Bearer/.test(hash));
  const loads = cdp.loaded.size;
  await cdp.send('Page.reload', {});
  await waitUntil(() => cdp.loaded.size > loads, 'Report reload');
  await settle(cdp);
  const after = await tableState(cdp);
  assert.deepEqual(
    [after.q, after.sorts.score, after.keys, after.current, after.compare, after.labels],
    [before.q, 'descending', before.keys, before.current, true, before.labels],
    'Search, sort, focused row and compared pair survive a reload');
  assert.equal(await cdp.evaluate('location.hash'), hash);
}

// Playback replays observations from the first trial; the scrubber is a real timeline.
async function testPlayback(cdp, width) {
  const read = () => cdp.evaluate(`(() => {
    const fig = document.querySelector('[data-panel=overview] [data-playback]');
    const dots = [...fig.querySelectorAll('[data-at]')];
    return {shown: dots.filter(g => g.style.display !== 'none').length, total: dots.length,
      readout: fig.querySelector('[data-playback-readout]').textContent,
      replaying: fig.hasAttribute('data-replaying'),
      head: fig.querySelector('[data-playhead]').style.display,
      clipped: fig.querySelector('[data-series=best-observed]').hasAttribute('clip-path'),
      pressed: fig.querySelector('[data-playback-play]').getAttribute('aria-pressed'),
      bar: (() => { const r = fig.querySelector('.wb-playback').getBoundingClientRect();
        return r.left >= -1 && r.right <= innerWidth + 1 && r.height > 0; })()};
  })()`);
  let state = await read();
  assert.equal(state.shown, state.total, 'Full chart by default');
  assert.ok(state.readout.startsWith('All ' + state.total + '/' + state.total), state.readout);
  assert.ok(state.bar, 'Playback controls fit at ' + width);
  await cdp.evaluate(`(() => {
    const r = document.querySelector('[data-panel=overview] [data-playback-range]');
    r.value = '400'; r.dispatchEvent(new Event('input'));
  })()`);
  state = await read();
  assert.ok(state.shown > 0 && state.shown < state.total, 'Scrubbing hides later observations');
  assert.ok(state.replaying && state.clipped && state.head === '', 'Best line clipped at the playhead');
  assert.match(state.readout, /^t\+\d+:\d\d(:\d\d)? · \d+\/48 observations · best [\d.]+$/);
  if (width === 1440 || width === 390) {
    await cdp.evaluate("document.querySelector('[data-panel=overview] [data-playback]').scrollIntoView({block: 'center'})");
    await viewShot(cdp, `overview-playback-${width}.png`);
  }
  await cdp.evaluate("document.querySelector('[data-panel=overview] [data-playback-play]').click()");
  state = await read();
  assert.equal(state.pressed, 'true', 'Play toggles to Pause');
  await new Promise(resolve => setTimeout(resolve, 300));
  await cdp.evaluate("document.querySelector('[data-panel=overview] [data-playback-play]').click()");
  await cdp.evaluate(`(() => {
    const r = document.querySelector('[data-panel=overview] [data-playback-range]');
    r.value = '1000'; r.dispatchEvent(new Event('input'));
  })()`);
  state = await read();
  assert.ok(!state.replaying && !state.clipped && state.shown === state.total, 'Scrub to end restores');
}

// Lineage zoom: Fit shrinks the plane into the viewport; Ctrl+wheel zooms; reset returns to 100%.
async function testLineageZoom(cdp, width) {
  const read = () => cdp.evaluate(`(() => {
    const net = document.querySelector('[data-panel=lineage] .wb-lineage');
    const vp = net.querySelector('.op-net-viewport').getBoundingClientRect();
    const plane = net.querySelector('.wb-net-plane').getBoundingClientRect();
    const tools = net.querySelector('.wb-net-tools').getBoundingClientRect();
    return {zoom: Number(net.dataset.zoom || 1), level: net.querySelector('[data-net-zoom-level]').textContent,
      fits: plane.width <= vp.width + 1 && plane.height <= vp.height + 1,
      vpHeight: vp.height, viewport: innerHeight,
      toolsIn: tools.right <= innerWidth + 1 && tools.left >= -1,
      cx: vp.left + vp.width / 2, cy: vp.top + vp.height / 2};
  })()`);
  let state = await read();
  assert.ok(state.toolsIn, 'Zoom tools are visible at ' + width);
  assert.ok(state.vpHeight >= 300 && state.vpHeight <= state.viewport, 'Graph fills the screen height');
  await cdp.evaluate("document.querySelector('[data-panel=lineage] [data-net-zoom=fit]').click()");
  state = await read();
  assert.ok(state.zoom < 1 && state.fits, 'Fit shows the whole graph: ' + JSON.stringify(state));
  assert.equal(state.level, Math.round(state.zoom * 100) + '%');
  // Bring the graph into view before pinching it, as a reader would: on a short phone the
  // centre of a tall graph can sit under the dock.
  await cdp.evaluate("document.querySelector('[data-panel=lineage] .wb-lineage').scrollIntoView({block: 'start'})");
  if (width === 1440 || width === 390) await viewShot(cdp, `lineage-fit-${width}.png`);
  // Re-measure after scrolling the graph into view.
  state = await read();
  const before = state.zoom;
  await cdp.send('Input.dispatchMouseEvent', {type: 'mouseWheel', x: state.cx, y: state.cy,
    deltaX: 0, deltaY: -40, modifiers: 2});
  await new Promise(resolve => setTimeout(resolve, 50));
  state = await read();
  assert.ok(state.zoom > before, 'Ctrl + wheel (trackpad pinch) zooms in: ' + JSON.stringify(state));
  await cdp.evaluate("document.querySelector('[data-panel=lineage] [data-net-zoom=reset]').click()");
  state = await read();
  assert.equal(state.level, '100%');
  await cdp.evaluate("document.querySelector('[data-panel=lineage] [data-net-zoom=focus]').click()");
}

async function main() {
  // Operators must supply only the generated synthetic demo, never campaign data.
  assert.ok((await readFile(demo, 'utf8')).includes(title), 'Generate the synthetic demo first');
  await mkdir(output, { recursive: true });
  // Never let a previous invocation's screenshots masquerade as this run's evidence.
  for (const name of ['lineage-desktop.png', 'score-desktop.png', 'lineage-mobile.png',
    'score-mobile.png', 'score-short-desktop.png', 'campaign-served-desktop.png',
    'trials-table-1440.png', 'trials-table-390.png', 'trials-table-320.png']) {
    await rm(new URL(name, output), { force: true });
  }
  const profile = await mkdtemp(join(tmpdir(), 'swarm-report-view-'));
  let chrome;
  let server;
  let exited;
  let cdp;
  let startupError;
  let stderr = '';
  try {
    chrome = spawn(process.env.CHROME_BIN || 'google-chrome', [
      '--headless', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
      '--disable-background-networking', '--remote-debugging-address=127.0.0.1',
      '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank',
    ], { stdio: ['ignore', 'ignore', 'pipe'] });
    exited = new Promise(resolve => chrome.once('close', resolve));
    chrome.once('error', error => {
      startupError = new Error(`Could not launch Google Chrome; install it or set CHROME_BIN (${error.code})`);
    });
    chrome.stderr.on('data', chunk => { stderr = (stderr + chunk.toString()).slice(-8_000); });
    const port = await waitUntil(async () => {
      if (startupError) throw startupError;
      if (chrome.exitCode !== null || chrome.signalCode !== null) {
        throw new Error(`Chrome exited before CDP was ready: ${stderr}`);
      }
      try {
        const text = await readFile(join(profile, 'DevToolsActivePort'), 'utf8');
        const value = Number(text.split('\n')[0]);
        return Number.isInteger(value) && value > 0 && value < 65536 ? value : false;
      } catch (error) {
        if (error.code !== 'ENOENT') throw error;
        return false;
      }
    }, 'Chrome startup', 30_000, () => stderr ? '\n' + stderr : '');
    const response = await bounded(fetch(`http://127.0.0.1:${port}/json/list`, {
      signal: AbortSignal.any([signal, AbortSignal.timeout(5_000)]),
    }), 'Chrome target discovery');
    assert.ok(response.ok, 'Chrome CDP target discovery');
    const targets = await bounded(response.json(), 'Chrome target list');
    const target = targets.find(item => item.type === 'page' && item.url === 'about:blank');
    assert.ok(target?.webSocketDebuggerUrl, 'Isolated Chrome page target');
    cdp = new CDP(target.webSocketDebuggerUrl);
    await bounded(cdp.opened, 'Chrome CDP connection');
    await cdp.send('Page.enable');
    await cdp.send('Page.setLifecycleEventsEnabled', { enabled: true });
    await cdp.send('Runtime.enable');
    await cdp.send('Log.enable');
    // Catch CSP failures, async page errors and rejected promises from the first document.
    await cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: `
      window.__smokeErrors = [];
      addEventListener('error', event => window.__smokeErrors.push(event.message || 'Resource error'));
      addEventListener('unhandledrejection', event => window.__smokeErrors.push(String(event.reason)));
      addEventListener('securitypolicyviolation', event => window.__smokeErrors.push(event.violatedDirective));
    ` });
    for (const [width, height] of [[1440, 1000], [1440, 700], [390, 844], [320, 640]]) {
      viewportWidth = width;
      await cdp.send('Emulation.setDeviceMetricsOverride', {
        width, height, deviceScaleFactor: 1, mobile: width < 760,
      });
      const navigation = await cdp.send('Page.navigate', { url: demo.href });
      assert.equal(navigation.errorText, undefined, 'Synthetic demo navigation');
      await waitUntil(() => cdp.loaded.has(navigation.loaderId), 'Demo load');
      assert.equal(await cdp.evaluate('location.href'), demo.href);
      await settle(cdp);
      await assertPanel(cdp, 'overview', width);
      await testDrawers(cdp);
      await testChart(cdp, width);
      await testCandidateDrawer(cdp);
      await testExactCopiesAndBrain(cdp);
      await testPlayback(cdp, width);
      await assertPanel(cdp, 'overview', width);
      if (width === 390) {
        // Mobile reading order is hero, leaderboard, chart, then the diff.
        const tops = await cdp.evaluate(`['.wb-hero-grid', '.wb-ranks', '.wb-chart-panel', '.wb-diff-panel']
          .map(selector => document.querySelector(selector).getBoundingClientRect().top)`);
        assert.deepEqual(tops, [...tops].sort((a, b) => a - b), 'Hero, leaderboard, chart, diff');
        const current = await cdp.evaluate(`(() => {
          const style = getComputedStyle(document.querySelector('.wb-dock [aria-current]'));
          return [style.borderTopWidth, style.backgroundColor, style.borderLeftWidth];
        })()`);
        assert.deepEqual(current, ['2px', 'rgba(0, 0, 0, 0)', '0px'],
          'Active dock tab is a top rule, not a box');
      }
      assert.equal(await cdp.evaluate("document.querySelectorAll('.score [data-series=best-observed]').length"), 1);
      assert.equal(await cdp.evaluate("document.querySelectorAll('.score [data-observation]').length"), 48);
      await screenshot(cdp, height === 700 ? 'score-short-desktop.png' :
        width === 1440 ? 'score-desktop.png' : width === 320 ? 'score-narrow-mobile.png' : 'score-mobile.png');
      // Use the actual tab keyboard interaction on desktop or dock on mobile.
      if (width === 1440) {
        await cdp.evaluate("document.querySelector('[data-tab=overview]').focus()");
        for (let step = 0; step < 2; step++) {
          await cdp.send('Input.dispatchKeyEvent', {type: 'keyDown', key: 'ArrowRight', code: 'ArrowRight'});
          await cdp.send('Input.dispatchKeyEvent', {type: 'keyUp', key: 'ArrowRight', code: 'ArrowRight'});
        }
      } else {
        await cdp.evaluate("document.querySelector('[data-dock-tab=lineage]').click()");
      }
      await assertPanel(cdp, 'lineage', width);
      await testLineageLogoLayout(cdp);
      assert.ok(await cdp.evaluate(`[...document.querySelectorAll('[data-parent]')].every(edge =>
        !edge.hasAttribute('marker-end') && /^M [\\d.]+ [\\d.]+( [HV] [\\d.]+)+$/.test(edge.getAttribute('d'))
          && edge.querySelector('title').textContent.includes('opacity'))`),
        'Orthogonal connectors without arrowheads expose parent/child opacity tooltips');
      // Generation is the X axis: every captured parent chip sits wholly left of its child.
      assert.ok(await cdp.evaluate(`(() => {
        const box = id => [...document.querySelectorAll('.lineage [data-candidate]')]
          .find(node => node.dataset.candidate === id).getBoundingClientRect();
        return [...document.querySelectorAll('[data-parent]')].every(edge =>
          box(edge.dataset.parent).right <= box(edge.dataset.child).left);
      })()`), 'Parents are left of their children');
      const chips = await cdp.evaluate(`[...document.querySelectorAll('.lineage [data-candidate]')].map(node => {
        const rect = node.getBoundingClientRect();
        return [Math.round(rect.left), Math.round(rect.top), Math.round(rect.width), Math.round(rect.height)];
      })`);
      assert.equal(new Set(chips.map(chip => chip[0] + ':' + chip[1])).size, 50, 'No two chips overlap');
      assert.ok(chips.every(chip => chip[2] >= 120 && chip[3] >= 40), 'Chips are legible, not a squashed cluster');
      const decay = await cdp.evaluate("[...document.querySelectorAll('[data-parent]')].filter(e=>e.dataset.highlighted==='false').map(e=>+e.dataset.opacity)");
      assert.ok(new Set(decay).size > 1, 'Older nonselected generations have distinct faded opacity');
      await cdp.evaluate("document.querySelector('.chart-node').focus()");
      await key(cdp, 'Enter', '\r');
      assert.match(await cdp.evaluate("document.querySelector('.graph-selection').textContent"),
        /synthetic-run-A-candidate-0/, 'Keyboard point inspection shows exact candidate');
      assert.equal(await cdp.evaluate("document.querySelector('#candidate-drawer').open"), true,
        'Selecting node opens candidate drawer');
      await cdp.evaluate("document.querySelector('#candidate-drawer [data-close-dialog]').click()");
      assert.equal(await cdp.evaluate("document.querySelectorAll('[data-highlighted=true]').length"), 0,
        'Selecting root highlights no unrelated edges');
      await cdp.evaluate(`[...document.querySelectorAll('.chart-node')]
        .find(node => node.dataset.candidate === 'synthetic-run-A-candidate-3')
        .dispatchEvent(new MouseEvent('click'))`);
      await cdp.evaluate("document.querySelector('#candidate-drawer [data-close-dialog]').click()");
      const inspected = await cdp.evaluate(`[...document.querySelectorAll('[data-highlighted=true]')]
        .map(edge => [edge.dataset.parent, edge.dataset.child, +edge.getAttribute('stroke-opacity')])`);
      assert.ok(inspected.length > 0 && inspected.every(edge => edge[2] === .95),
        'Inspected ancestry stays bright');
      assert.ok(inspected.some(edge => edge[1] === 'synthetic-run-A-candidate-3'));
      // The ancestry rail lists the same chain, root first, with a change on every step.
      const rail = await cdp.evaluate(`[...document.querySelectorAll('[data-panel=lineage] [data-rail-list] .wb-rail-btn')]
        .map(step => [step.dataset.selectCandidate, step.querySelector('.wb-delta').textContent])`);
      assert.equal(rail.length, inspected.length + 1, 'One rail step per traced candidate');
      assert.equal(rail[0][0], 'synthetic-run-A-candidate-0');
      assert.equal(rail[0][1], 'root');
      assert.equal(rail.at(-1)[0], 'synthetic-run-A-candidate-3');
      assert.ok(rail.slice(1).every(step => /^[+-]\d/.test(step[1])), 'Signed parent → child change');
      assert.equal(await cdp.evaluate(`document.querySelector('.lineage [aria-pressed=true]').dataset.candidate`),
        'synthetic-run-A-candidate-3');
      await cdp.evaluate("document.activeElement.blur()");
      if (height !== 700) await testLineageZoom(cdp, width);
      if (height !== 700) {
        await screenshot(cdp, width === 1440 ? 'lineage-desktop.png' : 'lineage-mobile.png');
      }
      await cdp.evaluate(`document.querySelector(${JSON.stringify(
        width < 760 ? '[data-dock-tab=trials]' : '[data-tab=trials]')}).click()`);
      await settle(cdp);
      await assertPanel(cdp, 'trials', width);
      await testTrialsTable(cdp, width);
      if (width === 1440 && height === 1000) await testTableHash(cdp);
      assert.deepEqual(await cdp.evaluate('window.__smokeErrors'), [], 'No page/CSP errors');
    }
    const comparison = new URL('synthetic-comparison.html', demo);
    const compared = await cdp.send('Page.navigate', {url: comparison.href});
    await waitUntil(() => cdp.loaded.has(compared.loaderId), 'Comparison load');
    await cdp.evaluate(`document.querySelector('[data-tab=lineage]').click();
      const picker = document.querySelector('[data-run-selector]');
      picker.value = '1'; picker.dispatchEvent(new Event('change'));`);
    const selectedRuns = await cdp.evaluate(`[...document.querySelectorAll('[data-run]')]
      .filter(run=>!run.hidden).map(run=>run.dataset.run)`);
    assert.deepEqual(selectedRuns, ['1', '1', '1', '1', '1'],
      'Campaign switch updates both views and all three evidence panels');
    await cdp.evaluate("document.querySelector('[data-tab=overview]').click()");
    assert.equal(await cdp.evaluate(`document.querySelector('[data-panel=overview] [data-run="1"] [data-campaign]').dataset.campaign`),
      'synthetic-run-B', 'Hill climb uses selected run, not pooled running best');

    // An exported report opens `#tab/candidate/id` and keeps its hash in step with the reader.
    const reportLink = demo.href + '#lineage/candidate/' +
      encodeURIComponent('synthetic-run-A-candidate-3');
    const linkedReport = await cdp.send('Page.navigate', {url: reportLink});
    await waitUntil(() => cdp.loaded.has(linkedReport.loaderId), 'Linked report load');
    assert.deepEqual(await cdp.evaluate(`({
      lineage: !document.querySelector('[data-panel=lineage]').hidden,
      open: document.querySelector('#candidate-drawer').open,
      id: document.querySelector('#candidate-drawer [data-drawer-id]').textContent,
    })`), {lineage: true, open: true, id: 'synthetic-run-A-candidate-3'}, 'Report deep link');
    await cdp.evaluate("document.querySelector('#candidate-drawer [data-close-dialog]').click()");
    // The dialog's close event is queued, so wait for it rather than racing it.
    await waitUntil(async () => await cdp.evaluate('location.hash') === '#lineage',
      'Closing the drawer updates the hash');
    await cdp.evaluate("document.querySelector('[data-tab=brain]').click()");
    assert.equal(await cdp.evaluate('location.hash'), '#brain', 'Tab changes update the hash');
    await cdp.evaluate("document.querySelector('.chart-node, .wb-rank-row').click()");
    assert.match(await cdp.evaluate('location.hash'), /^#\w+\/candidate\/synthetic-run-A-candidate-/);

    // Serve the actual shell against synthetic paginated API responses.
    const shell = await readFile(new URL('synthetic-server-shell.html', demo), 'utf8');
    const report = await readFile(demo, 'utf8');
    const requests = [];
    server = createServer((request, response) => {
      const url = new URL(request.url, 'http://localhost');
      if (url.pathname === '/') return response.end(shell);
      if (request.headers.authorization !== 'Bearer synthetic-read-token') {
        response.writeHead(401); return response.end();
      }
      requests.push(url.pathname + url.search);
      response.setHeader('Content-Type', 'application/json');
      if (url.pathname === '/v1/campaigns') {
        const second = url.searchParams.has('cursor');
        return response.end(JSON.stringify({
          items: Array.from({length: second ? 1 : 100}, (_, i) => ({
            id: 'campaign-' + (second ? 100 : i), data: {name: 'Synthetic ' + i},
          })), next_cursor: second ? null : 'second-page',
        }));
      }
      if (url.pathname.endsWith('/snapshot')) {
        return response.end(JSON.stringify({observed_cohorts: [], campaign_revision: 1, meter: {trials: 50}}));
      }
      response.setHeader('Content-Type', 'text/html');
      response.end(report);
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const url = 'http://127.0.0.1:' + server.address().port + '/';
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: 1440, height: 1080, deviceScaleFactor: 1, mobile: false,
    });
    const served = await cdp.send('Page.navigate', {url});
    await waitUntil(() => cdp.loaded.has(served.loaderId), 'Campaign shell load');
    await cdp.evaluate(`document.querySelector('#token').value = 'synthetic-read-token';
      document.querySelector('form').requestSubmit()`);
    await waitUntil(() => cdp.evaluate("document.querySelector('#status').textContent.includes('Read-only capture')"),
      'Authenticated campaign render');
    assert.equal(await cdp.evaluate("document.querySelector('#campaign').options.length"), 100);
    assert.equal(requests.some(path => path.includes('cursor=second-page')), false,
      'Initial campaign load stays bounded to one page');
    await cdp.evaluate("document.querySelector('#more-campaigns').click()");
    await waitUntil(() => cdp.evaluate("document.querySelector('#campaign').options.length === 101"),
      'Explicit campaign pagination loads the next page');
    assert.equal(await cdp.evaluate("document.querySelector('#campaign').options.length"), 101);
    assert.equal(await cdp.evaluate("document.querySelector('#more-campaigns').hidden"), true);
    assert.equal(await cdp.evaluate("document.querySelector('#token').value"), '');
    assert.ok(requests.some(path => path.includes('cursor=second-page')));
    const embedded = await waitUntil(async () => {
      const {targetInfos} = await cdp.send('Target.getTargets');
      return targetInfos.find(info => info.type === 'iframe');
    }, 'Isolated campaign frame');
    const {sessionId} = await cdp.send('Target.attachToTarget', {
      targetId: embedded.targetId, flatten: true,
    });
    await cdp.send('Runtime.enable', {}, sessionId);
    await waitUntil(async () => {
      const result = await cdp.send('Runtime.evaluate', {
        expression: "Boolean(document.querySelector('.wb-hero-grid'))",
        returnByValue: true,
      }, sessionId);
      return result.result.value;
    }, 'Embedded campaign workbench');
    await cdp.evaluate("document.querySelector('[data-shell-tab=lineage]').click()");
    const checked = await waitUntil(async () => {
      const result = await cdp.send('Runtime.evaluate', {
        expression: "!document.querySelector('[data-panel=lineage]').hidden && document.body.classList.contains('wb-embedded')",
        returnByValue: true,
      }, sessionId);
      return result.result.value;
    }, 'Shell tab switches embedded workbench view under strict CSP');
    assert.equal(checked, true, 'Embedded report script executes under shell CSP');
    await cdp.evaluate(`document.querySelector('#campaign').value = 'campaign-100';
      document.querySelector('#campaign').dispatchEvent(new Event('change'))`);
    await waitUntil(() => requests.includes('/v1/campaigns/campaign-100/view'), 'Select paginated campaign');
    await waitUntil(() => cdp.evaluate("document.querySelector('#status').textContent.includes('Read-only capture')"),
      'Selected campaign rendered');
    const selectedFrame = await waitUntil(async () => {
      const {targetInfos} = await cdp.send('Target.getTargets');
      return targetInfos.find(info => info.type === 'iframe' && info.targetId !== embedded.targetId);
    }, 'Selected campaign frame replaces previous navigation');
    const {sessionId: selectedSession} = await cdp.send('Target.attachToTarget', {
      targetId: selectedFrame.targetId, flatten: true,
    });
    await cdp.send('Runtime.enable', {}, selectedSession);
    const rendered = await cdp.send('Runtime.evaluate', {
      expression: `new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => {
        const main = document.querySelector('.wb-main');
        resolve(Boolean(main && main.getBoundingClientRect().width >= 280 &&
          document.querySelectorAll('.chart-node').length === 50));
      })))`, awaitPromise: true, returnByValue: true,
    }, selectedSession);
    assert.equal(rendered.result.value, true, 'Selected campaign graph is laid out before capture');
    await settle(cdp);
    await screenshot(cdp, 'campaign-served-desktop.png');
    viewportWidth = 390;
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: 390, height: 844, deviceScaleFactor: 1, mobile: true,
    });
    await settle(cdp);
    await assertMobileLayout(cdp);
    await cdp.evaluate("document.querySelector('[data-shell-dock=overview]').click()");
    const mobileFrame = await waitUntil(async () => {
      const result = await cdp.send('Runtime.evaluate', {
        expression: `!document.querySelector('[data-panel=overview]').hidden &&
          getComputedStyle(document.querySelector('.wb-dock')).display === 'none' &&
          getComputedStyle(document.querySelector('.wb-main')).overflowY === 'visible'`,
        returnByValue: true,
      }, selectedSession);
      return result.result.value;
    }, 'Mobile shell switches views without a nested dock or scroll container');
    assert.equal(mobileFrame, true);
    await screenshot(cdp, 'campaign-served-mobile.png');
    await cdp.evaluate("document.querySelector('#disconnect').click()");
    assert.equal(await cdp.evaluate("document.querySelector('iframe').hasAttribute('srcdoc')"), false);
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'), [], 'Shell CSP and page errors');
    // The standalone shell keeps its chosen theme across a reload, and nothing else.
    await cdp.evaluate(`{ const theme = document.querySelector('#swarm-theme');
      theme.value = 'ink'; theme.dispatchEvent(new Event('change')); }`);
    const reloaded = await cdp.send('Page.navigate', {url});
    await waitUntil(() => cdp.loaded.has(reloaded.loaderId), 'Campaign shell reload');
    const sticky = await cdp.evaluate(`({
      ink: document.body.classList.contains('overprint-ink'),
      theme: document.querySelector('#swarm-theme').value,
      token: document.querySelector('#token').value,
      keys: Object.keys(localStorage),
      prefs: JSON.parse(localStorage.getItem('swarm-workbench-prefs')),
    })`);
    assert.deepEqual(sticky, {ink: true, theme: 'ink', token: '', keys: ['swarm-workbench-prefs'],
      prefs: {theme: 'ink', tab: 'overview'}}, 'Standalone theme persists');
    assert.deepEqual(await cdp.evaluate('window.__smokeErrors'), [], 'Reloaded shell errors');
    assert.deepEqual(cdp.errors, [], 'No browser exceptions');
    await serviceReviewSmoke(cdp,
      await readFile(new URL('synthetic-service-shell.html', demo), 'utf8'), report, waitUntil);
    await serviceOpenAccessSmoke(cdp,
      await readFile(new URL('synthetic-service-open-shell.html', demo), 'utf8'), report, waitUntil);
    await serviceLiveSmoke(cdp,
      await readFile(new URL('synthetic-service-shell.html', demo), 'utf8'), report,
      await readFile(new URL('synthetic-demo-earlier.html', demo), 'utf8'), waitUntil);
    await serviceDeepLinkSmoke(cdp,
      await readFile(new URL('synthetic-service-shell.html', demo), 'utf8'), report, waitUntil);
    console.log(`PASS: synthetic report, desktop/mobile layout, dual campaign views, generation decay, selection, no exceptions; PNGs: ${fileURLToPath(output)}`);
  } finally {
    cdp?.socket.close();
    if (server) {
      server.closeAllConnections();
      await new Promise(resolve => server.close(resolve));
    }
    if (chrome && exited) {
      chrome.kill('SIGTERM');
      const closed = await Promise.race([exited.then(() => true), delay(3_000).then(() => false)]);
      if (!closed) {
        chrome.kill('SIGKILL');
        const killed = await Promise.race([exited.then(() => true), delay(3_000).then(() => false)]);
        assert.ok(killed, 'Chrome did not exit; retained profile for diagnosis');
      }
    }
    await rm(profile, { recursive: true, force: true });
  }
}

try {
  await main();
} catch (error) {
  console.error(error);
  process.exitCode = 1;
} finally {
  clearTimeout(deadline);
  process.removeListener('SIGINT', interrupt);
  process.removeListener('SIGTERM', interrupt);
}
