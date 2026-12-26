// UI 探查：登录 → 逐页列出可交互元素，给后续交互脚本定选择器。
// 用法：node ui_probe.mjs <baseUrl> <user> <pass> <route1,route2,...>
import { launch, login, sleep } from './cdp.mjs';

const [, , base, userArg, passArg, routesArg] = process.argv;
const br = await launch();
try {
  console.log('[login]', await login(br, base, userArg || 'admin', passArg || 'admin123'));
  for (const route of (routesArg || '/users').split(',')) {
    await br.navigate(`${base}/?v=${Date.now()}#${route}`);
    await sleep(2200);
    const dump = await br.evaluate(`(() => {
      const vis = (el) => el.offsetParent !== null;
      const txt = (el) => (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 40);
      const inputs = [...document.querySelectorAll('input,select,textarea')].filter(vis).slice(0, 40).map((el) => ({ tag: el.tagName, type: el.type, id: el.id, ph: el.placeholder || '', cls: el.className.slice(0, 40), val: String(el.value).slice(0, 20) }));
      const buttons = [...document.querySelectorAll('button, a.btn, [role=tab]')].filter(vis).slice(0, 60).map((el) => txt(el));
      const heads = [...document.querySelectorAll('h1,h2,h3,.card-header,.eyebrow')].filter(vis).slice(0, 25).map((el) => txt(el));
      return JSON.stringify({ hash: location.hash, inputs, buttons, heads, text: ((document.querySelector('#app') || document.body).innerText || '').replace(/\\s+/g, ' ').slice(0, 500) });
    })()`).catch((e) => 'ERR ' + e.message);
    console.log('=====', route);
    console.log(dump.slice(0, 6000));
  }
} catch (e) {
  console.log('PROBE ERROR', e.message);
} finally {
  await br.close();
  process.exit(0);
}
