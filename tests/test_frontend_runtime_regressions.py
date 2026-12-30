from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "src/testsystem/frontend/src"


def _run_node_tests(tmp_path: Path, name: str, source: str, loader: bool = False) -> None:
    script_path = tmp_path / f"{name}.test.mjs"
    script_path.write_text(source, encoding="utf-8")
    command = ["node"]
    if loader:
        loader_path = tmp_path / f"{name}-loader.mjs"
        loader_path.write_text(
            """
export async function resolve(specifier, context, nextResolve) {
  if (specifier.endsWith(".vue")) {
    return { url: "data:text/javascript,export default {}", shortCircuit: true };
  }
  if (specifier === "../lib/api" || specifier === "./api" || specifier.endsWith("/lib/api")) {
    return { url: "data:text/javascript," + encodeURIComponent(
      "export class ApiError extends Error { constructor(message, status) { super(message); this.status = status; } }\\n" +
      "globalThis.__MockApiError = ApiError;\\n" +
      "export const api = (...args) => globalThis.__mockApi(...args);\\n" +
      "export const apiUpload = (...args) => globalThis.__mockApiUpload(...args);\\n" +
      "export const apiDownload = (...args) => globalThis.__mockApiDownload(...args);\\n"
    ), shortCircuit: true };
  }
  if (specifier === "../router") {
    return { url: "data:text/javascript,export const router = globalThis.__mockRouter", shortCircuit: true };
  }
  if (specifier === "./data") {
    return {
      url: "data:text/javascript,export const data = globalThis.__mockData; export const loadMasterData = () => Promise.resolve()",
      shortCircuit: true,
    };
  }
  if (specifier === "./toast") {
    return {
      url: "data:text/javascript,export const toast = (...args) => globalThis.__mockToast(...args)",
      shortCircuit: true,
    };
  }
  try {
    return await nextResolve(specifier, context);
  } catch (error) {
    if ((specifier.startsWith("./") || specifier.startsWith("../")) && !specifier.endsWith(".ts")) {
      return nextResolve(`${specifier}.ts`, context);
    }
    throw error;
  }
}
""",
            encoding="utf-8",
        )
        command += ["--import", f"data:text/javascript,import{{register}}from'node:module';register({json.dumps(loader_path.as_uri())});"]
    command += ["--test", str(script_path)]
    proc = subprocess.run(
        command,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=40,
    )
    assert proc.returncode == 0, f"Node 回归测试失败（{name}）：\n{proc.stdout}\n{proc.stderr}"


def test_continuous_jog_segments_and_latest_request_gate(tmp_path: Path) -> None:
    _run_node_tests(
        tmp_path,
        "manual-jog-policy",
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';
import {{ continuousJogSegment, addJogDistance }} from {json.dumps((FRONTEND / 'lib/manualJogPolicy.ts').as_uri())};
import {{ LatestRequestGate }} from {json.dumps((FRONTEND / 'lib/requestGate.ts').as_uri())};

test('continuous jog segments never exceed exactly 30 mm across feeds and floating remainders', () => {{
  for (const feed of [100, 250, 600, 1000, 1750, 3000, 0, NaN]) {{
    let sent = 0;
    const steps = [];
    while (sent < 30) {{
      const step = continuousJogSegment(feed, sent);
      assert.ok(step > 0);
      sent = addJogDistance(sent, step);
      assert.ok(sent <= 30, `overshoot: ${{sent}}`);
      steps.push(step);
    }}
    assert.equal(sent, 30);
    assert.equal(continuousJogSegment(feed, sent), 0);
    assert.ok(steps.length >= 2);
  }}
}});

test('LatestRequestGate rejects superseded and closed requests', () => {{
  const gate = new LatestRequestGate();
  const first = gate.next();
  const second = gate.next();
  assert.equal(gate.isCurrent(first), false);
  assert.equal(gate.isCurrent(second), true);
  gate.invalidate();
  assert.equal(gate.isCurrent(second), false);
  gate.close();
  assert.equal(gate.isCurrent(gate.next()), false);
}});
""",
    )


def test_flash_bench_retains_active_bindings_and_isolates_clients(tmp_path: Path) -> None:
    _run_node_tests(
        tmp_path,
        "flash-bench-runtime",
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';
import {{
  chooseInitialBenchRows,
  retainActiveBindings,
}} from {json.dumps((FRONTEND / 'lib/flashBenchState.ts').as_uri())};

test('dirty cache from another tab/client never overwrites newer server rows', () => {{
  const local = {{ rows: [{{ uid: 'old-tab' }}], rowJobIds: [7], baseRevision: 12, dirty: true, clientId: 'tab-a' }};
  const remote = {{ rows: [{{ uid: 'other-tab' }}], row_job_ids: [8], revision: 13, client_id: 'tab-b', exists: true }};
  assert.equal(chooseInitialBenchRows(local, remote).source, 'server');
  const otherWriterBehind = {{ ...local, baseRevision: 10 }};
  const remoteAt12 = {{ ...remote, revision: 12 }};
  assert.equal(chooseInitialBenchRows(otherWriterBehind, remoteAt12).source, 'server');
}});

test('clear history retains QUEUED/RUNNING bindings and prunes only finished boundJobs', () => {{
  const ids = [11, 22, 33, 44, null];
  const bound = {{
    11: {{ id: 11, status: 'RUNNING' }},
    22: {{ id: 22, status: 'OK' }},
    33: {{ id: 33, status: 'QUEUED' }},
    44: {{ id: 44, status: 'FAIL' }},
    55: {{ id: 55, status: 'OK' }},
  }};
  const active = [{{ id: 11, status: 'RUNNING' }}, {{ id: 33, status: 'QUEUED' }}];
  const result = retainActiveBindings(ids, bound, active);
  assert.deepEqual(result.rowJobIds, [11, null, 33, null, null]);
  assert.deepEqual(result.removeJobIds.sort(), [22, 44, 55]);
}});
""",
    )


def test_polling_loop_pause_clears_timer_and_resets_busy_for_stale_ticket(tmp_path: Path) -> None:
    _run_node_tests(
        tmp_path,
        "polling-loop",
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';
import {{ PollingLoop }} from {json.dumps((FRONTEND / 'hub/composables/usePolling.ts').as_uri())};

function deferred() {{
  let resolve, reject;
  const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
  return {{ promise, resolve, reject }};
}}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

test('kick clears timers, avoids overlap, and in-flight finally resets busy/loading on pause/stop', async () => {{
  const timers = new Map();
  let timerId = 0;
  const gates = [];
  let active = 0;
  let maxActive = 0;
  let paused = false;
  let hidden = false;
  const states = [];
  const values = [];
  const loop = new PollingLoop(async () => {{
    active += 1;
    maxActive = Math.max(maxActive, active);
    const gate = deferred();
    gates.push(gate);
    try {{ return await gate.promise; }} finally {{ active -= 1; }}
  }}, 1000, {{
    onResult: (value) => values.push(value),
    onState: (state) => states.push({{ ...state }}),
    isPaused: () => paused,
    isHidden: () => hidden,
    setTimer: (fn, delay) => {{ timerId += 1; timers.set(timerId, {{ fn, delay }}); return timerId; }},
    clearTimer: (id) => timers.delete(id),
  }});

  loop.kick();
  loop.kick();
  assert.equal(gates.length, 1);
  assert.equal(timers.size, 0);
  gates[0].resolve('first');
  await flush();
  assert.equal(gates.length, 2, 'coalesced rerun runs once after old request');
  assert.equal(maxActive, 1);

  paused = true;
  loop.kick();
  gates[1].resolve('stale');
  await flush();
  assert.equal(states.at(-1).busy, false, 'old ticket finally resets busy while paused');
  assert.equal(states.at(-1).loading, false);
  assert.equal(timers.size, 0, 'paused loop does not schedule timer');
  assert.deepEqual(values, [], 'invalidated responses do not overwrite data');

  paused = false;
  loop.kick();
  assert.equal(gates.length, 3);
  gates[2].resolve('fresh');
  await flush();
  assert.deepEqual(values, ['fresh']);
  assert.equal(timers.size, 1);

  const [[id, timer]] = timers;
  timers.delete(id);
  hidden = true;
  timer.fn();
  await flush();
  assert.equal(gates.length, 3, 'timer callback rechecks document.hidden');
  assert.equal(timers.size, 0);

  hidden = false;
  loop.kick();
  loop.stop();
  gates[3].resolve('after-stop');
  await flush();
  assert.equal(states.at(-1).busy, false);
  assert.equal(timers.size, 0);
}});
""",
    )


def test_carvera_stores_real_functions_discard_stale_results(tmp_path: Path) -> None:
    _run_node_tests(
        tmp_path,
        "carvera-stores",
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';

globalThis.__mockToast = () => {{}};
globalThis.__mockRouter = {{ afterEach: () => {{}} }};
globalThis.__mockData = {{ master: {{ products: [] }}, firmware: [], scripts: [] }};
const intervals = new Map();
let intervalId = 0;
globalThis.window = {{
  addEventListener: () => {{}},
  removeEventListener: () => {{}},
  setInterval: (fn, ms) => {{ intervalId += 1; intervals.set(intervalId, {{ fn, ms }}); return intervalId; }},
  clearInterval: (id) => intervals.delete(id),
}};
const local = new Map();
globalThis.localStorage = {{
  getItem: (key) => local.get(key) ?? null,
  setItem: (key, value) => local.set(key, String(value)),
}};
const beacons = [];
Object.defineProperty(globalThis, 'navigator', {{
  configurable: true,
  value: {{ sendBeacon: (url) => {{ beacons.push(url); return true; }} }},
}});
globalThis.fetch = async () => ({{ ok: true }});

function deferred() {{
  let resolve, reject;
  const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
  return {{ promise, resolve, reject }};
}}
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

test('carveraFiles drops out-of-order responses and preserves dir/file filtering', async () => {{
  const pending = [];
  globalThis.__mockApi = (url) => {{
    const gate = deferred();
    pending.push({{ url, gate }});
    return gate.promise;
  }};
  const store = await import({json.dumps((FRONTEND / 'stores/carveraFiles.ts').as_uri())});
  const slow = store.loadCarveraFileOptions('file', '/sd/gcodes/old.nc');
  const fast = store.loadCarveraFileOptions('dir', '/sd/new');
  pending[1].gate.resolve({{ entries: [{{ name: 'sub', path: '/sd/new/sub', directory: true }}, {{ name: 'a.nc', path: '/sd/new/a.nc', directory: false }}] }});
  await fast;
  pending[0].gate.resolve({{ entries: [{{ name: 'stale.nc', path: '/sd/gcodes/stale.nc', directory: false }}] }});
  await slow;
  assert.deepEqual(store.carveraFiles.entries.map((entry) => entry.name), ['sub']);
}});

test('carveraConnection invalidates stale connect/state, and release disconnects after failed connect', async () => {{
  const connectGate = deferred();
  const stateGate = deferred();
  const calls = [];
  let mode = 'connect';
  globalThis.__mockApi = (url, options = {{}}) => {{
    calls.push([url, options.method || 'GET']);
    if (url.endsWith('/connect') && mode === 'connect') return connectGate.promise;
    if (url.endsWith('/connect')) return Promise.resolve({{ message: 'ok', connection: {{ connected: true, transport: 'simulator' }} }});
    if (url.endsWith('/state')) return stateGate.promise;
    if (url.endsWith('/disconnect')) return Promise.resolve({{ message: 'ok', connection: {{ connected: false }} }});
    if (url.endsWith('/refresh')) return Promise.resolve({{ connected: true }});
    return Promise.resolve({{ entries: [], driver_available: true, ports: [] }});
  }};
  const store = await import({json.dumps((FRONTEND / 'stores/carveraConnection.ts').as_uri())});

  const pendingConnect = store.connectSimulator();
  store.release();
  assert.equal(beacons.at(-1), '/api/manual/carvera/disconnect');
  connectGate.resolve({{ message: 'ok', connection: {{ connected: true, transport: 'simulator' }}, status: {{ state: 'Idle' }} }});
  assert.equal(await pendingConnect, false, 'connect response after release is discarded and compensated');
  assert.equal(store.connected.value, false);
  await tick();
  assert.ok(calls.filter(([url]) => url.endsWith('/disconnect')).length >= 1, 'late connect triggers backend disconnect compensation');

  mode = 'other';
  assert.equal(await store.connectSimulator(), true);
  const refresh = store.refreshState();
  await store.disconnect();
  stateGate.resolve({{ connected: true, status: {{ model: 'STALE-MACHINE' }} }});
  await refresh;
  assert.equal(store.connected.value, false);
  assert.equal(store.status.value, null, 'pre-disconnect state response cannot repopulate cleared fields');

  mode = 'fail';
  globalThis.__mockApi = (url) => url.endsWith('/connect')
    ? Promise.reject(new Error('network down'))
    : Promise.resolve({{ message: 'ok', connection: {{ connected: false }} }});
  assert.equal(await store.connectSimulator(), false);
  assert.equal(store.connecting.value, false);
  const before = beacons.length;
  store.release();
  assert.equal(beacons.length, before + 1, 'attempted connection still sends disconnect beacon after network failure');
}});
""",
        loader=True,
    )


def test_storage_security_errors_do_not_break_module_load_and_update_abort_works(tmp_path: Path) -> None:
    _run_node_tests(
        tmp_path,
        "storage-update",
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';

globalThis.__mockApi = () => Promise.reject(new Error('offline'));
Object.defineProperty(globalThis, 'sessionStorage', {{ get() {{ throw new DOMException('denied', 'SecurityError'); }} }});
Object.defineProperty(globalThis, 'localStorage', {{ get() {{ throw new DOMException('denied', 'SecurityError'); }} }});

test('session and sound tolerate SecurityError on storage getters and writes', async () => {{
  const session = await import({json.dumps((FRONTEND / 'stores/session.ts').as_uri())});
  const sound = await import({json.dumps((FRONTEND / 'lib/sound.ts').as_uri())});
  assert.equal(session.session.defaultPassword, false);
  assert.equal(sound.sound.enabled, true);
  sound.setSoundEnabled(false);
  assert.equal(sound.sound.enabled, false);
  session.markPasswordChanged();
  assert.equal(session.session.defaultPassword, false);
}});

test('waitForUpdatedService checks abort before fetching and honors canReload', async () => {{
  globalThis.window = {{
    setTimeout: (fn) => setTimeout(fn, 1),
    clearTimeout: (id) => clearTimeout(id),
    location: {{ href: 'keep-me' }},
  }};
  let fetches = 0;
  globalThis.fetch = async () => {{ fetches += 1; return {{ ok: true, json: async () => ({{ version: '2.0.0' }}) }}; }};
  const {{ waitForUpdatedService }} = await import({json.dumps((FRONTEND / 'lib/update.ts').as_uri())});
  const aborted = new AbortController();
  aborted.abort();
  await waitForUpdatedService({{ target: '2.0.0', note: () => {{}}, lastInstall: async () => null, signal: aborted.signal }});
  assert.equal(fetches, 0);

  const notes = [];
  await waitForUpdatedService({{
    target: '2.0.0',
    note: (text) => notes.push(text),
    lastInstall: async () => null,
    canReload: () => false,
  }});
  assert.equal(globalThis.window.location.href, 'keep-me');
  assert.ok(notes.some((text) => text.includes('手动刷新')));
}});
""",
        loader=True,
    )


def test_health_role_retry_backoff_recovers_role(tmp_path: Path) -> None:
    _run_node_tests(
        tmp_path,
        "health-role",
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';
import {{ startHealthRoleSync }} from {json.dumps((FRONTEND / 'lib/healthRoleSync.ts').as_uri())};

test('failed health probes retry on backoff timers until role is applied once', async () => {{
  const timers = new Map();
  let id = 0;
  let attempts = 0;
  const roles = [];
  const stop = startHealthRoleSync(async () => {{
    attempts += 1;
    if (attempts < 3) throw new Error('restarting');
    return {{ role: 'cloud', version: '1.0' }};
  }}, (health) => roles.push(health.role), {{
    initialDelayMs: 10,
    maxDelayMs: 40,
    setTimer: (fn, delay) => {{ id += 1; timers.set(id, {{ fn, delay }}); return id; }},
    clearTimer: (handle) => timers.delete(handle),
  }});
  assert.equal(timers.size, 1);
  const runTimer = async () => {{
    const [key, entry] = timers.entries().next().value;
    timers.delete(key);
    entry.fn();
    await new Promise((resolve) => setTimeout(resolve, 5));
  }};
  await runTimer();
  assert.deepEqual([...timers.values()][0].delay, 20);
  await runTimer();
  assert.deepEqual([...timers.values()][0].delay, 40);
  await runTimer();
  assert.deepEqual(roles, ['cloud']);
  assert.equal(timers.size, 0);
  stop();
}});
""",
    )


def test_runtime_regressions_are_wired_into_components_and_stores() -> None:
    manual_jog = (FRONTEND / "components/ManualJogPanel.vue").read_text(encoding="utf-8")
    interaction = (FRONTEND / "components/InteractionModal.vue").read_text(encoding="utf-8")
    aging = (FRONTEND / "pages/AgingPage.vue").read_text(encoding="utf-8")
    connection = (FRONTEND / "stores/carveraConnection.ts").read_text(encoding="utf-8")
    flash_bench = (FRONTEND / "stores/flashBench.ts").read_text(encoding="utf-8")
    manual = (FRONTEND / "pages/ManualPage.vue").read_text(encoding="utf-8")
    upload = (FRONTEND / "components/DeviceFileManager.vue").read_text(encoding="utf-8")
    hub_main = (FRONTEND / "hub/main.ts").read_text(encoding="utf-8")

    assert 'isHold ? holdBusy.value : busy.value' in manual_jog
    footer_start = interaction.index('<template v-if="isManualJog">')
    manual_jog_footer = interaction[footer_start:interaction.index("</template>", footer_start)]
    abort_start = manual_jog_footer.index("@click=\"submit('abort')\"")
    abort_tag_start = manual_jog_footer.rindex("<button", 0, abort_start)
    assert "jogBusy" not in manual_jog_footer[abort_tag_start:abort_start]
    assert "submitting || jogBusy" in manual_jog_footer
    assert "apiDownload" in aging and "detailSeq" in aging
    assert "sessionStorage" in flash_bench and "window.localStorage" not in flash_bench
    assert "continuousJogSegment(" in manual and "previewGate" in manual
    assert "MAX_UPLOAD_BYTES = 64 * 1024 * 1024" in upload and "{ signal: controller.signal }" in upload
    assert "sessionEpoch" in connection and "connecting.value = false" in connection
    assert "startHealthRoleSync" in hub_main and "setRole(" in hub_main and "hubMode.cloud" in hub_main
