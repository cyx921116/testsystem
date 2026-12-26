// 轻量 CDP 测试台：起 headless Chrome，提供 导航 / 求值 / 点击 / 输入 / 等待 / 截图 / 网络与控制台采集。
// 用法：import { launch, sleep } from './cdp.mjs'
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
export const CHROME = process.env.CHROME || 'C:/Program Files/Google/Chrome/Application/chrome.exe';

export async function launch({ width = 1600, height = 1000, dpr = 1 } = {}) {
  const port = 9300 + Math.floor(Math.random() * 600);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'zcode-audit-cdp-'));
  const chrome = spawn(CHROME, ['--headless=new', `--remote-debugging-port=${port}`, `--window-size=${width},${height}`, '--hide-scrollbars',
    '--enable-gpu', '--ignore-gpu-blocklist', '--use-angle=d3d11', `--user-data-dir=${path.join(tmp, 'prof')}`, '--no-first-run', '--no-default-browser-check', 'about:blank'], { stdio: 'ignore' });
  let list = null;
  for (let i = 0; i < 160; i++) {
    try { list = await (await fetch(`http://127.0.0.1:${port}/json`)).json(); if (list.some((t) => t.type === 'page')) break; } catch { /* retry */ }
    await sleep(150);
  }
  const page = list.find((t) => t.type === 'page');
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let id = 0;
  const pending = new Map();
  const state = { console: [], exceptions: [], requests: [], loading: [], cur: null, mark: 0 };
  const reqs = new Map();
  ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); if (m.error) p.rej(new Error(JSON.stringify(m.error))); else p.res(m.result); return; }
    const p = m.params;
    if (m.method === 'Runtime.consoleAPICalled') {
      if (p.type === 'error' || p.type === 'warning') {
        const text = p.args.map((a) => a.value ?? a.description ?? '').join(' ');
        state.console.push({ level: p.type, text: String(text).slice(0, 500), url: state.cur });
      }
    } else if (m.method === 'Runtime.exceptionThrown') {
      state.exceptions.push({ text: String(p.exceptionDetails.exception?.description || p.exceptionDetails.text || '').slice(0, 600), url: state.cur });
    } else if (m.method === 'Network.requestWillBeSent') {
      const r = p.request;
      const rec = { id: p.requestId, method: r.method, url: r.url, postData: r.postData || null, status: null, mime: null, from: state.cur };
      if (r.url.includes('/api/')) { reqs.set(p.requestId, rec); state.requests.push(rec); }
    } else if (m.method === 'Network.responseReceived') {
      const rec = reqs.get(p.requestId);
      if (rec) { rec.status = p.response.status; rec.mime = p.response.mimeType; }
      if (p.response.status >= 400 && !p.response.url.includes('/api/auth/me')) state.loading.push({ kind: 'http', status: p.response.status, url: p.response.url, from: state.cur });
    } else if (m.method === 'Network.loadingFailed') {
      if (!/ERR_ABORTED/.test(p.errorText)) state.loading.push({ kind: 'netfail', error: p.errorText, url: reqs.get(p.requestId)?.url, from: state.cur });
    }
  };
  const send = (method, params = {}) => new Promise((res, rej) => { const i = ++id; pending.set(i, { res, rej }); ws.send(JSON.stringify({ id: i, method, params })); });
  await send('Runtime.enable'); await send('Page.enable'); await send('Network.enable');
  await send('Network.setCacheDisabled', { cacheDisabled: true });
  await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: dpr, mobile: false });

  const evaluate = async (expression) => {
    const r = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error(String(r.exceptionDetails.exception?.description || r.exceptionDetails.text).slice(0, 500));
    return r.result ? r.result.value : undefined;
  };
  const navigate = async (url) => {
    state.cur = url;
    await send('Page.navigate', { url });
    await sleep(700);
  };
  const waitFor = async (expr, { timeout = 8000, interval = 200, label = '' } = {}) => {
    const t0 = Date.now();
    let lastErr = null;
    while (Date.now() - t0 < timeout) {
      try { if (await evaluate(expr)) return true; } catch (e) { lastErr = e; }
      await sleep(interval);
    }
    throw new Error(`waitFor 超时(${timeout}ms)${label ? ' ' + label : ''}${lastErr ? ' · ' + lastErr.message.slice(0, 200) : ''}`);
  };
  const shot = async (file) => {
    const r = await send('Page.captureScreenshot', { format: 'png' });
    if (file) { fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, Buffer.from(r.data, 'base64')); }
    return r.data;
  };
  const clickText = async (selector, text, { exact = false, nth = 0 } = {}) => evaluate(`(() => {
    const els = [...document.querySelectorAll(${JSON.stringify(selector)})].filter((el) => { const t = (el.textContent || '').replace(/\\s+/g, ' ').trim(); return ${exact ? 't === ' + JSON.stringify(text) : 't.includes(' + JSON.stringify(text) + ')'} && el.offsetParent !== null && !el.disabled; });
    const el = els[${nth}]; if (!el) return false; el.scrollIntoView({ block: 'center' }); el.click(); return true;
  })()`);
  const click = async (selector, nth = 0) => evaluate(`(() => { const el = document.querySelectorAll(${JSON.stringify(selector)})[${nth}]; if (!el) return false; el.scrollIntoView({ block: 'center' }); el.click(); return true; })()`);
  const setValue = async (selector, value, nth = 0) => evaluate(`(() => {
    const el = document.querySelectorAll(${JSON.stringify(selector)})[${nth}]; if (!el) return false;
    const proto = el.tagName === 'SELECT' ? HTMLSelectElement.prototype : el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set; setter.call(el, ${JSON.stringify(value)});
    el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); return true;
  })()`);
  const bodyText = async () => evaluate("((document.querySelector('#app') || document.body).innerText || '').replace(/\\n{2,}/g, '\\n')");
  const reset = () => { state.console.length = 0; state.exceptions.length = 0; state.requests.length = 0; state.loading.length = 0; reqs.clear(); state.mark = 0; };
  const respBody = async (rec) => { try { const r = await send('Network.getResponseBody', { requestId: rec.id }); return r.body.slice(0, 4000); } catch { return null; } };
  const close = async () => { try { ws.close(); } catch { /* ignore */ } chrome.kill(); };
  return { send, evaluate, navigate, waitFor, shot, click, clickText, setValue, bodyText, state, reset, respBody, close, sleep };
}

export async function login(br, base, username = 'admin', password = 'admin123', prefix = '/?v=1') {
  await br.navigate(`${base}${prefix}#/login`);
  await br.waitFor("document.querySelector('input') !== null", { timeout: 10000, label: '登录页' });
  return br.evaluate(`fetch('/api/auth/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: ${JSON.stringify(username)}, password: ${JSON.stringify(password)} }) }).then(async (r) => r.status + ' ' + (await r.text()).slice(0, 200))`);
}
