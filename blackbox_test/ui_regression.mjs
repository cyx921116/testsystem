// 由 run_ui.py 启动，仅使用其临时库。鼠标事件按坐标派发，能发现被遮挡的按钮。
import assert from "node:assert/strict";
import { launch, sleep } from "./audit_20261226/scripts/cdp/cdp.mjs";

const [, , role, base] = process.argv;
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
const b = await launch({ width: 1366, height: 768 });
const { evaluate: read, waitFor, send } = b;
const quote = JSON.stringify;
const failures = [];
let clicks = 0, routes = 0, tabs = 0;
async function check(name, fn) {
  try {
    await fn();
    console.log("PASS", role, name);
  } catch (error) {
    failures.push(name);
    console.error("FAIL", role, name, error.message);
  }
}
async function click(selector, text = "") {
  const target = "[...document.querySelectorAll(" + quote(selector) +
    ")].find(el=>el.getClientRects().length && el.innerText.trim().includes(" + quote(text) + "))";
  await waitFor(target + " != null", { interval: 50, timeout: 4000, label: selector + text });
  const point = await read("(()=>{const e=" + target + ";" + [
    "e.scrollIntoView({block:'center',inline:'center',behavior:'instant'});",
    "const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;",
    "if(e.disabled || !e.contains(document.elementFromPoint(x,y))) return null;",
    "return {x,y};})()",
  ].join(""));
  assert.ok(point, "禁用或被遮挡 " + selector + " " + text);
  for (const type of ["mousePressed", "mouseReleased"]) {
    await send("Input.dispatchMouseEvent", { type, ...point, button: "left", clickCount: 1 });
  }
  clicks++;
  await sleep(55);
}
async function key(key, code) {
  for (const type of ["keyDown", "keyUp"]) {
    await send("Input.dispatchKeyEvent", { type, key, code, windowsVirtualKeyCode: {Enter:13, Escape:27, F2:113}[key],
      text: type === "keyDown" && key === "Enter" ? "\r" : "" });
  }
}
async function login(user) {
  await b.navigate("about:blank");
  await send("Network.clearBrowserCookies");
  await b.navigate(base + "/#/login");
  await waitFor("document.querySelector('input[type=password]')");
  await b.setValue('input[autocomplete=username]', user);
  await b.setValue('input[type=password]', user === "admin" ? "admin123" : "Test-ui-123");
  await click(".password-toggle");
  assert.ok(await read("document.querySelector('.password-input-wrap input').type === 'text'"));
  await click(".password-toggle");
  await click("form button[type=submit]");
  await waitFor("document.querySelector('nav a')");
  await sleep(300);
}
const link = hash => 'nav a[href="' + hash + '"]';
async function visit(hash) {
  await click(link(hash));
  await waitFor("location.hash === " + quote(hash) + " && document.querySelector('.page-container,.console-page')?.innerText.trim().length > 0", {label:hash});
  await sleep(250);
  assert.ok(await read("document.querySelector(" + quote(link(hash)) + ").classList.contains('active')"), hash);
  routes++;
}
async function sweep(user) {
  const links = await read("[...document.querySelectorAll('nav a')].map(e=>e.getAttribute('href'))");
  console.log(role, user, links.join(","));
  if (user === "admin") assert.equal(links.length, {terminal:13,hub:19,cloud:17}[role]);
  else assert.ok(links.length && !links.includes("#/users"));
  for (const hash of links) {
    await check(user + " " + hash, async () => {
      await visit(hash);
      if (user !== "admin") return;
      const groups = ".section-tabs, .console-tabs, .seg-tabs, .seg[aria-label]";
      const selectors = await read("[...document.querySelectorAll(" + quote(groups) + ")].filter(el=>el.offsetWidth).map(el=>[el.classList[0], [...el.querySelectorAll('button')].map(x=>x.innerText.trim())])");
      for (const [group, labels] of selectors) {
        for (const label of labels.reverse()) {
          await click("." + group + " button", label);
          assert.ok(await read("[...document.querySelectorAll(" + quote("." + group + " button.active") + ")].some(e=>e.innerText.trim().includes(" + quote(label) + "))"), label);
          tabs++;
        }
      }
    });
  }
}
// 只延迟已从真实服务收到的一次响应，不伪造业务结果。
async function hold(prefix, suffix = "") {
  await read("(()=>{const orig=window.fetch; window.release=null; window.fetch=async (...args)=>{" +
    "if(!String(args[0]).startsWith(" + quote(prefix) + ") || !String(args[0]).endsWith(" + quote(suffix) + ")) return orig(...args);" +
    "window.fetch=orig;const response=await orig(...args);await new Promise(r=>window.release=r);return response;};})()");
}
async function scan(sn) {
  await click("#sn-input");
  await b.setValue("#sn-input", sn);
  await key("Enter", "Enter");
}
async function production() {
  await visit("#/");
  await waitFor("document.querySelector('#production-product option[value=UITEST]')");
  await b.setValue("#production-product", "UITEST");
  await waitFor("document.querySelector('#production-flow')?.selectedOptions[0]?.textContent.includes('浏览器回归')");
  await check("清空后迟到的扫码不得重新绑定", async () => {
    await hold("/api/test-runs/scan");
    await scan("UI-SCAN-OLD");
    await waitFor("typeof window.release === 'function'", {label:"旧扫码响应"});
    await click(".scan-row button", "清空");
    await read("window.release()");
    await sleep(300);
    assert.equal(await read("document.querySelector('#sn-input').value"), "");
    assert.ok(await read("document.querySelector('.start-button').disabled"));
  });
  await check("连扫时迟到的结果不得覆盖新 SN", async () => {
    await hold("/api/test-runs/scan");
    await scan("UI-FIRST-001");
    await waitFor("typeof window.release === 'function'", {label:"首个扫码响应"});
    await scan("UI-SECOND-002");
    await waitFor("document.querySelector('.result-banner.ready')?.innerText.includes('UI-SECOND-002')");
    await read("window.release()");
    await sleep(300);
    assert.equal(await read("document.querySelector('#sn-input').value"), "UI-SECOND-002");
  });
  await check("扫码、F2 连按、防重、查看报告、下一台", async () => {
    await scan("UI-PASS-0001");
    await waitFor("document.querySelector('.result-banner.ready')?.innerText.includes('UI-PASS-0001')");
    await key("F2","F2");
    await key("F2","F2");
    await waitFor("document.querySelector('.result-banner.pass') && document.querySelector('#sn-input') === document.activeElement");
    assert.equal(b.state.requests.filter(r=>r.method==="POST" && r.url.endsWith("/api/test-runs")).length, 1);
    await click(".banner-actions button", "查看报告");
    await waitFor("document.querySelector('.modal')?.innerText.includes('UI-PASS-0001')");
    await key("Escape","Escape");
    await click(".banner-actions button", "下一台");
    assert.equal(await read("document.querySelector('#sn-input').value"), "");
  });
  await check("点击开始、取消停止、确认停止，迟到的停止响应不影响下一台", async () => {
    await b.setValue("#production-product", "UISTOP");
    await waitFor("document.querySelector('#production-flow')?.selectedOptions[0]?.textContent.includes('停止回归')");
    await scan("UI-STOP-0001");
    await waitFor("document.querySelector('.result-banner.ready')");
    await click(".start-button");
    await waitFor("document.querySelector('.result-banner.running')");
    await click(".banner-actions button", "停止测试");
    await click(".modal-footer button", "取消");
    assert.equal(b.state.requests.filter(r=>r.url.endsWith("/stop")).length, 0);
    await hold("/api/test-runs/", "/stop");
    await click(".banner-actions button", "停止测试");
    await click(".modal-footer button", "停止测试");
    await waitFor("typeof window.release === 'function' && document.querySelector('.result-banner.fail')");
    await click(".banner-actions button", "下一台");
    await scan("UI-STOP-0002");
    await waitFor("document.querySelector('.result-banner.ready')?.innerText.includes('UI-STOP-0002')");
    await read("window.release()");
    await sleep(600);
    assert.ok(await read("document.querySelector('.result-banner.ready')?.innerText.includes('UI-STOP-0002')"));
    assert.equal(b.state.requests.filter(r=>r.url.endsWith("/stop")).length, 1);
  });
  await check("报告筛选、取消删除、删除、恢复", async () => {
    await visit("#/reports");
    await b.setValue("#report-sn","UI-PASS-0001");
    await click(".filter-bar button", "查询");
    await click(".table-actions button","删除");
    await click(".modal-footer button","取消");
    await click(".table-actions button","删除");
    await click(".modal-footer button","移入回收站");
    await waitFor("!document.querySelector('.table-actions')");
    await click(".section-tabs button", "回收站");
    await waitFor("document.querySelector('.table-actions')");
    assert.ok(await read("![...document.querySelectorAll('button')].some(e=>e.innerText.includes('清空回收站') && !e.disabled)"));
    await click("button", "清空条件");
    await waitFor("[...document.querySelectorAll('button')].some(e=>e.innerText.includes('清空回收站') && !e.disabled)");
    await click("button", "清空回收站");
    await click(".modal-footer button", "取消");
    await click(".table-actions button","恢复");
    await waitFor("!document.querySelector('.table-actions')");
    await click(".section-tabs button", "报告列表");
    await waitFor("document.querySelector('tbody')?.innerText.includes('UI-PASS-0001')");
  });
  await check("新建仿真通讯项并回读", async () => {
    await visit("#/protocols");
    await click("button", "新建通讯项");
    await b.setValue("#comm-item-protocol", "simulator");
    await b.setValue("#comm-item-label", "UI仿真口");
    await click(".comm-item-form button[type=submit]");
    await waitFor("!document.querySelector('.modal') && document.querySelector('.page-container').innerText.includes('UI仿真口')");
  });
  await check("新增账号、变更角色并回读", async () => {
    await visit("#/users");
    await click("button", "新建账号");
    await b.setValue("#new-username", "qaextra");
    await b.setValue("#new-display-name", "回归工程师");
    await b.setValue("#new-role", "engineer");
    await b.setValue("#new-password", "Test-ui-456");
    await click(".modal-footer button", "创建账号");
    await waitFor("document.querySelector('tbody')?.innerText.includes('qaextra')");
  });
  await check("新建单通道老化任务", async () => {
    await visit("#/aging");
    await click(".job-create");
    await b.setValue("#aging-name", "UI老化");
    await waitFor("document.querySelector('#aging-product option[value=UITEST]')");
    await b.setValue("#aging-product", "UITEST");
    await b.setValue("#aging-channels", "1");
    await b.setValue("#aging-cycles", "1");
    await waitFor("document.querySelector('.modal button[type=submit]:enabled')");
    await click(".modal button[type=submit]");
    await waitFor("document.querySelector('.job-items')?.innerText.includes('UI老化')");
  });
  await check("设备页内旧书签切换", async () => {
    await visit("#/device");
    await click(".console-tab", "机器配置");
    await read("location.hash='/diagnostics'");
    await waitFor("location.hash.includes('tab=diagnostics')");
    assert.ok(await read("document.querySelector('.console-tab.active').innerText.includes('设备诊断')"));
  });
}
async function hubReports() {
  await visit("#/reports");
  await click(".seg button", "回收站");
  await waitFor("document.querySelector('tbody')?.innerText.includes('UI-SAMPLE-0')");
  await b.setValue("input[aria-label=SN]", "UI-SAMPLE-0");
  await waitFor("document.querySelectorAll('tbody tr').length === 1");
  await check("筛选部分报告时不可按筛选数量清空整个回收站", async () => {
    assert.ok(await read("![...document.querySelectorAll('button')].some(e=>e.innerText.includes('清空回收站') && !e.disabled)"));
  });
  await check("筛选返回乱序时保留最新记录", async () => {
    await hold("/api/reports?");
    await b.setValue("input[aria-label=SN]", "UI-SAMPLE-1");
    await waitFor("typeof window.release === 'function'", {label:"旧筛选响应"});
    await b.setValue("input[aria-label=SN]", "NON-MATCHING");
    await waitFor("document.querySelector('.stat-meta b').innerText === '0' && !document.querySelector('tbody')");
    await read("window.release()");
    await sleep(400);
    assert.ok(!await read("document.querySelector('tbody')?.innerText.includes('UI-SAMPLE-1')"));
  });
  await check("移除筛选后清空操作可取消", async () => {
    await b.setValue("input[aria-label=SN]", "");
    await waitFor("document.querySelectorAll('tbody tr').length === 2");
    await click("button", "清空回收站");
    await waitFor("document.querySelector('.modal')?.innerText.includes('全部 2 份')");
    await click(".modal-footer button", "取消");
    assert.equal(await read("document.querySelectorAll('tbody tr').length"), 2);
  });
  await check("按确认时的完整清单清空临时报告", async () => {
    await click("button", "清空回收站");
    await click(".modal-footer button", "全部彻底删除");
    await waitFor("document.body.innerText.includes('回收站是空的')");
    assert.ok(b.state.requests.some(r=>r.method==="POST" && /empty-trash\?expected_count=2&expected_revision=[a-f0-9]{64}/.test(r.url)));
  });
}
async function cloudReports() {
  await visit("#/reports");
  await waitFor("document.querySelector('tbody')?.innerText.includes('UI-SAMPLE-')");
  await click("tbody .text-button", "查看");
  await waitFor("document.querySelector('.report-sn')?.innerText.includes('UI-SAMPLE-')");
  assert.ok(!await read("[...document.querySelectorAll('.modal button')].some(e=>/移入回收站|恢复报告|彻底删除|登记维修/.test(e.innerText))"));
  await click(".modal-footer button", "关闭");
  await click(".seg button", "回收站");
  assert.ok(!await read("[...document.querySelectorAll('button')].some(e=>e.innerText.includes('清空回收站'))"));
  await click(".seg button", "报告");
}
async function firmwareChange() {
  await visit("#/firmware");
  const local = role === "terminal";
  if (local) await click("button","登记固件");
  const picker = local ? "#firmware-register-form input[type=file]" : ".release input[type=file]";
  await waitFor("document.querySelector(" + quote(picker) + ")");
  await read("(()=>{const el=document.querySelector(" + quote(picker) + ");const d=new DataTransfer();" +
    "d.items.add(new File(['UI regression bytes'],'note-ui.bin',{type:'application/octet-stream'}));" +
    "el.files=d.files;el.dispatchEvent(new Event('change',{bubbles:true}));})()");
  await b.setValue(local ? "#firmware-version" : '.release input[placeholder="如 1.2.3"]', "3.0.1");
  const button = local ? 'button[form="firmware-register-form"]' : '.release button[type=submit]';
  await click(button);
  await waitFor("document.querySelector('#change-note-input')");
  await b.setValue("#change-note-input","   ");
  assert.ok(await read("document.querySelector('.change-note [type=submit]').disabled"));
  await b.setValue("#change-note-input","回归测试固件 3.0.1 入仓");
  await click(".change-note [type=submit]");
  await waitFor("!document.querySelector('.change-note') && !document.querySelector('#firmware-register-form') && document.body.innerText.includes('note-ui.bin') && document.body.innerText.includes('3.0.1')");
  if (local) {
    await waitFor("document.querySelector('.drawer')?.innerText.includes('3.0.1')");
    await click(".drawer .modal-close");
    await waitFor("!document.querySelector('.drawer-backdrop')");
  }
}
async function importBundle() {
  await visit(role === "hub" ? "#/flows" : "#/scripts");
  await waitFor("document.querySelector('.editor-title')");
  if (!await read("document.querySelector('.library-search input')?.offsetWidth")) await click(".lib-toggle");
  for (const timeout of [2000, 2300]) {
    const scripts = ["A","B"].map(suffix => ({
      schema_version: 1, name: "批量导入验证" + suffix, product_model: "UITEST", variables: {},
      steps: [{id:"s1",name:"模拟检查",protocol:"simulator",timeout_ms:timeout,retries:0,on_fail:"stop",
        actions:[{type:"assert",actual:"1",operator:"equals",expected:"1"}]}],
    }));
    await click(".library-tools button", "导入");
    await waitFor("document.querySelector('.import-pick')");
    await read("(()=>{const el=document.querySelector('.modal input[type=file]');const d=new DataTransfer();" +
      "d.items.add(new File([" + quote(JSON.stringify({scripts})) + "],'flows.json',{type:'application/json'}));" +
      "el.files=d.files;el.dispatchEvent(new Event('change',{bubbles:true}));})()");
    await click(".modal-footer button", "开始导入");
    await waitFor("document.querySelector('#change-note-input')");
    await b.setValue("#change-note-input","回归批次 " + timeout);
    await click(".change-note [type=submit]");
    await waitFor("document.querySelector('.modal-footer')?.innerText.includes('已导入')");
    await click(".modal-footer button","关闭");
    await b.setValue(".library-search input","批量导入验证");
    await waitFor("document.querySelectorAll('.script-list-item').length === 2");
  }
}
async function editing() {
  await visit(role === "hub" ? "#/flows" : "#/scripts");
  await waitFor("document.querySelector('.editor-title')");
  if (!await read("document.querySelector('.library-search input')?.offsetWidth")) await click(".lib-toggle");
  await b.setValue(".library-search input", "长流程编辑回归");
  await click(".script-list-item","长流程编辑回归");
  await waitFor("document.querySelector('.editor-title').value==='长流程编辑回归'");
  await click(".mode-switch button", "分块编辑");
  await b.setValue(".workbench aside input","long33");
  await click(".workbench nav button","深度校验33");
  await waitFor("document.querySelector('.workbench .breadcrumb').textContent.includes('深度校验33')");
  await b.setValue('.workbench [aria-label="步骤名称"]', "工装复核33");
  await waitFor("document.querySelector('.workbench .cm-content').innerText.includes('工装复核33')");
  await click(".workbench .cm-content");
  await send("Input.dispatchKeyEvent", {type:"keyDown", key:"Home", code:"Home", modifiers:2, windowsVirtualKeyCode:36});
  await send("Input.dispatchKeyEvent", {type:"keyUp", key:"Home", code:"Home", modifiers:2, windowsVirtualKeyCode:36});
  await send("Input.insertText", {text: "!"});
  await waitFor("document.querySelector('.workbench .json-flow-error')");
  assert.ok(await read("document.querySelector('.workbench nav button').disabled"));
  await click(".workbench button", "放弃未解析输入");
  await waitFor("!document.querySelector('.workbench .json-flow-error') && !document.querySelector('.workbench nav button').disabled");
  await click(".workbench header button", "批量替换");
  await b.setValue('[aria-label="限定字段"]', "timeout_ms");
  await b.setValue('[aria-label="查找值"]', "3100");
  await b.setValue('[aria-label="替换值"]', "4100");
  await click(".workbench form button","预览替换");
  assert.equal(await read("document.querySelectorAll('.workbench .matches label').length"),35);
  await click(".workbench .replace-bar button","全选");
  await click(".workbench .replace-bar button","应用到草稿");
  await waitFor("document.querySelector('.workbench .cm-content').innerText.includes('4100')");
  await click('[aria-label="撤销"]');
  await waitFor("document.querySelector('.workbench .cm-content').innerText.includes('3100')");
  await click('[aria-label="重做"]');
  await waitFor("document.querySelector('.workbench .cm-content').innerText.includes('4100')");
  const save = role === "terminal" ? "保存新版本" : "保存草稿";
  await click(".head-actions button",save);
  await waitFor("document.querySelector('.change-note[open]')");
  assert.ok(await read("document.querySelector('.change-note [type=submit]').disabled"));
  await click(".change-note button","取消");
  assert.ok(await read("document.querySelector('.version-chip.dirty')!==null"));
  await click(".head-actions button",save);
  await waitFor("document.querySelector('#change-note-input')");
  await b.setValue("#change-note-input","长流程超时批量调整 3100 至 4100");
  await click(".change-note [type=submit]");
  await waitFor("!document.querySelector('.version-chip.dirty')");
  if (role === "hub") {
    await click(".bar-actions button","发布并下发");
    await waitFor("document.querySelector('#change-note-input')");
    await b.setValue("#change-note-input","发布已复核的测试流程");
    await click(".change-note [type=submit]");
    await waitFor("document.querySelector('.version-chip')?.innerText.includes('版本 1')");
  }
}
try {
  for (const user of ["admin","qaengineer","qaoperator"]) {
    await check(user + " 登录与页面巡检", async () => {
      await login(user);
      if (user === "admin" && role === "terminal") await production();
      if (user === "admin" && role === "hub") await hubReports();
      if (user === "admin" && role === "cloud") await check("站点报告详情和回收站只读", cloudReports);
      await sweep(user);
      if (user === "admin" && role !== "cloud") await check("固件上传与变更登记", firmwareChange);
      if (user === "admin" && role !== "cloud") await check("批量导入与替换两个流程", importBundle);
      if (user === "admin" && role !== "cloud") await check("35 步编辑、筛选、批量替换、撤销和提交", editing);
    });
  }
  const errors = [...new Set([...b.state.exceptions, ...b.state.console.filter(e=>e.level==="error")].map(e=>e.text))];
  const bad = b.state.loading.filter(e=>e.status >= 400).map(e=>[e.status, e.url]);
  console.log(JSON.stringify({ role, routes, tabs, clicks, failures, errors, bad }));
  if (failures.length || errors.length || bad.length) process.exitCode = 1;
} finally {
  await b.close();
}
