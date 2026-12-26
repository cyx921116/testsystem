// UI 表单校验提示：让服务端返回 422，看页面 toast 给用户看的是什么。
// 用法：node ui_forms.mjs <terminalBaseUrl> <user> <pass>
import fs from 'node:fs';
import { launch, login, sleep } from './cdp.mjs';

const OUT = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/out';
const SHOTS = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/shots';
const [, , base, userArg, passArg] = process.argv;
const report = {};
const br = await launch();
const toastText = () => br.evaluate("[...document.querySelectorAll('[class*=toast]')].filter((el) => el.offsetParent !== null).map((el) => (el.textContent || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).join(' | ')");
async function submitCreate(label, fields, shot) {
  await br.navigate(`${base}/?v=${Date.now()}#/users`);
  await br.waitFor("document.querySelector('#new-username') !== null", { timeout: 10000, label: '新建账号表单' }).catch(async () => {
    await br.clickText('button', '新建账号');
    await br.waitFor("document.querySelector('#new-username') !== null", { timeout: 6000, label: '点开新建账号' });
  });
  await sleep(300);
  for (const [id, value] of Object.entries(fields)) {
    await br.setValue(`#${id}`, value);
  }
  br.reset();
  await br.click('button[type=submit][form=create-user-form], #create-user-form button[type=submit]');
  await sleep(1500);
  const toast = await toastText();
  const reqs = br.state.requests.filter((r) => r.method !== 'GET');
  const lines = [];
  for (const r of reqs) {
    const body = await br.respBody(r);
    lines.push(`${r.method} ${r.url.replace(base, '')} -> ${r.status} ${String(body).slice(0, 420)}`);
  }
  if (shot) await br.shot(`${SHOTS}/ui_form_${shot}.png`);
  report[label] = { toast, requests: lines };
  console.log(`===== ${label}\n  toast: ${toast || '(无)'}\n  ${lines.join('\n  ') || '(没有发出请求：被浏览器原生校验拦下)'}`);
}
try {
  console.log('[login]', (await login(br, base, userArg || 'admin', passArg || 'admin123')).slice(0, 60));
  await submitCreate('T1 用户名不符合「字母开头」(1ab)', { 'new-username': '1ab', 'new-display-name': '校验测试一', 'new-password': 'ValidPass#2026' }, 't1');
  await submitCreate('T2 显示名称超长(200 字)', { 'new-username': 'ui_long_name', 'new-display-name': '长'.repeat(200), 'new-password': 'ValidPass#2026' }, 't2');
  await submitCreate('T3 密码 7 位（前端 minlength=8）', { 'new-username': 'ui_short_pw', 'new-display-name': '短密码', 'new-password': 'Ab#2026' }, 't3');
  await submitCreate('T4 用户名含非法字符', { 'new-username': 'bad name!', 'new-display-name': '非法字符', 'new-password': 'ValidPass#2026' }, 't4');
} catch (e) {
  console.log('FORM TEST ERROR', e.message);
  report._error = e.message;
} finally {
  fs.writeFileSync(`${OUT}/ui_forms.json`, JSON.stringify(report, null, 1));
  await br.close();
  process.exit(0);
}
