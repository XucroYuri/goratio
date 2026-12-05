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
let server, imported, privateReport;
const privateExport = path.join(work, 'private.html');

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
    // A known, dated missing price inside every chart window must interrupt the trace.
    rows.push(`${day.toISOString().slice(0, 10)},${gold},${i === 3050 ? '' : oil}`);
  }
  await writeFile(csv, rows.join('\n'));
  cli('update', '--import-csv', csv);
  imported = JSON.parse(cli('web', 'export', '--cache-only', '--json', '--output', exported));
  assert.ok(imported.series_break_dates.length, 'missing-price case must exercise an actual calendar break');
  if (process.env.GORATIO_BROWSER_CACHE_DIR) {
    privateReport = JSON.parse(execFileSync(python, [...args, 'web', 'export', '--cache-only', '--json', '--output', privateExport], {
      cwd: root, env: { ...env, GORATIO_CACHE_DIR: process.env.GORATIO_BROWSER_CACHE_DIR }, encoding: 'utf8',
    }));
  }
}

async function audit(page, label) {
  await page.addScriptTag({ content: axe.source });
  const violations = await page.evaluate(async () => {
    const result = await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] });
    return result.violations.map(v => ({ id: v.id, nodes: v.nodes.map(n => n.target) }));
  });
  assert.deepEqual(violations, [], label);
  assert.ok(await page.evaluate(() => {
    const viewport = document.documentElement.clientWidth;
    return document.documentElement.scrollWidth <= viewport && document.body.scrollWidth <= viewport;
  }), `${label} 页面溢出`);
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

function fromDate(iso) { return Date.parse(`${iso}T00:00:00Z`); }

function monthStart(end, period) {
  const last = new Date(fromDate(end));
  const first = new Date(Date.UTC(last.getUTCFullYear(), last.getUTCMonth() - period, 1));
  const days = new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + 1, 0)).getUTCDate();
  first.setUTCDate(Math.min(last.getUTCDate(), days));
  return first.toISOString().slice(0, 10);
}

async function tableEntries(page) {
  return page.locator('#point-rows tr').evaluateAll(rows => rows.map(row => [
    row.cells[0].textContent, Number(row.cells[1].textContent),
  ]));
}

async function chartRuns(page) {
  return page.locator('#curves > *').evaluateAll(nodes => nodes.map(node => {
    if (node.tagName === 'path') return [node.getAttribute('d').split(' ')[1].split(',').map(Number)];
    return [...node.points].map(point => [point.x, point.y]);
  }));
}

function expectedPoints(report, period) {
  const start = monthStart(report.as_of, period);
  return report.series.filter(p => p.date >= start && p.date <= report.as_of);
}

async function offlineWorksheet(browser, path, report, audit) {
  const context = await browser.newContext({ offline: true, viewport: { width: 1440, height: 900 } });
  try {
    const page = await context.newPage();
    const requests = [], exceptions = [];
    page.on('request', req => { if (/^(https?|wss?):/.test(req.url())) requests.push(req.url()); });
    page.on('pageerror', error => exceptions.push(error.message));
    await page.goto(pathToFileURL(path).href);
    const parsed = async id => Number((await page.locator(id).innerText()).replaceAll(',', '').replace('−', '-').replace('%', ''));
    assert.equal(await parsed('#gold-close'), report.ratio.gold_close);
    assert.equal(await parsed('#oil-close'), report.ratio.oil_close);
    assert.ok(Math.abs(await parsed('#latest-ratio') - report.ratio.ratio) <= .00501);
    assert.ok(Math.abs(await parsed('#median-value') - report.ratio.rolling_center) <= .00501);
    assert.ok(Math.abs(await parsed('#rank-value') - report.ratio.historical_percentile * 100) <= .00501);
    assert.ok(Math.abs(await parsed('#deviation-value') - report.ratio.deviation * 100) <= .00501);
    assert.equal(await page.locator('.stamp time').getAttribute('datetime'), report.as_of);
    const label = report.data_quality.cache.origin === 'user_csv' ? '用户导入的 CSV' : report.source.name;
    assert.ok((await page.locator('.source-rail').innerText()).includes(label));
    assert.ok((await page.locator('[data-update="window"]').innerText()).includes(report.ratio.rolling_observation_count.toLocaleString('en-US')));
    await page.locator('#quality-audit summary').click();
    assert.ok((await page.locator('#quality-audit').innerText()).includes(report.observation_count.toLocaleString('en-US')));
    assert.equal(await page.locator('#quality-audit code').innerText(), report.snapshot_sha256);
    await page.locator('#method-details summary').click();
    const labels = { insufficient_data: '数据不足', supported: '获得支持', not_supported: '未获支持', unavailable: '不可评估（数值超出可表示范围）' };
    for (const [key, entry] of Object.entries(report.evidence.horizons)) {
      const row = page.locator(`[data-horizon="${key}"]`);
      assert.ok((await row.locator('dd').innerText()).includes(labels[entry.evidence_status]));
      assert.ok((await row.locator('.counts').innerText()).includes(`${entry.gates.out_of_sample_episode_count} / ${entry.gates.minimum_out_of_sample_episodes}`));
    }
    const yByDate = new Map();
    let picked;
    for (const months of [12, 6, 3]) {
      const expected = expectedPoints(report, months);
      await page.locator(`input[value="${months}"]`).check();
      const factorWindow = page.locator('[data-factor-months]:visible');
      assert.equal(await factorWindow.getAttribute('data-factor-months'), String(months));
      const attribution = report.attribution.windows[months];
      assert.ok((await factorWindow.locator('.factor-scope').innerText()).includes(`${attribution.count} 组配对变化`));
      for (const [i, key] of ['gold', 'oil'].entries()) {
        const cells = factorWindow.locator('tbody tr').nth(i).locator('td');
        const {r, contribution} = attribution.factors[key];
        if (r !== null) assert.ok(Math.abs(Number(await cells.nth(0).innerText()) - r) <= .00051);
        if (contribution !== null) assert.ok(Math.abs(Number(await cells.nth(1).innerText()) - contribution) <= .00051);
      }
      await page.locator('#chart-tab').click();
      const runs = await chartRuns(page);
      const values = runs.flat();
      assert.equal(values.length, expected.length);
      const start = fromDate(monthStart(report.as_of, months));
      const span = fromDate(report.as_of) - start;
      const width = await page.locator('#plot-svg').evaluate(svg => svg.viewBox.baseVal.width);
      const expectedSizes = [];
      for (const [i, point] of expected.entries()) {
        if (!i || report.series_break_dates.some(d => expected[i - 1].date < d && d <= point.date)) expectedSizes.push(0);
        expectedSizes[expectedSizes.length - 1]++;
        const [x, y] = values[i];
        assert.ok(Math.abs(x - (fromDate(point.date) - start) * width / span) < .001, 'calendar-linear x');
        if (yByDate.has(point.date)) assert.equal(y, yByDate.get(point.date), 'shared Y axis');
        yByDate.set(point.date, y);
      }
      assert.deepEqual(runs.map(run => run.length), expectedSizes, 'only declared gaps interrupt adjacent valid records');
      const lo = expected.reduce((a, b) => a.ratio < b.ratio ? a : b);
      const hi = expected.reduce((a, b) => a.ratio > b.ratio ? a : b);
      const slope = (yByDate.get(hi.date) - yByDate.get(lo.date)) / (hi.ratio - lo.ratio);
      assert.ok(slope < 0);
      const y = ratio => yByDate.get(lo.date) + slope * (ratio - lo.ratio);
      assert.ok(expected.every(p => Math.abs(y(p.ratio) - yByDate.get(p.date)) < .001));
      const reference = await page.locator('#plot-svg .chart-reference').getAttribute('d');
      assert.ok(Math.abs(+reference.split(' ')[2] - y(report.ratio.rolling_center)) < .001);
      const plot = page.locator('#plot');
      await plot.focus();
      await page.keyboard.press('Home');
      await page.keyboard.press('ArrowRight');
      picked = expected[1].date;
      assert.equal(await page.locator('#point-date').innerText(), picked);
      assert.ok((await plot.getAttribute('aria-valuetext')).includes(String(expected[1].ratio)));
      await page.locator('#chart-tab').focus();
      await page.keyboard.press('End');
      assert.ok(await page.locator('#table-scroll').isVisible());
      assert.deepEqual(await tableEntries(page), expected.toReversed().map(p => [p.date, p.ratio]));
    }
    await page.locator('#table-scroll').evaluate(el => { el.scrollTop = 125; });
    await page.reload();
    assert.ok(await page.locator('input[value="3"]').isChecked());
    assert.equal(await page.locator('#table-tab').getAttribute('aria-selected'), 'true');
    assert.equal(await page.locator('#table-scroll').evaluate(el => el.scrollTop), 125);
    assert.equal(await page.locator('#quality-audit').evaluate(el => el.open), true);
    await page.locator('#table-tab').focus();
    await page.keyboard.press('Home');
    assert.equal(await page.locator('#point-date').innerText(), picked);
    await page.setViewportSize({ width: 320, height: 660 });
    await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await audit(page, '320px 深色、200% 字号、已展开审计');
    await page.evaluate(() => { document.documentElement.style.fontSize = ''; document.documentElement.style.zoom = '2'; });
    await audit(page, '320px 深色与双倍缩放');
    assert.deepEqual(requests, []);
    assert.deepEqual(exceptions, []);
  } finally { await context.close(); }
}

// Use the product renderer to create revisions of a real CLI report. Each one is served over
// the same /report interface, with a new ETag and a genuine removed observation.
function render(report, python, env, full = false) {
  const script = `import json,sys\nfrom goratio.dashboard import render_report,render_stamp\nfrom goratio.web import render_dashboard_html\np=json.load(sys.stdin)\nprint(${full ? 'render_dashboard_html(p)' : 'render_stamp(p) + render_report(p)'})`;
  return execFileSync(python, ['-c', script], { input: JSON.stringify(report), encoding: 'utf8', env });
}

async function refreshWhileReading(browser, url, initial, python, env) {
  const page = await browser.newPage();
  try {
    const expected = expectedPoints(initial, 3);
    const chosen = expected[6];
    const next = structuredClone(initial);
    next.series = next.series.filter(p => p.date !== chosen.date);
    next.series_break_dates.push(chosen.date);
    next.ratio.gold_close += 2;
    next.ratio.ratio = next.ratio.gold_close / next.ratio.oil_close;
    next.series.at(-1).ratio = next.ratio.ratio;
    let fragment = render(initial, python, env);
    let revision = 1;
    let ifNoneMatch;
    await page.route('**/report', route => {
      ifNoneMatch = route.request().headers()['if-none-match'];
      return route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: fragment, headers: { ETag: `"${revision}"` } });
    });
    await page.goto(url);
    await page.locator('main[data-ready="true"]').waitFor();
    await page.locator('input[value="3"]').check();
    await page.locator('#plot').focus();
    await page.keyboard.press('Home');
    for (let i = 0; i < 6; i++) await page.keyboard.press('ArrowRight');
    assert.equal(await page.locator('#point-date').innerText(), chosen.date);
    await page.locator('#quality-audit summary').click();
    await page.locator('#history-details > summary').click();
    const month = page.locator(`[data-month="${chosen.date.slice(0, 7)}"]`);
    await month.evaluate(el => { el.open = true; });
    const summary = await month.locator('summary').elementHandle();
    await page.locator('#table-tab').click();
    const table = await page.locator('#table-scroll').elementHandle();
    await table.focus();
    await table.evaluate(el => { el.scrollTop = 140; });
    const oldGold = await page.locator('#gold-close').innerText();
    await page.locator('#gold-close').evaluate(el => {
      const selection = getSelection(), range = document.createRange();
      range.selectNodeContents(el); selection.removeAllRanges(); selection.addRange(range);
    });
    fragment = render(next, python, env); revision++;
    await page.locator('#refresh-button').evaluate(el => el.click());
    await page.getByText('数据已读取，结束当前操作后更新').waitFor();
    assert.equal(await page.evaluate(() => getSelection().toString()), oldGold);
    assert.equal(await page.locator('#gold-close').innerText(), oldGold);
    await page.evaluate(() => getSelection().removeAllRanges());
    await page.waitForFunction(() => !document.querySelector('main').hasAttribute('aria-busy'));
    assert.equal(ifNoneMatch, '"1"');
    assert.notEqual(await page.locator('#gold-close').innerText(), oldGold);
    assert.equal(await table.evaluate(el => el.isConnected && el === document.activeElement && el.scrollTop === 140), true);
    assert.equal(await summary.evaluate(el => el.isConnected && el.parentElement.open), true);
    assert.equal(await page.locator('#quality-audit').evaluate(el => el.open), true);
    assert.equal(await page.locator('#table-tab').getAttribute('aria-selected'), 'true');
    assert.deepEqual(await tableEntries(page), expectedPoints(next, 3).toReversed().map(p => [p.date, p.ratio]));
    await page.locator('#chart-tab').click();
    const nearest = expectedPoints(next, 3).reduce((a, b) => Math.abs(fromDate(a.date) - fromDate(chosen.date)) <= Math.abs(fromDate(b.date) - fromDate(chosen.date)) ? a : b);
    assert.equal(await page.locator('#point-date').innerText(), nearest.date);
    // A second update changes the selected month's table, while its own summary has focus.
    await summary.focus();
    next.series.find(p => p.date === nearest.date).ratio += .1;
    fragment = render(next, python, env); revision++;
    await page.locator('#refresh-button').evaluate(el => el.click());
    await page.waitForFunction(() => !document.querySelector('main').hasAttribute('aria-busy'));
    assert.equal(await summary.evaluate(el => el === document.activeElement && el.parentElement.open), true);
    await page.reload();
    await page.locator('main[data-ready="true"]').waitFor();
    assert.ok(await page.locator('input[value="3"]').isChecked());
    assert.equal(await page.locator('#point-date').innerText(), nearest.date);
    assert.equal(await page.locator('#history-details').evaluate(el => el.open), true);
    // Malformed response must preserve the last valid worksheet.
    fragment = fragment.replace(/(<script type="application\/json" id="plot-data">).*?(<\/script>)/s, '$1invalid$2');
    await page.locator('#refresh-button').click();
    await page.locator('[data-state="error"]').waitFor();
    assert.equal(await page.locator('#point-date').innerText(), nearest.date);
  } finally { await page.close(); }
}

async function touchWorksheet(browser, file, report) {
  const page = await browser.newPage({ isMobile: true, hasTouch: true, offline: true, viewport: { width: 320, height: 700 } });
  try {
    await page.goto(pathToFileURL(file).href);
    await page.locator('input[value="6"]').tap();
    const plot = page.locator('#plot-area');
    await plot.tap({ position: { x: 0, y: 20 } });
    const expected = expectedPoints(report, 6);
    assert.equal(await page.locator('#point-date').innerText(), expected[0].date);
    await page.locator('#table-tab').tap();
    assert.deepEqual(await tableEntries(page), expected.toReversed().map(p => [p.date, p.ratio]));
    await page.locator('#quality-audit summary').tap();
    assert.equal(await page.locator('#quality-audit').evaluate(el => el.open), true);
    assert.ok(await page.evaluate(() => innerWidth === 320 && document.documentElement.scrollWidth <= 320));
  } finally { await page.close(); }
}

async function edgeStates(browser, target, python, env, audit) {
  const page = await browser.newPage({ viewport: { width: 320, height: 690 } });
  try {
    const report = {
      as_of: '2024-05-31', source: { id: 'custom', name: '供应商缓存槽', provenance: 'cache' },
      data_quality: { status: 'stale_cache', cache: { stale: true, origin: 'user_csv', age_hours: 80 },
        gold_audit: { outlier_candidates: 2 }, oil_audit: { outlier_candidates: 0 } },
      evidence: { horizons: { 63: { evidence_status: 'unavailable', numeric_reason: 'unrepresentable_forward_return' },
        126: { evidence_status: 'unknown' }, 252: { evidence_status: 'insufficient_data' } } },
      ratio: { as_of: '2024-05-31', rolling_window: '5y', rolling_observation_count: 2 }, series: [],
    };
    await writeFile(target, render(report, python, env, true));
    await page.goto(pathToFileURL(target).href);
    assert.equal(await page.locator('#plot').getAttribute('role'), null);
    assert.equal(await page.getByRole('tab').count(), 0);
    assert.equal(await page.locator('#plot-svg').count(), 0);
    assert.ok((await page.locator('.source-rail').innerText()).includes('用户导入的 CSV'));
    assert.ok((await page.locator('.source-rail').innerText()).includes('已陈旧'));
    assert.ok((await page.locator('[data-horizon="63"]').innerText()).includes('数值超出可表示范围'));
    assert.ok((await page.locator('[data-horizon="126"]').innerText()).includes('未知'));
    assert.ok((await page.locator('[data-horizon="252"]').innerText()).includes('数据不足'));
    assert.ok((await page.locator('.quality-summary').innerText()).includes('黄金 2 条、原油 0 条'));
    assert.equal(await page.locator('#rank-value').innerText(), '未提供');
    await audit(page, '空图、CSV 陈旧、分期限异常');
    report.series = [{ date: '2024-01-03', ratio: 20 }, { date: null, ratio: 22 }, { date: '2024-01-08', ratio: 23 }];
    await writeFile(target, render(report, python, env, true));
    await page.reload();
    assert.equal(await page.locator('#curves .chart-dot').count(), 2);
    assert.equal(await page.locator('.chart-reference').count(), 0);
    await page.locator('input[value="3"]').check();
    assert.ok(await page.locator('.chart-empty').isVisible());
    assert.equal(await page.getByRole('slider').count(), 0);
    await page.locator('#table-tab').click();
    assert.match(await page.locator('#point-rows').innerText(), /没有可用/);
    await audit(page, '部分时间范围没有观测');
  } finally { await page.close(); }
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
        const layout = await page.evaluate(() => [innerWidth, document.documentElement.clientWidth, document.documentElement.scrollWidth, document.body.scrollWidth]);
        assert.equal(layout[0], width);
        assert.ok(layout[2] <= layout[1] && layout[3] <= layout[1], `${engine.name()} ${width}px 页面溢出`);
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
      assert.equal(await file.locator('.view-tabs').isVisible(), false);
      assert.equal(await file.locator('#point-rows tr').count(), 252);
      assert.equal(await file.locator('#curves > *').count(), 2);
      const noScript = await browser.newContext({ javaScriptEnabled: false });
      const snapshot = await noScript.newPage();
      await snapshot.goto(url);
      await snapshot.getByRole('link', { name: '查看最新静态快照' }).click();
      assert.equal(new URL(snapshot.url()).pathname, '/snapshot');
      assert.equal(await snapshot.locator('#table-scroll').isVisible(), true);
      assert.ok(await snapshot.locator('#point-rows tr').count() > 0);
      await noScript.close();
      await offlineWorksheet(browser, exported, imported, audit);
      if (privateReport) await offlineWorksheet(browser, privateExport, privateReport, audit);
      if (engine !== firefox) await touchWorksheet(browser, privateReport ? privateExport : exported, privateReport || imported);
      await refreshWhileReading(browser, url, imported, python, env);
      await edgeStates(browser, path.join(work, `states-${engine.name()}.html`), python, env, audit);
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
