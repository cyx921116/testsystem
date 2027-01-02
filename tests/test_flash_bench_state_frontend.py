from __future__ import annotations

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "src/testsystem/frontend/src/lib/flashBenchState.ts"


def test_flash_bench_pure_state_and_race_logic_in_node(tmp_path: Path) -> None:
    script_path = tmp_path / "flash-bench-state.test.mjs"
    script_path.write_text(
        f"""
import test from 'node:test';
import assert from 'node:assert/strict';
import {{
  SerialSaveQueue,
  SingleFlightPoller,
  chooseInitialBenchRows,
  findJobById,
  mergeBenchRowsOnConflict,
  missingBoundJobIds,
  normalizeJobIds,
  rowFromStored,
  serializeBenchRows,
  shouldClearSnOnJobOk,
}} from {__import__('json').dumps(MODULE.as_uri())};

const spec = {{
  known: (b) => ['flashmagic', 'esptool', 'simulator'].includes(b),
  primaryKey: (b) => b === 'flashmagic' ? 'serialport' : b === 'esptool' ? 'port' : '',
  defaultParam: (b) => b === 'flashmagic' ? 'COM1' : '',
  legacyProfile: (name) => name === 'legacy-port' ? {{ backend: 'esptool', config: {{ port: 'COM8', baudrate: 921600 }} }} : undefined,
}};

function deferred() {{
  let resolve, reject;
  const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
  return {{ promise, resolve, reject }};
}}

test('normalizeJobIds keeps positive integer ids aligned and rejects bad data', () => {{
  assert.deepEqual(normalizeJobIds([12, null, -1, 1.5, '9', 0], 6), [12, null, null, null, null, null]);
  assert.deepEqual(normalizeJobIds('bad', 2), [null, null]);
}});

test('rowFromStored normalizes config and legacy profile without losing explicit params', () => {{
  const row = rowFromStored({{
    uid: 'row-stable-1', backend: 'esptool', param: '', sn: 'S1',
    config: {{ port: 'COM6', baudrate: 460800 }}, options: {{ verify: false }},
  }}, spec);
  assert.equal(row.uid, 'row-stable-1');
  assert.equal(row.param, 'COM6');
  assert.equal(row.config.port, undefined);
  assert.equal(row.config.baudrate, 460800);
  assert.equal(row.options.verify, false);

  const legacy = rowFromStored({{ profile: 'legacy-port', firmware: 'fw1' }}, spec);
  assert.equal(legacy.backend, 'esptool');
  assert.equal(legacy.param, 'COM8');
  assert.equal(legacy.config.baudrate, 921600);
  assert.ok(legacy.uid);

  const unknown = rowFromStored({{ backend: 'removed_backend', config: 'bad', options: [] }}, spec);
  assert.equal(unknown.backend, 'flashmagic');
  assert.deepEqual(unknown.config, {{}});
  const serialized = serializeBenchRows([row]);
  serialized[0].config.baudrate = 9600;
  assert.equal(row.config.baudrate, 460800);
}});

test('missingBoundJobIds detects tasks outside top-30 history or between list snapshots', () => {{
  const history = Array.from({{ length: 30 }}, (_, i) => ({{ id: 100 - i }}));
  const active = [{{ id: 50 }}];
  assert.deepEqual(missingBoundJobIds([12, 50, 12, null, 100], active, history), [12]);
  const job = {{ id: 12, status: 'OK' }};
  assert.equal(findJobById(12, active, {{ 12: job }}, history)?.status, 'OK');
}});

test('shouldClearSnOnJobOk never erases a newly scanned SN', () => {{
  assert.equal(shouldClearSnOnJobOk('NEXT-002', 'SN-001', 'SN-001'), false);
  assert.equal(shouldClearSnOnJobOk(' SN-001 ', 'SN-001', 'SN-001'), true);
  assert.equal(shouldClearSnOnJobOk('', 'AUTO-000009', ''), true);
}});

test('chooseInitialBenchRows prefers own dirty cache across reload but respects other clients', () => {{
  const local = {{ rows: [{{ uid: 'a' }}], rowJobIds: [7], baseRevision: 5, dirty: true, clientId: 'c1' }};
  const remoteBase = {{ rows: [{{ uid: 'r' }}], row_job_ids: [null], revision: 5, client_id: 'c1', exists: true }};
  assert.equal(chooseInitialBenchRows(local, remoteBase).source, 'local');

  const ownInflight = {{ ...remoteBase, revision: 6, rows: [{{ uid: 'older' }}] }};
  assert.equal(chooseInitialBenchRows(local, ownInflight).source, 'local');

  const otherWriter = {{ ...ownInflight, client_id: 'c2' }};
  assert.equal(chooseInitialBenchRows(local, otherWriter).source, 'server');
  assert.equal(chooseInitialBenchRows({{ ...local, dirty: false }}, remoteBase).source, 'server');
  assert.deepEqual(chooseInitialBenchRows(null, {{ ...remoteBase, rows: [], exists: true }}).rows, []);
}});

test('mergeBenchRowsOnConflict keeps additions from both sides and aligns job ids', () => {{
  const localRows = [{{ uid: 'A' }}, {{ uid: 'B' }}];
  const remoteRows = [{{ uid: 'B' }}, {{ uid: 'C' }}];
  const merged = mergeBenchRowsOnConflict(localRows, [11, null], remoteRows, [99, 33]);
  assert.deepEqual(merged.rows.map((r) => r.uid), ['A', 'B', 'C']);
  assert.deepEqual(merged.rowJobIds, [11, null, 33]);
}});

test('SerialSaveQueue serializes writes and continues after failures', async () => {{
  let current = 'one';
  const seen = [];
  let active = 0;
  let maxActive = 0;
  const errors = [];
  const queue = new SerialSaveQueue(async () => {{
    active += 1;
    maxActive = Math.max(maxActive, active);
    seen.push(current);
    await new Promise((r) => setTimeout(r, 10));
    active -= 1;
  }}, (err) => errors.push(String(err)));

  const p1 = queue.enqueue();
  current = 'three';
  queue.enqueue();
  queue.enqueue();
  await Promise.all([p1, queue.whenIdle()]);
  assert.equal(maxActive, 1);
  assert.deepEqual(seen, ['three', 'three', 'three']);

  const failing = new SerialSaveQueue(async () => {{ throw new Error('offline'); }}, (e) => errors.push(e.message));
  failing.enqueue();
  await failing.whenIdle();
  assert.deepEqual(errors, ['offline']);
}});

test('SingleFlightPoller coalesces overlapping triggers and stops cleanly', async () => {{
  const gates = [];
  let concurrent = 0;
  let maxConcurrent = 0;
  const timers = new Map();
  let timerId = 0;
  const poller = new SingleFlightPoller(async () => {{
    concurrent += 1;
    maxConcurrent = Math.max(maxConcurrent, concurrent);
    const gate = deferred();
    gates.push(gate);
    await gate.promise;
    concurrent -= 1;
  }}, () => 700, {{
    setTimer: (fn, delay) => {{ timerId += 1; timers.set(timerId, {{ fn, delay }}); return timerId; }},
    clearTimer: (id) => timers.delete(id),
  }});

  poller.start();
  await Promise.resolve();
  poller.trigger();
  poller.trigger();
  assert.equal(gates.length, 1, 'single flight');
  assert.equal(timers.size, 0);

  gates[0].resolve();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(gates.length, 2, 'coalesced rerun');
  assert.equal(maxConcurrent, 1);
  gates[1].resolve();
  await poller.whenIdle();
  assert.equal(timers.size, 1, 'one timer');
  assert.equal([...timers.values()][0].delay, 700);

  // 定时器触发新一轮后在途中 stop：结束后不得再排任何定时器
  const [[firstTimerId, firstTimer]] = timers;
  timers.delete(firstTimerId);
  firstTimer.fn();
  await Promise.resolve();
  assert.equal(gates.length, 3);
  poller.stop();
  gates[2].resolve();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(timers.size, 0, 'no timer after stop');
}});

test('SingleFlightPoller stops on auth errors via onError=false', async () => {{
  const timers = new Map();
  let runs = 0;
  const poller = new SingleFlightPoller(async () => {{
    runs += 1;
    throw Object.assign(new Error('forbidden'), {{ status: 403 }});
  }}, () => 700, {{
    setTimer: (fn, delay) => {{ timers.set(1, {{ fn, delay }}); return 1; }},
    clearTimer: () => timers.clear(),
    onError: () => false,
  }});
  poller.start();
  await poller.trigger();
  assert.equal(runs, 1);
  assert.equal(timers.size, 0);
}});
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", "--test", str(script_path)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, f"Node 烧录台状态测试失败：\n{proc.stdout}\n{proc.stderr}"


def test_flash_page_wiring_guards_against_regressions() -> None:
    text = (ROOT / "src/testsystem/frontend/src/pages/FlashPage.vue").read_text(encoding="utf-8")
    assert ":key=\"row.uid\"" in text
    assert "SingleFlightPoller" in text
    assert "missingBoundJobIds" in text
    assert "`/api/flash-jobs/${id}`" in text
    assert 'class="station-body bench-fieldset" :disabled="!benchReady"' in text
    assert "rowJobIds.value[index] = null" not in text
    assert "rowJobIds.value = [null]" not in text
    assert 'if (job.status === "QUEUED") return job.message ||' in text

    # 烧录结束提示音：成功/失败跃迁处必须接到声音库（顶栏喇叭开关统一控制），取消不响
    assert 'import { playFail, playPass } from "../lib/sound";' in text
    assert 'if (finishedSound === "fail") playFail();' in text
    assert 'else if (finishedSound === "pass") playPass();' in text

    start = text.index("function applySerialPorts(")
    end = text.index("let portSyncSeq", start)
    serial_fn = text[start:end]
    assert "row.param" not in serial_fn, "串口轮询不得清空工位已选串口"
    assert "paramForm" not in serial_fn, "串口轮询不得清空参数弹窗编辑值"
