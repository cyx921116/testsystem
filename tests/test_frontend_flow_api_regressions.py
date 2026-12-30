from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FRONTEND_LIB = ROOT / "src/testsystem/frontend/src/lib"


def run_node_tests(tmp_path: Path, filename: str, script: str) -> None:
    script_path = tmp_path / filename
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        ["node", "--test", str(script_path)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, f"Node 回归测试失败（{filename}）：\n{proc.stdout}\n{proc.stderr}"


HOOKS_PRELUDE = r"""
import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.endsWith('.vue')) {
      return { url: 'data:text/javascript,export default {};', shortCircuit: true };
    }
    if (specifier === 'vue' && context.parentURL && context.parentURL.endsWith('/changeNote.ts')) {
      return {
        url: 'data:text/javascript,export const createApp = (...args) => globalThis.__fakeCreateApp(...args);',
        shortCircuit: true,
      };
    }
    if ((specifier.startsWith('./') || specifier.startsWith('../')) && !/\.[a-z0-9]+$/i.test(specifier)) {
      try { return nextResolve(specifier + '.ts', context); } catch { /* fall through */ }
    }
    return nextResolve(specifier, context);
  },
});
"""


def test_api_scoped_signal_timeout_upload_download_regressions(tmp_path: Path) -> None:
    script = HOOKS_PRELUDE + """
const apiMod = await import(__API_MOD__);
const { api, apiUpload, apiDownload, ApiError, setScopedQuery, setConnectivityHandler, setUnauthorizedHandler } = apiMod;
const { normalizeChangeNoteHeader } = await import(__CHANGE_NOTE_QUEUE_MOD__);

const origFetch = globalThis.fetch;
const origXHR = globalThis.XMLHttpRequest;
const origDoc = globalThis.document;

function reset(t) {
  t.after(() => {
    globalThis.fetch = origFetch;
    if (origXHR === undefined) delete globalThis.XMLHttpRequest; else globalThis.XMLHttpRequest = origXHR;
    if (origDoc === undefined) delete globalThis.document; else globalThis.document = origDoc;
    setScopedQuery('/api/scripts', '');
    setConnectivityHandler(() => {});
    setUnauthorizedHandler(() => {});
  });
  setConnectivityHandler(() => {});
  setUnauthorizedHandler(() => {});
  setScopedQuery('/api/scripts', '');
}

function jsonResponse(body, status = 200, headers = {}) {
  return new Response(typeof body === 'string' ? body : JSON.stringify(body), { status, headers });
}

async function withTimeout(promise, ms = 2000) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('operation timed out')), ms); }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

test('scoped uses URL searchParams.has and pathname segment boundaries', async (t) => {
  reset(t);
  setScopedQuery('/api/scripts', 'site=site-a');
  const seen = [];
  globalThis.fetch = async (url) => { seen.push(String(url)); return jsonResponse({ ok: true }); };

  await api('/api/scripts?website=1');
  await api('/api/scripts');
  await api('/api/scripts/42?foo=bar');
  await api('/api/scripts?site=manual&website=1');
  await api('/api/scripts-archive?website=1');
  await api('/api/scriptsx');
  await api('/api/scripts?foo=site%3Dbar');

  const q0 = new URL(seen[0], 'http://x').searchParams;
  assert.equal(q0.get('website'), '1');
  assert.equal(q0.get('site'), 'site-a');
  assert.equal(new URL(seen[1], 'http://x').searchParams.get('site'), 'site-a');
  assert.equal(new URL(seen[2], 'http://x').searchParams.get('site'), 'site-a');
  const q3 = new URL(seen[3], 'http://x').searchParams;
  assert.equal(q3.get('site'), 'manual');
  assert.equal(q3.getAll('site').length, 1);
  assert.equal(seen[4], '/api/scripts-archive?website=1');
  assert.equal(seen[5], '/api/scriptsx');
  assert.equal(new URL(seen[6], 'http://x').searchParams.get('site'), 'site-a');
});

test('scoped also applies to apiUpload open URL', async (t) => {
  reset(t);
  setScopedQuery('/api/scripts', 'site=site-b');
  const opened = [];
  class MinimalXHR {
    constructor() { this.upload = {}; }
    open(method, url) { opened.push([method, url]); }
    setRequestHeader() {}
    send() { this.status = 200; this.responseText = '{}'; this.onload(); }
  }
  globalThis.XMLHttpRequest = MinimalXHR;
  await apiUpload('/api/scripts/9/export?website=1', new Blob(['x']));
  assert.equal(opened.length, 1);
  assert.equal(opened[0][0], 'POST');
  const u = new URL(opened[0][1], 'http://x');
  assert.equal(u.searchParams.get('website'), '1');
  assert.equal(u.searchParams.get('site'), 'site-b');
});

test('api abort and timeout propagate named errors without marking offline', async (t) => {
  reset(t);
  const connectivity = [];
  setConnectivityHandler((online) => connectivity.push(online));

  globalThis.fetch = (url, init) => new Promise((resolve, reject) => {
    const signal = init.signal;
    if (signal?.aborted) { reject(signal.reason); return; }
    signal?.addEventListener('abort', () => reject(signal.reason), { once: true });
  });

  const controller = new AbortController();
  const aborted = api('/api/scripts/1', { signal: controller.signal });
  setTimeout(() => controller.abort(), 10);
  await assert.rejects(aborted, (err) => err?.name === 'AbortError');
  assert.deepEqual(connectivity, [], 'abort must not touch connectivity');

  await assert.rejects(api('/api/scripts/1', { timeoutMs: 25 }), (err) => err?.name === 'TimeoutError');
  assert.deepEqual(connectivity, [], 'timeout must not touch connectivity');

  const pre = new AbortController();
  pre.abort();
  await assert.rejects(api('/api/scripts/1', { signal: pre.signal }), (err) => err?.name === 'AbortError');
  assert.deepEqual(connectivity, []);
});

test('api distinguishes network TypeError from construction errors and keeps long requests working', async (t) => {
  reset(t);
  const connectivity = [];
  setConnectivityHandler((online) => connectivity.push(online));

  globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };
  await assert.rejects(api('/api/scripts'), (err) => {
    assert.ok(err instanceof ApiError);
    assert.match(err.message, /无法连接后端服务/);
    return true;
  });
  assert.deepEqual(connectivity, [false]);

  connectivity.length = 0;
  const constructionErr = new TypeError('String contains non ISO-8859-1 code points in header value');
  globalThis.fetch = async () => { throw constructionErr; };
  await assert.rejects(api('/api/scripts'), (err) => err === constructionErr);
  assert.deepEqual(connectivity, []);

  const genericErr = new Error('invalid method or URL');
  globalThis.fetch = async () => { throw genericErr; };
  await assert.rejects(api('/api/scripts'), (err) => err === genericErr);
  assert.deepEqual(connectivity, []);

  globalThis.fetch = async () => {
    await new Promise((r) => setTimeout(r, 60));
    return jsonResponse({ ok: true });
  };
  const result = await api('/api/scripts/validate', { method: 'POST', body: { definition: { steps: [] } } });
  assert.deepEqual(result, { ok: true });
  assert.deepEqual(connectivity, [true], 'non-network TypeError must not report offline');
});

test('api changeNote header normalization avoids raw non-ASCII and bare percent, explicit note skips dialog', async (t) => {
  reset(t);
  const captured = [];
  globalThis.fetch = async (url, init) => {
    captured.push(init.headers['X-Change-Note']);
    return jsonResponse({ id: 1 });
  };
  globalThis.document = {
    createElement() { throw new Error('changeNote dialog must not open for explicit note'); },
  };

  await api('/api/scripts/12', { method: 'PUT', changeNote: '调整主轴100%', body: {} });
  assert.equal(decodeURIComponent(captured[0]), '调整主轴100%');
  assert.match(captured[0], /^[\\x20-\\x7e]+$/);
  assert.doesNotMatch(captured[0], /%(?![0-9a-fA-F]{2})/);

  const encoded = encodeURIComponent('已编码 100% 说明');
  await api('/api/scripts/12', { method: 'PUT', changeNote: encoded, body: {} });
  assert.equal(captured[1], encoded);
  assert.equal(decodeURIComponent(captured[1]), '已编码 100% 说明');

  assert.equal(normalizeChangeNoteHeader('100% ok'), '100%25 ok');
  assert.equal(normalizeChangeNoteHeader('already%20encoded'), 'already%20encoded');
  assert.equal(decodeURIComponent(normalizeChangeNoteHeader('裸中文')), '裸中文');
});

class FakeXHR {
  static instances = [];
  static onSend = null;
  constructor() {
    FakeXHR.instances.push(this);
    this.headers = {};
    this.upload = {};
    this.timeout = 0;
    this.status = 0;
    this.responseText = '';
    this.abortedCount = 0;
    this.sent = false;
  }
  open(method, url) { this.method = method; this.url = url; }
  setRequestHeader(key, value) {
    if (/[^\\x00-\\x7f]/.test(String(value))) throw new TypeError('non ISO-8859-1 header');
    this.headers[key.toLowerCase()] = String(value);
  }
  abort() {
    this.abortedCount += 1;
    if (this.onabort) this.onabort();
  }
  send(body) {
    this.sent = true;
    this.body = body;
    if (FakeXHR.onSend) FakeXHR.onSend(this);
  }
}

function setupXHR(t) {
  reset(t);
  FakeXHR.instances = [];
  FakeXHR.onSend = null;
  globalThis.XMLHttpRequest = FakeXHR;
  return FakeXHR;
}

test('apiUpload merges headers, normalizes X-Change-Note, resolves progress and 2xx', async (t) => {
  const Fake = setupXHR(t);
  const progress = [];
  Fake.onSend = (xhr) => {
    xhr.upload.onprogress?.({ lengthComputable: true, loaded: 3, total: 4 });
    xhr.status = 200;
    xhr.responseText = JSON.stringify({ message: '固件已释放', id: 5 });
    xhr.onload();
  };
  const note = encodeURIComponent('上传固件说明');
  const result = await apiUpload('/api/firmware/upload?version=1.0.0', new Blob(['abc']), (p) => progress.push(p), {
    headers: { 'X-Change-Note': note, 'X-Extra': 'extra-1' },
  });
  assert.equal(result.message, '固件已释放');
  assert.deepEqual(progress, [75]);
  const xhr = Fake.instances[0];
  assert.equal(xhr.method, 'POST');
  assert.equal(xhr.headers['x-change-note'], note);
  assert.equal(xhr.headers['x-extra'], 'extra-1');

  Fake.onSend = (xhr) => {
    xhr.status = 200;
    xhr.responseText = '{}';
    xhr.onload();
  };
  await apiUpload('/api/firmware/upload', new Blob(['abc']), undefined, { headers: { 'X-Change-Note': '裸中文 50%' } });
  assert.doesNotMatch(Fake.instances[1].headers['x-change-note'], /[^\\x20-\\x7e]/);
  assert.equal(decodeURIComponent(Fake.instances[1].headers['x-change-note']), '裸中文 50%');
});

test('apiUpload 401 invokes unauthorized handler and 422 array/object detail is readable', async (t) => {
  const Fake = setupXHR(t);
  let unauthorized = 0;
  setUnauthorizedHandler(() => { unauthorized += 1; });
  Fake.onSend = (xhr) => {
    xhr.status = 401;
    xhr.responseText = JSON.stringify({ detail: '登录已过期' });
    xhr.onload();
  };
  await assert.rejects(apiUpload('/api/firmware/upload', new Blob(['x'])), (err) => {
    assert.equal(err.status, 401);
    assert.match(err.message, /登录已过期/);
    return true;
  });
  assert.equal(unauthorized, 1);

  Fake.onSend = (xhr) => {
    xhr.status = 422;
    xhr.responseText = JSON.stringify({ detail: [{ loc: ['body', 'version'], msg: 'too long', type: 'string_too_long', ctx: { max_length: 10 } }] });
    xhr.onload();
  };
  await assert.rejects(apiUpload('/api/firmware/upload', new Blob(['x'])), (err) => {
    assert.equal(err.status, 422);
    assert.match(err.message, /version/);
    assert.match(err.message, /10/);
    assert.ok(Array.isArray(err.detail));
    return true;
  });

  Fake.onSend = (xhr) => {
    xhr.status = 422;
    xhr.responseText = JSON.stringify({ detail: { message: '固件参数不合法', errors: ['版本号重复'] } });
    xhr.onload();
  };
  await assert.rejects(apiUpload('/api/firmware/upload', new Blob(['x'])), (err) => {
    assert.equal(err.status, 422);
    assert.match(err.message, /固件参数不合法/);
    assert.match(err.message, /版本号重复/);
    assert.doesNotMatch(err.message, /\\[object Object\\]/);
    return true;
  });
});

test('apiUpload signal abort calls xhr.abort without offline, onerror marks offline, ontimeout is TimeoutError', async (t) => {
  const Fake = setupXHR(t);
  const connectivity = [];
  setConnectivityHandler((online) => connectivity.push(online));

  const controller = new AbortController();
  const pending = apiUpload('/api/firmware/upload', new Blob(['x']), undefined, { signal: controller.signal });
  const xhr = Fake.instances[0];
  controller.abort();
  await assert.rejects(pending, (err) => err?.name === 'AbortError');
  assert.equal(xhr.abortedCount, 1);
  assert.deepEqual(connectivity, []);

  const pre = new AbortController();
  pre.abort();
  await assert.rejects(apiUpload('/api/firmware/upload', new Blob(['x']), undefined, { signal: pre.signal }), (err) => err?.name === 'AbortError');
  assert.equal(Fake.instances.length, 1, 'pre-aborted upload should not create/send XHR');

  Fake.onSend = (item) => item.onerror();
  await assert.rejects(apiUpload('/api/firmware/upload', new Blob(['x'])), (err) => err instanceof ApiError && /无法连接/.test(err.message));
  assert.deepEqual(connectivity, [false]);

  connectivity.length = 0;
  Fake.onSend = null;
  const timed = apiUpload('/api/firmware/upload', new Blob(['x']), undefined, { timeoutMs: 456 });
  const timeoutXhr = Fake.instances.at(-1);
  assert.equal(timeoutXhr.timeout, 456);
  timeoutXhr.ontimeout();
  await assert.rejects(timed, (err) => err?.name === 'TimeoutError');
  assert.deepEqual(connectivity, []);
});

function installDownloadDom() {
  const clicks = [];
  const created = [];
  globalThis.document = {
    body: { appendChild(node) { node.parentNode = this; return node; } },
    createElement(tag) {
      const el = {
        tag,
        href: '',
        download: '',
        style: {},
        parentNode: null,
        clicked: false,
        removed: false,
        click() { this.clicked = true; clicks.push(this.download); },
        remove() { this.removed = true; },
      };
      created.push(el);
      return el;
    },
  };
  return { clicks, created };
}

test('apiDownload extracts filename* and legacy filename safely and never clicks on 401/404', async (t) => {
  reset(t);
  const dom = installDownloadDom();
  const origCreate = URL.createObjectURL;
  const origRevoke = URL.revokeObjectURL;
  URL.createObjectURL = () => 'blob:mock-download';
  URL.revokeObjectURL = () => {};
  t.after(() => { URL.createObjectURL = origCreate; URL.revokeObjectURL = origRevoke; });

  let unauthorized = 0;
  setUnauthorizedHandler(() => { unauthorized += 1; });

  globalThis.fetch = async () => jsonResponse('bytes', 200, {
    'Content-Disposition': "attachment; filename*=UTF-8''%E6%8A%A5%E8%A1%A8%2F2026.xlsx",
  });
  await apiDownload('/api/export/1');
  assert.deepEqual(dom.clicks, ['报表_2026.xlsx']);

  globalThis.fetch = async () => jsonResponse('bytes', 200, {
    'Content-Disposition': 'attachment; filename="../../evil \\"x.csv"',
  });
  await apiDownload('/api/export/2');
  assert.equal(dom.clicks.length, 2);
  assert.doesNotMatch(dom.clicks[1], /[\\\\/"\\x00-\\x1f]/);
  assert.doesNotMatch(dom.clicks[1], /^\\./);
  assert.ok(dom.created.every((el) => el.clicked && el.removed));

  globalThis.fetch = async () => jsonResponse({ detail: '未登录' }, 401);
  await assert.rejects(apiDownload('/api/export/401'), (err) => err.status === 401);
  assert.equal(unauthorized, 1);
  assert.equal(dom.clicks.length, 2, '401 must not click download anchor');

  globalThis.fetch = async () => jsonResponse({ detail: '导出记录不存在' }, 404);
  await assert.rejects(apiDownload('/api/export/404'), (err) => err.status === 404 && err.message === '导出记录不存在');
  assert.equal(dom.clicks.length, 2, '404 must not click download anchor');

  globalThis.fetch = async () => jsonResponse('plain', 200, { 'Content-Disposition': "attachment; filename*=UTF-8''%E0%A4%A" });
  await apiDownload('/api/export/fallback', 'fallback/文件.csv');
  assert.equal(dom.clicks.at(-1), dom.clicks.at(-1).replace(/[\\\\/]/g, '_'));
  assert.doesNotMatch(dom.clicks.at(-1), /[\\\\/]/);
});
"""
    script = script.replace("__API_MOD__", json.dumps((FRONTEND_LIB / "api.ts").as_uri()))
    script = script.replace("__CHANGE_NOTE_QUEUE_MOD__", json.dumps((FRONTEND_LIB / "changeNoteQueue.ts").as_uri()))
    run_node_tests(tmp_path, "frontend-api-regressions.test.mjs", script)


def test_change_note_queue_editor_guards_and_overwrite_regressions(tmp_path: Path) -> None:
    script = HOOKS_PRELUDE + """
const { askChangeNote, changeAction } = await import(__CHANGE_NOTE_MOD__);
const { ChangeNoteQueue } = await import(__CHANGE_NOTE_QUEUE_MOD__);
const flowState = await import(__FLOW_STATE_MOD__);
const {
  JsonFlowBuffer, parseFlowDocument, stringifyJsonField, jsonFieldWatchUpdate,
  canApplyAsyncDraft, decideSaveWriteback, overwriteWithRebase, overwriteFailureMessage, draftTokenFromError,
} = flowState;

const origDoc = globalThis.document;
function withTimeout(promise, ms = 2000) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('deadlock: promise did not settle')), ms); }),
  ]).finally(() => clearTimeout(timer));
}
const tick = () => new Promise((r) => setTimeout(r, 0));

function installFakeDialogDom() {
  const roots = [];
  globalThis.document = {
    body: {
      appendChild(root) { root.appended = true; roots.push(root); return root; },
    },
    createElement(tag) {
      return { tag, appended: false, removed: false, parentNode: null, remove() { this.removed = true; } };
    },
  };
  const apps = [];
  globalThis.__fakeCreateApp = (component, props) => {
    const behavior = globalThis.__nextAppBehavior || {};
    globalThis.__nextAppBehavior = null;
    const record = { props, behavior, unmounted: false, mountCalled: false, root: null };
    record.app = {
      mount(root) {
        record.mountCalled = true;
        record.root = root;
        if (behavior.mountError) throw behavior.mountError;
        if (behavior.syncFinish) props.onFinish(behavior.syncFinish);
      },
      unmount() {
        record.unmounted = true;
        if (behavior.unmountError) throw behavior.unmountError;
      },
    };
    apps.push(record);
    return record.app;
  };
  return { roots, apps };
}

test.after(() => {
  if (origDoc === undefined) delete globalThis.document; else globalThis.document = origDoc;
});

test('askChangeNote serializes concurrent calls FIFO instead of rejecting second caller', async () => {
  const { roots, apps } = installFakeDialogDom();
  try {
    let secondRejected = false;
    const p1 = askChangeNote('保存流程', 'A');
    const p2 = askChangeNote('发布流程', 'B');
    p2.catch(() => { secondRejected = true; });
    await tick();
    assert.equal(apps.length, 1, 'only one dialog mounted at a time');
    assert.equal(secondRejected, false, 'second concurrent ask must queue, not reject');
    assert.equal(apps[0].props.target, 'A');

    apps[0].props.onFinish('第一条变更说明');
    assert.equal(await withTimeout(p1), encodeURIComponent('第一条变更说明'));
    await tick();
    assert.equal(apps.length, 2);
    assert.equal(apps[0].unmounted, true);
    assert.equal(roots[0].removed, true);
    assert.equal(apps[1].props.target, 'B');

    apps[1].props.onFinish('第二条变更说明');
    assert.equal(await withTimeout(p2), encodeURIComponent('第二条变更说明'));
  } finally {
    if (origDoc === undefined) delete globalThis.document; else globalThis.document = origDoc;
  }
});

test('askChangeNote cancel and mount/append/unmount exceptions release lock and continue queue', async () => {
  const { roots, apps } = installFakeDialogDom();
  try {
    const pCancel = askChangeNote('取消测试', 'c1');
    const pAfterCancel = askChangeNote('取消后排队', 'c2');
    apps[0].props.onFinish(null);
    await assert.rejects(withTimeout(pCancel), /已取消操作/);
    await tick();
    assert.equal(apps.length, 2);
    apps[1].props.onFinish('继续操作');
    assert.equal(await withTimeout(pAfterCancel), encodeURIComponent('继续操作'));

    // mount（内部含 showModal）抛错，同时 unmount 也抛错：仍要移除 DOM 并放行后续项
    globalThis.__nextAppBehavior = { mountError: new Error('showModal boom'), unmountError: new Error('unmount boom') };
    const pBadMount = askChangeNote('坏挂载', 'bad');
    const pGoodNext = askChangeNote('好挂载', 'good');
    await assert.rejects(withTimeout(pBadMount), /showModal boom/);
    await tick();
    const badIndex = apps.length - 2;
    assert.equal(apps[badIndex].unmounted, true, 'unmount attempted even when mount threw');
    assert.equal(apps[badIndex].root.removed, true, 'DOM removed even when unmount threw');
    assert.equal(apps.at(-1).props.target, 'good');
    apps.at(-1).props.onFinish('恢复正常');
    assert.equal(await withTimeout(pGoodNext), encodeURIComponent('恢复正常'));

    // appendChild 抛错也不占住队列
    const body = globalThis.document.body;
    const origAppend = body.appendChild.bind(body);
    let appendFailed = false;
    body.appendChild = (root) => {
      if (!appendFailed) { appendFailed = true; throw new Error('append boom'); }
      return origAppend(root);
    };
    const pAppendFail = askChangeNote('append失败');
    const pAfterAppend = askChangeNote('append后');
    await assert.rejects(withTimeout(pAppendFail), /append boom/);
    await tick();
    apps.at(-1).props.onFinish('append后恢复');
    assert.equal(await withTimeout(pAfterAppend), encodeURIComponent('append后恢复'));
  } finally {
    if (origDoc === undefined) delete globalThis.document; else globalThis.document = origDoc;
  }
});

test('ChangeNoteQueue handles synchronous onFinish during open and double finish idempotently', async () => {
  let closeCalls = 0;
  const q = new ChangeNoteQueue((title, target, onFinish) => {
    onFinish('同步说明');
    onFinish('重复回调');
    return { close() { closeCalls += 1; } };
  });
  assert.equal(await withTimeout(q.ask('t')), encodeURIComponent('同步说明'));
  await tick();
  assert.equal(closeCalls, 1, 'cleanup handle closed exactly once');
});

test('JsonFlowBuffer debounces 300ms, resets localEdits, and flushNow settles without duplicate timer emit', () => {
  let seq = 0;
  const jobs = new Map();
  const timers = {
    setTimer(fn, ms) { seq += 1; jobs.set(seq, { fn, ms }); return seq; },
    clearTimer(id) { jobs.delete(id); },
  };
  const runAll = () => { const list = [...jobs.values()]; jobs.clear(); for (const j of list) j.fn(); };

  const buf = new JsonFlowBuffer(300, timers);
  const changes = [];
  const dirty = [];
  let lastError = null;
  const hooks = {
    parseOptions: () => ({ fragment: false, variables: false }),
    onChange: (v) => changes.push(v),
    onDirty: (d) => dirty.push(d),
    onError: (e) => { lastError = e; },
  };

  buf.onInput('{"steps":[{"type":"test"}]}', hooks);
  assert.equal(buf.isPending(), true);
  assert.equal(changes.length, 0, 'nothing emitted before 300ms debounce');
  assert.equal([...jobs.values()][0].ms, 300);
  assert.equal(buf.flushNow('{"steps":[{"type":"test"}]}', hooks), true, 'valid pending input flushes synchronously');
  assert.equal(changes.length, 1);
  assert.equal(jobs.size, 0, 'pending debounce timer cleared by flushNow');
  assert.equal(buf.localEdits, false);
  assert.equal(buf.isPending(), false);
  assert.equal(dirty.at(-1), false);
  runAll();
  assert.equal(changes.length, 1, 'cleared timer does not emit again');

  // lastEmitted 命中分支：复位 localEdits 并短路
  const emitted = changes[0];
  const action = buf.syncExternal(emitted, JSON.stringify(emitted, null, 2), false, emitted);
  assert.equal(action.type, 'ignore');
  assert.equal(buf.localEdits, false);

  // 防抖未结算的新输入再次到来：flushNow 成功
  const nextText = '{"steps":[{"type":"test","name":"新输入"}]}';
  buf.onInput(nextText, hooks);
  assert.equal(buf.editVersion, 2);
  assert.equal(buf.isPending(), true);
  assert.equal(buf.flushNow(nextText, hooks), true);
  assert.equal(changes.at(-1).steps[0].name, '新输入');

  // 非法 JSON：flushNow 返回 false 且保持 dirty
  buf.onInput('{"steps": [', hooks);
  assert.equal(buf.flushNow('{"steps": [', hooks), false);
  assert.ok(lastError && lastError.message);
  assert.equal(buf.localEdits, true);
  assert.equal(dirty.at(-1), true);

  // 外部不同草稿到达：本地未聚焦编辑被外部替换时 localEdits 清理
  const rep = buf.syncExternal({ steps: [], name: '外部' }, '{"steps": [', false, { steps: [], name: '外部' });
  assert.equal(rep.type, 'replace');
  assert.equal(buf.localEdits, false);

  // 本地聚焦编辑中收到不同外部草稿：保留本地输入、作废 timer
  buf.onInput('{"steps":[{"type":"test"}]}', hooks);
  const defer = buf.syncExternal({ steps: [] }, '{"steps":[{"type":"test"}]}', true, { steps: [] });
  assert.equal(defer.type, 'defer-local');
  assert.equal(buf.localEdits, true);
  assert.equal(jobs.size, 0);
});

test('parseFlowDocument validates root/steps/subflows and fragment options', () => {
  assert.equal(parseFlowDocument('null').ok, false);
  assert.equal(parseFlowDocument('[]').ok, false);
  assert.equal(parseFlowDocument('{}').ok, false);
  assert.equal(parseFlowDocument('{"steps":"bad"}').ok, false);
  assert.equal(parseFlowDocument('{"steps":[],"subflows":[]}').ok, false);
  assert.equal(parseFlowDocument('{"name":"块"}', { fragment: true }).ok, true);
  assert.equal(parseFlowDocument('{"steps":[],"custom":{"any":[1,2]}}', { variables: true }).ok, true);
});

test('JsonField helpers keep null as "null" and default only undefined to {}, watch hit clears lastEmitted', () => {
  assert.equal(stringifyJsonField(undefined), '{}');
  assert.equal(stringifyJsonField(null), 'null');
  assert.equal(JSON.parse(stringifyJsonField(null)), null);

  const emittedJson = JSON.stringify(null);
  const hit = jsonFieldWatchUpdate(null, emittedJson);
  assert.equal(hit.applyExternal, false);
  assert.equal(hit.nextLastEmittedJson, null, 'lastEmittedJson must be cleared even on hit');

  const miss = jsonFieldWatchUpdate({ a: 1 }, emittedJson);
  assert.equal(miss.applyExternal, true);
  assert.equal(miss.nextLastEmittedJson, null);
});

test('canApplyAsyncDraft blocks late A detail into B draft or edited draft; decideSaveWriteback keeps new input', () => {
  const base = { disposed: false, draftId: 2, draftKey: 5, draftRevision: 10, isDirty: false };
  const expected = { targetId: 2, draftKey: 5, draftRevision: 10 };
  assert.equal(canApplyAsyncDraft(base, expected), true);
  assert.equal(canApplyAsyncDraft({ ...base, draftId: 3 }, expected), false, 'A detail must not land in B draftId');
  assert.equal(canApplyAsyncDraft({ ...base, draftRevision: 11 }, expected), false);
  assert.equal(canApplyAsyncDraft({ ...base, isDirty: true }, expected), false);
  assert.equal(canApplyAsyncDraft({ ...base, disposed: true }, expected), false);
  assert.equal(canApplyAsyncDraft({ ...base, draftKey: 6 }, expected), false);

  const cleanSave = {
    disposed: false, startDraftId: 2, currentDraftId: 2, startKey: 5, currentKey: 5,
    startRevision: 10, currentRevision: 10, jsonDirty: false, editorPending: false,
    startEditorVersion: 3, currentEditorVersion: 3, contentChanged: false,
  };
  assert.equal(decideSaveWriteback(cleanSave), 'apply-server');
  assert.equal(decideSaveWriteback({ ...cleanSave, currentRevision: 11, contentChanged: true }), 'keep-new-input');
  assert.equal(decideSaveWriteback({ ...cleanSave, jsonDirty: true }), 'keep-new-input');
  assert.equal(decideSaveWriteback({ ...cleanSave, editorPending: true }), 'keep-new-input');
  assert.equal(decideSaveWriteback({ ...cleanSave, currentEditorVersion: 4 }), 'keep-new-input');
  assert.equal(decideSaveWriteback({ ...cleanSave, currentDraftId: 99 }), 'draft-switched');
  assert.equal(decideSaveWriteback({ ...cleanSave, currentKey: 6 }), 'draft-switched');
});

test('overwriteWithRebase writes back new draft token, shares note, retries publish without repeated PUT', async () => {
  const state = { id: 7, draftDefinition: { name: 'A', steps: [] }, draftAtToken: 'token-old', rebased: false };
  const putCalls = [];
  const publishCalls = [];
  const tokensSeen = [];
  let failPublish = true;

  const io = {
    put: async (url, body, note) => {
      putCalls.push({ url, body, note });
      return { name: 'A', draft: { saved_at: 'token-new' } };
    },
    publish: async (url, note, targetName) => {
      publishCalls.push({ url, note, targetName });
      if (failPublish) throw new Error('发布校验暂失败');
      return { message: '发布成功' };
    },
    onToken: (token) => tokensSeen.push(token),
  };

  const note = encodeURIComponent('对比后覆盖发布');
  await assert.rejects(overwriteWithRebase(state, note, io), /发布校验暂失败/);
  assert.equal(state.rebased, true);
  assert.equal(state.draftAtToken, 'token-new');
  assert.deepEqual(tokensSeen, ['token-new']);
  assert.equal(putCalls.length, 1);
  assert.equal(putCalls[0].body.expected_draft_at, 'token-old');
  assert.equal(putCalls[0].note, note);
  assert.match(publishCalls[0].url, /expected_draft_at=token-new/);
  assert.equal(publishCalls[0].note, note);
  assert.equal(overwriteFailureMessage(state.rebased, new Error('发布校验暂失败')), '草稿基线已更新，发布未完成（发布校验暂失败）');
  assert.equal(overwriteFailureMessage(true, new Error('已取消操作，未提交变更')).includes('草稿基线已更新，发布未完成'), true);
  assert.equal(overwriteFailureMessage(false, new Error('PUT 失败')), 'PUT 失败');

  // 原地重试：不再 PUT，直接拿已更新的 token 发布
  failPublish = false;
  const result = await overwriteWithRebase(state, note, io);
  assert.equal(result.message, '发布成功');
  assert.equal(putCalls.length, 1, 'successful PUT is not repeated on retry');
  assert.equal(publishCalls.length, 2);
  assert.match(publishCalls[1].url, /expected_draft_at=token-new/);
  assert.equal(publishCalls[1].note, note);

  assert.equal(draftTokenFromError({ detail: { draft: { saved_at: 'stamp-409' } } }), 'stamp-409');
  assert.equal(draftTokenFromError({ detail: '草稿已变化' }), '');
});

test('changeAction still maps script and firmware write endpoints', () => {
  assert.equal(changeAction('PUT', '/api/scripts/3'), '保存流程');
  assert.equal(changeAction('POST', '/api/firmware/upload?version=1'), '上传固件');
  assert.equal(changeAction('POST', '/api/firmware'), '登记固件');
});
"""
    script = script.replace("__CHANGE_NOTE_MOD__", json.dumps((FRONTEND_LIB / "changeNote.ts").as_uri()))
    script = script.replace("__CHANGE_NOTE_QUEUE_MOD__", json.dumps((FRONTEND_LIB / "changeNoteQueue.ts").as_uri()))
    script = script.replace("__FLOW_STATE_MOD__", json.dumps((FRONTEND_LIB / "flowChangeState.ts").as_uri()))
    run_node_tests(tmp_path, "frontend-change-flow-regressions.test.mjs", script)
