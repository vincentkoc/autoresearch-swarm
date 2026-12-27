// Native Overprint assets, themes and preserved controls in a real browser.
// Set PLAYWRIGHT_MODULE to an installed Playwright module if not in node_modules.
// BROWSER_CDP attaches to an existing browser; only this test's context is closed.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile, mkdir, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { execFileSync } from "node:child_process";

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const output = resolve(process.env.OVERPRINT_OUTPUT || "artifacts/report-view/overprint");
await mkdir(output, { recursive: true });
const graph = execFileSync(process.env.PYTHON || "python", ["-c",
  "from research_swarm.swarm.graph import render_experiment_graph_html; " +
  "from tests.control.test_experiment_graph import dataset; " +
  "print(render_experiment_graph_html(dataset()))"], {maxBuffer: 4 * 1024 * 1024});
const report = await readFile(new URL("../../examples/hill_climb/synthetic-demo.html", import.meta.url));
const server = createServer((req, res) => {
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  res.end(req.url === "/graph" ? graph : report);
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const base = "http://127.0.0.1:" + server.address().port;
const browser = process.env.BROWSER_CDP
  ? await chromium.connectOverCDP(process.env.BROWSER_CDP)
  : await chromium.launch({chromiumSandbox: true});
const context = await browser.newContext({viewport: {width: 1440, height: 1000}, reducedMotion: "reduce"});
const errors = [], remote = [], receipts = [];
const page = await context.newPage();
page.on("pageerror", error => errors.push(String(error)));
page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
page.on("request", request => {
  const url = request.url();
  if (!url.startsWith(base) && !url.startsWith("data:") && !url.startsWith("blob:")
      && !(process.env.SWARM_UI_URL && url.startsWith(process.env.SWARM_UI_URL))) remote.push(url);
});
async function settle() {
  await page.evaluate(() => document.fonts.ready);
  assert.ok(await page.evaluate(() => document.fonts.check("12px Overprint")));
  assert.ok(await page.evaluate(() => document.fonts.check("12px OverprintMono")));
}
async function theme(root, name) {
  await root.locator("#swarm-theme").selectOption(name);
  await root.locator("body.overprint-" + name).waitFor();
  assert.equal(await root.locator("#swarm-theme").inputValue(), name);
}
async function noOverflow() {
  for (const frame of page.frames()) {
    await frame.evaluate(async () => {
      await document.fonts.ready;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    });
    const clipped = await frame.evaluate(() => {
      const problems = [];
      if (document.documentElement.scrollWidth > innerWidth) problems.push("document");
      for (const el of document.querySelectorAll("header h1, header button, header select, .header-meta")) {
        const box = el.getBoundingClientRect();
        if (box.width && (box.left < 0 || box.right > innerWidth + 1)) {
          problems.push(el.textContent.trim());
        }
      }
      return problems;
    });
    assert.deepEqual(clipped, [], "No horizontal overflow or clipped header controls, including report frames");
  }
}
try {
  for (const route of ["/", "/graph"]) {
    await page.goto(base + route);
    await settle();
    for (const name of ["pop", "mono", "night", "ink"]) {
      await theme(page, name);
      await noOverflow();
      assert.ok((await page.locator("body").evaluate(el => getComputedStyle(el).fontFamily)).includes("Overprint"));
      const style = await page.locator("body").evaluate(el => ({
        background: getComputedStyle(el).backgroundColor,
        ink: getComputedStyle(el).color, scheme: getComputedStyle(el).colorScheme,
      }));
      if (name === "night") assert.equal(style.scheme, "dark");
      receipts.push({route, theme: name, ...style});
      if (name === "pop" || name === "night") {
        await page.screenshot({path: resolve(output, (route === "/" ? "fixture-report-" : "fixture-inventory-") + name + ".png")});
      }
    }
    if (route === "/") {
      // Press composition holds in every theme: display title, ruled hero, one raised panel.
      const press = await page.evaluate(() => {
        const style = selector => getComputedStyle(document.querySelector(selector));
        return {
          title: parseFloat(style(".wb-page-title h1").fontSize),
          heroBackground: style(".wb-stat").backgroundColor,
          heroColumns: style(".wb-hero-grid").gridTemplateColumns.split(" ").length,
          headRule: style(".wb-panel-head").borderBottomWidth,
          raised: [...document.querySelectorAll(".wb-panel")]
            .filter(el => getComputedStyle(el).boxShadow !== "none").length,
          score: style(".leader-score").color, ink: style("body").color,
          svgText: document.querySelectorAll("svg text").length,
        };
      });
      assert.ok(press.title >= 28 && press.title <= 40, "Display page title");
      assert.equal(press.heroBackground, "rgba(0, 0, 0, 0)", "Hero strip is unboxed");
      assert.equal(press.heroColumns, 4);
      assert.equal(press.headRule, "1px");
      assert.equal(press.raised, 1, "Only the leaderboard is a raised sheet");
      assert.equal(press.score, press.ink, "Scores print in ink, not the accent");
      assert.equal(press.svgText, 0, "No scaled SVG text");
      await page.locator(".wb-rank-row").first().click();
      await page.locator("#candidate-drawer[open]").waitFor();
      const first = await page.locator("[data-drawer-id]").textContent();
      await page.keyboard.press("j");
      assert.notEqual(await page.locator("[data-drawer-id]").textContent(), first, "J steps forward");
      await page.keyboard.press("k");
      assert.equal(await page.locator("[data-drawer-id]").textContent(), first, "K steps back");
      await page.locator("#candidate-drawer .wb-chip-link").first().click();
      assert.notEqual(await page.locator("[data-drawer-id]").textContent(), first, "Parent chip");
      await page.locator("#candidate-drawer [data-close-dialog]").click();
      await page.locator("[data-tab=trials]").click();
      assert.ok(await page.locator("[data-panel=trials]").isVisible());
      await page.locator("[data-tab=brain]").click();
      assert.ok(await page.locator("[data-panel=brain]").isVisible());
      await page.locator("[data-tab=lineage]").click();
      assert.ok(await page.locator("[data-panel=lineage]").isVisible());
      await page.locator(".lineage [data-candidate]").first().focus();
      await page.keyboard.press("Enter");
      await page.locator("#candidate-drawer[open]").waitFor();
      assert.ok((await page.locator(".graph-selection").textContent()).includes("candidate"));
      await page.locator("#candidate-drawer [data-close-dialog]").click();
      await page.locator("[data-open-audit]").first().click();
      await page.locator("#audit-drawer[open]").waitFor();
      await page.locator("#audit-drawer [data-close-dialog]").click();
    } else {
      await page.locator("[data-toggle=left]").click();
      assert.ok(await page.locator(".layout-left").evaluate(el => el.hidden));
      await page.locator("[data-toggle=left]").click();
      const handle = page.locator("[data-resize=left]");
      await handle.focus();
      const before = await handle.getAttribute("aria-valuenow");
      await page.keyboard.press("ArrowRight");
      assert.notEqual(await handle.getAttribute("aria-valuenow"), before);
      await page.locator("#search").fill("Experiment 8");
      await page.locator(".node-item").first().click();
      assert.ok((await page.locator("#detail").textContent()).includes("Experiment 8"));
      await page.locator("#layout").selectOption("ring");
      await page.locator("#search").fill("");
    }
    await page.setViewportSize({width: 390, height: 844});
    await noOverflow();
    if (route === "/") {
      await page.locator("details.wb-more:not([open])").waitFor({state: "attached"});
      const header = await page.locator("header.wb-header").boundingBox();
      assert.ok(header.height <= 60, "Mobile header is one row");
      await page.locator(".wb-more > summary").click();
      assert.ok(await page.locator("[data-open-audit]").first().isVisible(), "Overflow menu opens");
      await page.locator(".wb-more > summary").click();
      assert.ok(await page.locator(".wb-dock").isVisible(), "Mobile dock visible");
    }
    await page.screenshot({path: resolve(output, route === "/" ? "fixture-report-mobile.png" : "fixture-inventory-mobile.png"), fullPage: true});
    await page.setViewportSize({width: 1440, height: 1000});
  }
  if (process.env.SWARM_UI_URL) {
    const token = (await readFile(process.env.SWARM_TOKEN_FILE, "utf8")).trim();
    await page.goto(process.env.SWARM_UI_URL);
    await page.locator("#token").fill(token);
    await page.locator("form").first().getByRole("button", {name: "Connect", exact: true}).click();
    await page.locator("iframe:not([hidden])").waitFor();
    const frame = page.frameLocator("iframe");
    await frame.locator(".wb-hero-grid").waitFor();
    const identities = await frame.locator("[data-record]").evaluateAll(elements =>
      elements.map(el => ({stored: el.dataset.record, ...JSON.parse(el.dataset.json)})));
    for (const rec of identities) {
      assert.equal(rec.id, rec.stored, "Registry retains exact stored identity");
      if (/^[0-9a-f]{24,}$/.test(rec.id)) {
        assert.match(rec.short, /^[a-z]{4,8}-[a-z]{4,8}-[a-z]{4,8}(?:-\d+)?$/,
          "Hex candidates have readable human aliases");
      }
    }
    assert.equal(await page.locator("#token").inputValue(), "");
    await page.locator("#auto-refresh").check();
    await page.waitForFunction(() => {
      const status = document.querySelector("#status").textContent;
      return status.startsWith("Read-only capture") && /\d+ trials?/.test(status);
    });
    // Night first, so the remaining view captures are taken in Pop.
    for (const name of ["night", "pop"]) {
      await theme(page, name);
      await frame.locator("body.overprint-" + name).waitFor();
      await frame.locator("html").evaluate(() => document.fonts.ready);
      assert.ok(await page.locator("iframe").isVisible());
      assert.equal(await frame.locator(".wb-header").isVisible(), false,
        "Embedded workbench hides duplicate inner header");
      await noOverflow();
      await page.screenshot({path: resolve(output, "swarm-run-" + name + ".png")});
    }
    await frame.locator(".wb-rank-row").first().click();
    await frame.locator("#candidate-drawer[open]").waitFor();
    const leader = await frame.locator("[data-drawer-id]").textContent();
    await page.keyboard.press("j");
    assert.notEqual(await frame.locator("[data-drawer-id]").textContent(), leader,
      "J steps through the leaderboard inside the sandboxed frame");
    await page.keyboard.press("k");
    assert.equal(await frame.locator("[data-drawer-id]").textContent(), leader);
    await page.screenshot({path: resolve(output, "swarm-run-drawer.png")});
    await frame.locator("#candidate-drawer [data-close-dialog]").click();
    await page.locator("[data-shell-tab=trials]").click();
    await frame.locator("[data-panel=trials]:not([hidden])").waitFor();
    await page.screenshot({path: resolve(output, "swarm-run-trials.png")});
    await page.locator("[data-shell-tab=lineage]").click();
    await frame.locator("[data-panel=lineage]:not([hidden])").waitFor();
    await frame.locator("html").evaluate(() => document.fonts.ready);
    const clippedNames = await frame.locator(".lineage .op-node b").evaluateAll(elements =>
      elements.filter(el => el.scrollWidth > el.clientWidth + 1).map(el => el.textContent));
    assert.deepEqual(clippedNames, [], "Lineage candidate aliases are never ellipsized");
    await page.screenshot({path: resolve(output, "swarm-run-lineage.png")});
    await page.locator("[data-shell-tab=brain]").click();
    await frame.locator("[data-panel=brain]:not([hidden])").waitFor();
    await page.screenshot({path: resolve(output, "swarm-run-brain.png")});
    await page.locator("[data-shell-tab=overview]").click();
    await frame.locator("[data-panel=overview]:not([hidden])").waitFor();
    await page.setViewportSize({width: 390, height: 844});
    await noOverflow();
    const outerOverflowY = await page.evaluate(
      () => document.documentElement.scrollHeight > innerHeight + 1
    );
    assert.equal(outerOverflowY, false, "Mobile shell avoids double outer vertical scrollbar");
    assert.ok(await page.locator("#shell-dock").isVisible(), "Mobile bottom dock visible");
    const bar = await page.locator("#shell-bar").boundingBox();
    assert.ok(bar.height <= 60, "Mobile shell header is one row");
    assert.equal(await page.locator("#shell-bar details.wb-more").evaluate(el => el.open), false,
      "Secondary shell actions fold into the overflow menu");
    assert.equal(await page.locator("#refresh").isVisible(), false);
    await page.screenshot({path: resolve(output, "swarm-run-mobile.png")});
    receipts.push({live: true, status: await page.locator("#status").textContent(),
      campaign: await page.locator("#campaign").inputValue()});
  }
  assert.deepEqual(errors, [], "No browser errors or CSP violations");
  assert.deepEqual(remote, [], "No remote assets or telemetry");
  await writeFile(resolve(output, "browser-proof.json"), JSON.stringify({receipts, errors, remote}, null, 2));
  console.log(JSON.stringify({checks: "passed", themes: 4, surfaces: 2, live: Boolean(process.env.SWARM_UI_URL), output}));
} finally {
  await context.close();
  await browser.close();
  await new Promise(resolve => server.close(resolve));
}
