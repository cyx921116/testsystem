// 工程师在「数据同步」页修改连接表单：页面是否对无权保存的角色做了只读处理。
// 用法：node ui_sync_engineer.mjs <baseUrl> <user> <pass>
import fs from 'node:fs';
import { launch, login, sleep } from './cdp.mjs';

const OUT = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/out';
const SHOTS = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/shots';
const [, , base, userArg, passArg] = process.argv;
const report = {};
const br = await launch();
const toastText = () => br.evaluate("[...document.querySelectorAll('[class*=toast]')].filter((el) => el.offsetParent !== null).map((el) => (el.textContent || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).join(' | ')");
try {
  await login(br, base, userArg, passArg);
  await br.navigate(`${base}/?v=${Date.now()}#/sync`);
  await sleep(2500);
  report.disabled = await br.evaluate("[...document.querySelectorAll('#hub-enabled,#hub-url,#hub-enroll-code,#hub-station,#hub-token')].map((el) => el.id + ':' + el.disabled + ':' + el.readOnly)");
  report.submitters = await br.evaluate("[...document.querySelectorAll('form button, form input[type=submit], button[type=submit]')].filter((el) => el.offsetParent !== null).map((el) => el.tagName + ':' + (el.textContent || el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 30) + ':disabled=' + el.disabled)");
  br.reset();
  await br.setValue('#hub-url', 'http://127.0.0.1:9');
  await br.evaluate("(() => { const el = document.querySelector('#hub-url'); el.dispatchEvent(new Event('blur', { bubbles: true })); el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); const f = el.closest('form'); if (f) f.requestSubmit(); return true; })()");
  await sleep(1500);
  report.toastAfterEdit = await toastText();
  report.requests = br.state.requests.filter((r) => r.method !== 'GET').map((r) => `${r.method} ${r.url.replace(base, '')} -> ${r.status}`);
  report.testConnection = null;
  await br.clickText('button', '测试连接');
  await sleep(2500);
  report.toastAfterTest = await toastText();
  report.requests.push(...br.state.requests.filter((r) => r.method !== 'GET' && !r.url.includes('/auth/login')).map((r) => `${r.method} ${r.url.replace(base, '')} -> ${r.status}`));
  await br.shot(`${SHOTS}/ui_sync_engineer.png`);
  console.log(JSON.stringify(report, null, 1));
} catch (e) {
  console.log('ERR', e.message);
  report._error = e.message;
} finally {
  fs.writeFileSync(`${OUT}/ui_sync_engineer.json`, JSON.stringify(report, null, 1));
  await br.close();
  process.exit(0);
}
