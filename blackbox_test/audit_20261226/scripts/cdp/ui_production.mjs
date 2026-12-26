// 生产测试页全流程（真实浏览器）：选产品/工站/流程 → 扫 SN 预检 → 开始测试 → 等结束 → 看报告与网络。
// 用法：node ui_production.mjs <baseUrl> <user> <pass>
import fs from 'node:fs';
import { launch, login, sleep } from './cdp.mjs';

const OUT = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/out';
const SHOTS = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/shots';
const [, , base, userArg, passArg] = process.argv;
const report = { steps: [] };
const br = await launch({ width: 1600, height: 1000 });
const step = (name, data) => { report.steps.push({ name, ...data }); console.log(`[${name}]`, JSON.stringify(data).slice(0, 700)); };
const text = () => br.evaluate("((document.querySelector('#app') || document.body).innerText || '').replace(/\\s+/g, ' ')");
const options = (sel) => br.evaluate(`[...document.querySelectorAll(${JSON.stringify(sel)} + ' option')].map((o) => o.value + '=' + o.textContent.trim()).slice(0, 40)`);
try {
  await login(br, base, userArg || 'admin', passArg || 'admin123');
  await br.navigate(`${base}/?v=${Date.now()}#/`);
  await sleep(2500);
  const before = await br.evaluate("fetch('/api/reports?limit=1').then((r) => r.json()).then((d) => (d.total ?? d.items?.length ?? '?'))");
  step('S0 进入生产页', { products: (await options('#production-product')).length, stations: await options('#production-station'), flows: (await options('#production-flow')).slice(0, 6), reportsBefore: before });
  // 选一个有可用流程的工站（优先 STATION-01），再选流程
  let station = '';
  for (const candidate of ['STATION-01', 'FCT-01', '']) {
    station = await br.evaluate(`(() => { const s = document.querySelector('#production-station'); s.value = ${JSON.stringify(candidate)}; s.dispatchEvent(new Event('change', { bubbles: true })); return s.value; })()`);
    await sleep(700);
    if ((await options('#production-flow')).some((o) => !o.startsWith('='))) break;
  }
  const flow = await br.evaluate("(() => { const s = document.querySelector('#production-flow'); if (!s) return ''; const o = [...s.options].find((x) => x.value); if (o) { s.value = o.value; s.dispatchEvent(new Event('change', { bubbles: true })); } return s.value + '|' + (s.options[s.selectedIndex] ? s.options[s.selectedIndex].textContent.trim() : ''); })()");
  await sleep(600);
  step('S1 选择工站与流程', { station: station || '(不限工站)', flow, flowOptions: (await options('#production-flow')).slice(0, 5) });
  const sn = 'UIRUN' + Date.now().toString().slice(-8);
  await br.setValue('#sn-input', sn);
  br.reset();
  await br.evaluate("(() => { const f = document.querySelector('form.scan-row'); if (!f) return 'no-form'; if (typeof f.requestSubmit === 'function') f.requestSubmit(); else f.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); return 'submitted'; })()").then((r) => console.log('[scan submit]', r));
  await sleep(2500);
  await br.shot(`${SHOTS}/ui_production_scan.png`);
  const scanReqs = br.state.requests.map((r) => `${r.method} ${r.url.replace(base, '')} -> ${r.status}`);
  step('S2 扫码预检', { sn, scanReqs, head: (await text()).slice(0, 400) });
  br.reset();
  const started = await br.clickText('button', '开始测试');
  await sleep(1200);
  await br.shot(`${SHOTS}/ui_production_running.png`);
  let final = '';
  const t0 = Date.now();
  while (Date.now() - t0 < 150000) {
    const t = await text();
    if (/PASS|通过|FAIL|不合格|完成/.test(t.slice(0, 1500)) && !/测试中|执行中/.test(t.slice(0, 1500))) { final = t; break; }
    await sleep(1500);
  }
  await br.shot(`${SHOTS}/ui_production_done.png`);
  await sleep(1500);
  const api = br.state.requests.filter((r) => r.url.includes('/api/'));
  const writes = api.filter((r) => r.method !== 'GET').map((r) => `${r.method} ${r.url.replace(base, '')} -> ${r.status}`);
  const bad = api.filter((r) => (r.status === null && r.method !== 'GET') || r.status >= 400).map((r) => `${r.method} ${r.url.replace(base, '')} -> ${r.status}`);
  const uniq = (arr) => [...new Map(arr.map((x) => [JSON.stringify(x), x])).values()];
  const after = await br.evaluate("fetch('/api/reports?limit=1').then((r) => r.json()).then((d) => (d.total ?? d.items?.length ?? '?'))");
  step('S3 测试结束', { seconds: Math.round((Date.now() - t0) / 1000), reportsBefore: before, reportsAfter: after, writes: uniq(writes).slice(0, 30), bad: uniq(bad), console: uniq(br.state.console).slice(0, 8), exceptions: uniq(br.state.exceptions).slice(0, 8) });
  step('S4 页面文本', { tail: final.slice(0, 900) });
} catch (e) {
  console.log('PRODUCTION TEST ERROR', e.message);
  report._error = e.message;
} finally {
  fs.writeFileSync(`${OUT}/ui_production.json`, JSON.stringify(report, null, 1));
  await br.close();
  process.exit(0);
}
