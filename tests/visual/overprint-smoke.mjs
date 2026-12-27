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
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "No horizontal overflow");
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
    await page.locator("[data-toggle=left]").click();
    assert.ok(await page.locator(".layout-left").evaluate(el => el.hidden));
    await page.locator("[data-toggle=left]").click();
    const handle = page.locator("[data-resize=left]");
    await handle.focus();
    const before = await handle.getAttribute("aria-valuenow");
    await page.keyboard.press("ArrowRight");
    assert.notEqual(await handle.getAttribute("aria-valuenow"), before);
    if (route === "/") {
      await page.locator("[data-tab=lineage]").click();
      assert.ok(await page.locator("[data-panel=lineage]").isVisible());
      await page.locator(".lineage [data-candidate]").first().focus();
      await page.keyboard.press("Enter");
      assert.ok((await page.locator(".graph-selection").textContent()).includes("candidate"));
    } else {
      await page.locator("#search").fill("Experiment 8");
      await page.locator(".node-item").first().click();
      assert.ok((await page.locator("#detail").textContent()).includes("Experiment 8"));
      await page.locator("#layout").selectOption("ring");
      await page.locator("#search").fill("");
    }
    await page.setViewportSize({width: 390, height: 844});
    await noOverflow();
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
    await frame.locator("[data-tab=score]").waitFor();
    assert.equal(await page.locator("#token").inputValue(), "");
    await page.locator("#auto-refresh").check();
    for (const name of ["pop", "night"]) {
      await theme(page, name);
      await frame.locator("body.overprint-" + name).waitFor();
      await page.screenshot({path: resolve(output, "swarm-run-" + name + ".png")});
    }
    await frame.locator("[data-tab=lineage]").click();
    await page.screenshot({path: resolve(output, "swarm-run-lineage.png")});
    await page.setViewportSize({width: 390, height: 844});
    await noOverflow();
    await page.screenshot({path: resolve(output, "swarm-run-mobile.png"), fullPage: true});
    receipts.push({live: true, status: await page.locator("#status").textContent(),
      campaign: await page.locator("#campaign").inputValue(),
      header: await frame.locator(".header-meta").textContent()});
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
