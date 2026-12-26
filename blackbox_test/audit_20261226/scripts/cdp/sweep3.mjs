// 三角色全路由巡检：每条路由整页加载，采集 console error/warning、未捕获异常、HTTP>=400、网络失败、请求耗时。
// 用法：node sweep3.mjs <role> <baseUrl> <route1,route2,...> [username] [password]
import fs from 'node:fs';
import { launch, login, sleep } from './cdp.mjs';

const OUT = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/out';
const SHOTS = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/shots';
const [, , role, base, routesArg, userArg, passArg] = process.argv;
const routes = routesArg.split(',');
const br = await launch();
const report = {};
try {
  const lg = await login(br, base, userArg || 'admin', passArg || 'admin123');
  console.log('[login]', role, lg);
  for (const route of routes) {
    br.reset();
    const stamp = Date.now();
    await br.navigate(`${base}/?v=${stamp}#${route}`);
    await sleep(1800);
    const t0 = Date.now();
    while (Date.now() - t0 < 6000) {
      const n = await br.evaluate("(document.querySelector('#app') ? document.querySelector('#app').innerText : '').length").catch(() => 0);
      if (n > 400) break;
      await sleep(250);
    }
    await sleep(1500);
    const info = await br.evaluate("(() => { const t = (document.querySelector('#app') || document.body).innerText || ''; return JSON.stringify({ hash: location.hash, len: t.length, title: document.title, head: t.slice(0, 160).replace(/\\s+/g, ' ') }); })()").catch((e) => 'ERR ' + e.message);
    await br.shot(`${SHOTS}/sweep_${role}_${route.replace(/[^a-z0-9]+/gi, '_') || 'root'}.png`);
    const api = br.state.requests.filter((r) => r.status === null || r.status >= 400 || r.url.includes('/api/'));
    const uniq = (arr) => [...new Map(arr.map((x) => [JSON.stringify(x), x])).values()];
    const bad = br.state.requests.filter((r) => r.status === null || r.status >= 400).map((r) => `${r.method} ${r.url.replace(base, '')} -> ${r.status}`);
    report[route] = {
      info, apiCalls: api.length, bad,
      console: uniq(br.state.console), exceptions: uniq(br.state.exceptions), loading: uniq(br.state.loading),
      slow: api.filter((r) => false),
    };
    console.log(route.padEnd(26), 'api=' + String(api.length).padEnd(4), 'bad=' + bad.length, 'console=' + uniq(br.state.console).length, 'exc=' + uniq(br.state.exceptions).length, '|', String(info).slice(0, 150));
    for (const b of bad) console.log('      ✗', b.slice(0, 200));
    for (const c of uniq(br.state.console).slice(0, 5)) console.log('      ·', `[${c.level}]`, c.text.slice(0, 220));
    for (const x of uniq(br.state.exceptions).slice(0, 5)) console.log('      ✗ exc', x.text.slice(0, 260));
    for (const l of uniq(br.state.loading).slice(0, 5)) console.log('      ✗ load', JSON.stringify(l).slice(0, 220));
  }
} catch (e) {
  console.log('SWEEP ERROR', e.message);
  report._error = e.message;
} finally {
  fs.writeFileSync(`${OUT}/sweep_${role}.json`, JSON.stringify(report, null, 1));
  await br.close();
  process.exit(0);
}
