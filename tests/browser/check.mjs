// Run with npm test in this directory. All prices and files belong to this test run.
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import { appendFile, mkdtemp, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import axe from 'axe-core';
import { chromium, firefox, webkit } from 'playwright';

const root = fileURLToPath(new URL('../../', import.meta.url));
const prefix = path.join(await realpath(tmpdir()), 'goratio-browser-');
const work = await mkdtemp(prefix);
const env = { ...process.env, PYTHONPATH: path.join(root, 'src'), GORATIO_CACHE_DIR: path.join(work, 'cache') };
const python = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const args = ['-m', 'goratio'];
const csv = path.join(work, 'synthetic.csv');
const exported = path.join(work, 'offline.html');
const errors = [];
const summaries = [];
let server;

function cli(...command) {
  return execFileSync(python, [...args, ...command], { cwd: root, env, encoding: 'utf8' });
}

async function start() {
  server = spawn(python, [...args, 'web', 'serve', '--cache-only', '--port', '0'], { cwd: root, env });
  const lines = createInterface({ input: server.stderr });
  for await (const line of lines) {
    const url = line.match(/http:\/\/127\.0\.0\.1:\d+/);
    if (url) return url[0];
    errors.push(line);
  }
  throw Error(`工作台未能启动 ${errors.join('\n')}`);
}

async function importPrices() {
  const rows = ['date,gold_close,oil_close'];
  for (let i = 0; i < 3100; i++) {
    const day = new Date(Date.UTC(2015, 0, i + 1));
    if (day.getUTCDay() === 0 || day.getUTCDay() === 6) continue;
    const gold = (1500 + i * 0.2 + Math.sin(i / 24) * 90).toFixed(2);
    const oil = (65 + Math.cos(i / 53) * 9).toFixed(2);
    rows.push(`${day.toISOString().slice(0, 10)},${gold},${oil}`);
  }
  await writeFile(csv, rows.join('\n'));
  cli('update', '--import-csv', csv);
  cli('web', 'export', '--cache-only', '--output', exported);
}

async function audit(page, label) {
  await page.addScriptTag({ content: axe.source });
  const violations = await page.evaluate(async () => {
    const result = await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] });
    return result.violations.map(v => ({ id: v.id, nodes: v.nodes.map(n => n.target) }));
  });
  assert.deepEqual(violations, [], label);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), `${label} 页面溢出`);
}

async function load(page, url) {
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(url);
  await page.locator('main[data-ready="true"]').waitFor();
}

async function checkReading(page) {
  const control = page.getByRole('button', { name: '自动刷新' });
  await control.focus();
  await page.keyboard.press('Space');
  assert.equal(await control.getAttribute('aria-pressed'), 'false');
  await page.keyboard.press('Enter');
  assert.equal(await control.getAttribute('aria-pressed'), 'true');
  const history = page.getByText('近期逐日比值（最多 252 个共同交易日）', { exact: true });
  assert.equal(await page.locator('.history-month > summary').first().isVisible(), false);
  await history.focus();
  await page.keyboard.press('Enter');
  assert.equal(await page.locator('#history-details[open] tbody tr').count(), 252);
  assert.equal(await page.locator('.history-month[open]').count(), 1);
  const olderMonth = page.locator('.history-month > summary').nth(1);
  await olderMonth.focus();
  await page.keyboard.press('Enter');
  assert.equal(await page.locator('.history-month[open]').count(), 2);
  await page.keyboard.press('Enter');
  await history.focus();
  await page.waitForFunction(() => document.getElementById('status-area').dataset.state === 'paused');
  assert.ok(await history.evaluate(el => el === document.activeElement));
  await audit(page, '历史明细');
  await page.keyboard.press('Space');
  await page.waitForFunction(() => !document.getElementById('history-details').open);
}

async function cancelAndRecover(page) {
  const refresh = page.locator('#refresh-button');
  const previous = await page.locator('[data-update="ratio"]').innerText();
  let release;
  const held = new Promise(resolve => { release = resolve; });
  await page.route('**/report', async route => { await held; await route.abort().catch(() => {}); }, { times: 1 });
  const started = page.waitForRequest('**/report');
  await refresh.click();
  await started;
  await page.getByRole('button', { name: '取消读取' }).click();
  release();
  await page.waitForFunction(() => !document.querySelector('main').hasAttribute('aria-busy'));
  await page.route('**/report', route => route.fulfill({ status: 503, json: { error: '合成测试来源暂不可用' } }), { times: 1 });
  await refresh.click();
  await page.locator('[data-state="error"]').waitFor();
  assert.equal(await page.locator('[data-update="ratio"]').innerText(), previous);
  assert.match(await page.getByRole('status').innerText(), /保留上次数据/);
  await page.getByRole('button', { name: '重新读取' }).click();
  await page.waitForFunction(() => !document.querySelector('main').hasAttribute('aria-busy'));
  assert.match(await page.getByRole('status').innerText(), /已恢复读取/);
}

async function checkAutomatic(browser, url) {
  const page = await browser.newPage();
  let requests = 0;
  page.on('request', request => { if (request.url() === `${url}/report`) requests++; });
  await page.clock.install();
  await load(page, url);
  const initial = await page.locator('[data-update="ratio"]').innerText();
  const auto = page.getByRole('button', { name: '自动刷新' });
  await auto.click();
  await page.clock.fastForward(61000);
  assert.equal(requests, 1);
  await auto.click();
  await page.locator('#history-details > summary').click();
  await page.clock.fastForward(61000);
  assert.equal(requests, 1);
  await page.locator('#history-details > summary').click();
  await page.locator('#ratio-heading').evaluate(heading => {
    const selected = document.createRange();
    selected.selectNodeContents(heading);
    getSelection().removeAllRanges();
    getSelection().addRange(selected);
  });
  await page.clock.fastForward(61000);
  assert.equal(requests, 1);
  await appendFile(csv, '\n2025-01-02,3000,100\n');
  cli('update', '--import-csv', csv);
  await page.evaluate(() => getSelection().removeAllRanges());
  await page.waitForFunction(() => document.getElementById('status-area').dataset.state === 'idle');
  await page.clock.fastForward(61000);
  await page.waitForFunction(old => document.querySelector('[data-update="ratio"]').innerText !== old, initial);
  assert.equal(await page.locator('[data-update="ratio"] data').getAttribute('value'), '30.0');
  assert.equal(requests, 2);
  await page.close();
}

async function frames(page) {
  // Toggle the actual switch and disclose the full 252-row table during the sample.
  return page.evaluate(async () => {
    const deltas = [];
    const toggle = document.getElementById('auto-refresh');
    const history = document.querySelector('#history-details > summary');
    let previous;
    for (let i = 0; i <= 120; i++) {
      const now = await new Promise(requestAnimationFrame);
      if (previous !== undefined) deltas.push(now - previous);
      previous = now;
      if (i % 12 === 2) toggle.click();
      if (i === 26 || i === 92) history.click();
    }
    deltas.sort((a, b) => a - b);
    return { frames: deltas.length, medianMs: +deltas[59].toFixed(1), p95Ms: +deltas[113].toFixed(1), maxMs: +deltas.at(-1).toFixed(1) };
  });
}

try {
  const url = await start();
  for (const engine of [chromium, firefox, webkit]) {
    const options = engine === chromium && process.env.GORATIO_CHROME_CHANNEL ? { channel: process.env.GORATIO_CHROME_CHANNEL } : {};
    const browser = await engine.launch(options);
    try {
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
      if (engine === chromium) {
        await page.goto(url);
        await page.locator('[data-state="error"]').waitFor();
        assert.equal(await page.locator('main').getAttribute('data-ready'), 'false');
        await importPrices();
        await page.getByRole('button', { name: '重新读取' }).click();
        await page.locator('main[data-ready="true"]').waitFor();
      }
      await load(page, url);
      await page.evaluate(() => document.fonts.ready);
      const performance = await frames(page);
      await audit(page, `${engine.name()} 桌面`);
      await checkReading(page);
      await cancelAndRecover(page);
      await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' });
      for (const [width, height] of [[320, 640], [390, 844], [844, 390], [768, 1024], [1920, 1080]]) {
        await page.setViewportSize({ width, height });
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${engine.name()} ${width}px`);
      }
      await page.setViewportSize({ width: 375, height: 812 });
      await page.getByRole('button', { name: '自动刷新' }).click();
      assert.equal(await page.evaluate(() => document.getAnimations().filter(a => a.playState === 'running').length), 0);
      await audit(page, `${engine.name()} 窄屏深色`);
      const offline = await browser.newContext({ javaScriptEnabled: false, offline: true });
      const file = await offline.newPage();
      await file.goto(pathToFileURL(exported).href);
      assert.equal(await file.locator('[data-update="ratio"] data').count(), 1);
      assert.equal(await file.getByRole('button', { name: '自动刷新' }).count(), 0);
      await file.locator('#history-details > summary').click();
      assert.equal(await file.locator('#history-details[open] tbody tr').count(), 252);
      if (engine === chromium) await checkAutomatic(browser, url);
      summaries.push({ engine: engine.name(), version: browser.version(), ...performance });
    } finally {
      await browser.close();
    }
  }
  assert.deepEqual(errors, []);
  console.log(JSON.stringify(summaries, null, 2));
} finally {
  if (server && server.exitCode === null && server.signalCode === null) {
    const stopped = once(server, 'exit');
    server.kill();
    await Promise.race([stopped, delay(3000, undefined, { ref: false })]);
  }
  if (path.dirname(work) === path.dirname(prefix) && path.basename(work).startsWith('goratio-browser-')) {
    await rm(work, { recursive: true, force: true });
  }
}
