import { reactive, watch } from "vue";
import { ApiError, api } from "../lib/api";
import { BACKEND_FIELDS, PRIMARY_FIELDS, backendDefaults } from "../lib/flashBackends";
import type { FlashJob } from "../lib/types";
import {
  SerialSaveQueue,
  chooseInitialBenchRows,
  mergeBenchRowsOnConflict,
  newRowUid,
  normalizeJobIds,
  rowFromStored,
  serializeBenchRows,
  type BenchBackendSpec,
  type BenchSnapshotState,
  type FlashBenchRowData,
  type LocalBenchMemory,
} from "../lib/flashBenchState";
import { data } from "./data";

export type JobRow = FlashBenchRowData;

const BENCH_STATE_API = "/api/flash-bench";
const ROWS_MEMORY_KEY = "pilot.flash.rows";
const JOBS_MEMORY_KEY = "pilot.flash.rowJobIds";
const META_MEMORY_KEY = "pilot.flash.bench.meta.v2";

export const flashBench = reactive({
  rows: [] as JobRow[],
  rowJobIds: [] as (number | null)[],
  boundJobs: {} as Record<string, FlashJob>,
  loaded: false,
  syncEnabled: false,
  revision: 0,
  clientId: "",
  saveError: "",
  serverLoadError: "",
});

export const benchJobStatus = new Map<number, string>();
export const benchSubmittedSn = new Map<number, string>();
export const benchFreshJobIds = new Set<number>();

let loadPromise: Promise<void> | null = null;
let saveTimer: number | null = null;
let lastAcknowledgedSignature = "";
let metaState: { baseRevision: number; dirty: boolean; clientId: string } = {
  baseRevision: 0,
  dirty: false,
  clientId: "",
};

function defaultParamFor(backend: string): string {
  const primary = PRIMARY_FIELDS[backend];
  if (!primary?.key) return "";
  const value = backendDefaults(backend)[primary.key];
  return value == null ? "" : String(value);
}

export function createEmptyBenchRow(backend = "flashmagic"): JobRow {
  return {
    uid: newRowUid(),
    backend,
    param: defaultParamFor(backend),
    product: "",
    firmware: "",
    sn: "",
    target: "",
    config: {},
    options: {},
  };
}

const backendSpec: BenchBackendSpec = {
  known: (backend) => Boolean(backend && BACKEND_FIELDS[backend]),
  primaryKey: (backend) => PRIMARY_FIELDS[backend]?.key || "",
  defaultParam: defaultParamFor,
  legacyProfile: (name) => data.flashProfiles?.profiles.find((entry) => entry.name === name),
};

function storage(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function readJson(key: string): any {
  try {
    const raw = storage()?.getItem(key);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function writeJson(key: string, value: unknown): void {
  try {
    storage()?.setItem(key, JSON.stringify(value));
  } catch {
    // sessionStorage 被禁用或已满时，服务端保存仍照常工作
  }
}

let fallbackClientId = "";

function clientId(): string {
  try {
    const existing = storage()?.getItem("pilot.flash.clientId");
    if (existing) return existing;
  } catch {
    // 存储被禁用时退回当前模块实例内唯一 ID
  }
  if (fallbackClientId) return fallbackClientId;
  const created = newRowUid();
  fallbackClientId = created;
  try {
    storage()?.setItem("pilot.flash.clientId", created);
  } catch {
    // 忽略
  }
  return created;
}

function stateSignature(): string {
  return JSON.stringify([serializeBenchRows(flashBench.rows), flashBench.rowJobIds.map((id) => id ?? null)]);
}

function currentBoundJobIds(): (number | null)[] {
  return flashBench.rowJobIds.map((id) => (typeof id === "number" && id > 0 ? id : null));
}

function writeLocalMemory(dirty: boolean): void {
  const boundIds = new Set(currentBoundJobIds().map(String));
  const boundJobs: Record<string, FlashJob> = {};
  Object.values(flashBench.boundJobs).forEach((job) => {
    if (boundIds.has(String(job.id))) boundJobs[String(job.id)] = job;
  });
  const rows = serializeBenchRows(flashBench.rows);
  writeJson(ROWS_MEMORY_KEY, rows);
  writeJson(JOBS_MEMORY_KEY, currentBoundJobIds());
  const meta = {
    version: 2,
    baseRevision: flashBench.revision,
    dirty,
    clientId: flashBench.clientId,
    boundJobs,
  };
  metaState = { baseRevision: flashBench.revision, dirty, clientId: flashBench.clientId };
  writeJson(META_MEMORY_KEY, meta);
}

function loadLocalMemory(): LocalBenchMemory | null {
  const parsedRows = readJson(ROWS_MEMORY_KEY);
  if (!Array.isArray(parsedRows) || !parsedRows.length) return null;
  const rows = parsedRows.map((row) => rowFromStored(row, backendSpec));
  const parsedIds = readJson(JOBS_MEMORY_KEY);
  const meta = readJson(META_MEMORY_KEY);
  const validMeta = meta && typeof meta === "object" ? meta : {};
  const baseRevision = typeof validMeta.baseRevision === "number" && validMeta.baseRevision >= 0
    ? validMeta.baseRevision
    : 0;
  const cachedJobs = validMeta.boundJobs && typeof validMeta.boundJobs === "object" ? validMeta.boundJobs : {};
  return {
    rows,
    rowJobIds: normalizeJobIds(parsedIds, rows.length),
    boundJobs: cachedJobs,
    baseRevision,
    dirty: Boolean(validMeta.dirty),
    clientId: String(validMeta.clientId || flashBench.clientId || fallbackClientId || ""),
  };
}

function parseRemoteState(raw: any): BenchSnapshotState {
  const exists = typeof raw?.exists === "boolean" ? raw.exists : Array.isArray(raw?.rows) && (raw.rows.length > 0 || Boolean(raw?.revision));
  return {
    rows: Array.isArray(raw?.rows) ? raw.rows : [],
    row_job_ids: raw?.row_job_ids,
    revision: typeof raw?.revision === "number" && raw.revision >= 0 ? raw.revision : 0,
    client_id: String(raw?.client_id || ""),
    exists,
    updated_at: raw?.updated_at,
  };
}

function applyRowsAndIds(rowsInput: any[], rawIds: unknown): void {
  const normalized = rowsInput.length
    ? rowsInput.map((row) => rowFromStored(row, backendSpec))
    : [createEmptyBenchRow()];
  flashBench.rows.splice(0, flashBench.rows.length, ...normalized);
  const ids = normalizeJobIds(rawIds, normalized.length);
  flashBench.rowJobIds.splice(0, flashBench.rowJobIds.length, ...ids);
  pruneBoundJobCache();
}

function pruneBoundJobCache(): void {
  const keep = new Set(flashBench.rowJobIds.filter((id): id is number => id != null).map(String));
  Object.keys(flashBench.boundJobs).forEach((key) => {
    if (!keep.has(key)) delete flashBench.boundJobs[key];
  });
}

function scheduleServerSave(): void {
  if (!flashBench.loaded || !flashBench.syncEnabled) return;
  if (saveTimer !== null) window.clearTimeout(saveTimer);
  saveTimer = window.setTimeout(() => {
    saveTimer = null;
    void saveQueue.enqueue();
  }, 300);
}

async function putSnapshotWithMerge(): Promise<void> {
  if (!flashBench.syncEnabled) return;
  if (stateSignature() === lastAcknowledgedSignature && !flashBench.saveError) return;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const sentSignature = stateSignature();
    const body = {
      rows: serializeBenchRows(flashBench.rows),
      row_job_ids: currentBoundJobIds(),
      base_revision: flashBench.revision,
      client_id: flashBench.clientId,
    };
    try {
      const saved = await api<{ revision?: number }>(BENCH_STATE_API, { method: "PUT", body });
      if (typeof saved?.revision === "number") flashBench.revision = saved.revision;
      lastAcknowledgedSignature = sentSignature;
      flashBench.saveError = "";
      writeLocalMemory(stateSignature() !== sentSignature);
      return;
    } catch (error) {
      if (!(error instanceof ApiError) || error.status !== 409 || attempt === 2) throw error;
      const detail = error.detail as { state?: unknown } | undefined;
      const rawRemote = detail?.state ?? await api<unknown>(BENCH_STATE_API);
      const remote = parseRemoteState(rawRemote);
      const remoteRows = remote.rows.map((row) => rowFromStored(row, backendSpec));
      const merged = mergeBenchRowsOnConflict(
        flashBench.rows.map((row) => rowFromStored(row, backendSpec)),
        currentBoundJobIds(),
        remoteRows,
        normalizeJobIds(remote.row_job_ids, remoteRows.length),
      );
      flashBench.revision = remote.revision;
      applyRowsAndIds(merged.rows, merged.rowJobIds);
    }
  }
}

const saveQueue = new SerialSaveQueue(putSnapshotWithMerge, (error) => {
  flashBench.saveError = `工位状态暂未保存到服务端：${(error as Error).message}（本机缓存已保留，改动后会自动重试）`;
  writeLocalMemory(true);
});

export async function persistFlashBenchNow(): Promise<void> {
  if (!flashBench.loaded || !flashBench.syncEnabled) return;
  if (saveTimer !== null) {
    window.clearTimeout(saveTimer);
    saveTimer = null;
  }
  await saveQueue.enqueue();
}

export async function retryFlashBenchSync(): Promise<boolean> {
  try {
    const remote = parseRemoteState(await api<unknown>(BENCH_STATE_API));
    flashBench.revision = remote.revision;
    flashBench.syncEnabled = true;
    flashBench.serverLoadError = "";
    lastAcknowledgedSignature = "";
    await persistFlashBenchNow();
    return true;
  } catch (error) {
    flashBench.serverLoadError = `服务端工位状态仍不可用：${(error as Error).message}`;
    return false;
  }
}

function keepaliveSnapshot(): void {
  if (!flashBench.loaded || !flashBench.syncEnabled) return;
  if (saveTimer !== null) {
    window.clearTimeout(saveTimer);
    saveTimer = null;
  }
  const body = {
    rows: serializeBenchRows(flashBench.rows),
    row_job_ids: currentBoundJobIds(),
    base_revision: flashBench.revision,
    client_id: flashBench.clientId,
  };
  try {
    void fetch(BENCH_STATE_API, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      keepalive: true,
    }).catch(() => undefined);
  } catch {
    // 页面关闭时尽力发送；未发出的部分下次启动由本地 dirty 快照恢复
  }
}

export function ensureFlashBenchLoaded(): Promise<void> {
  if (flashBench.loaded) return Promise.resolve();
  if (loadPromise) return loadPromise;
  loadPromise = (async () => {
    flashBench.clientId = clientId();
    const local = loadLocalMemory();
    let chosenLocal = false;
    let initialNeedsSave = false;
    try {
      const remote = parseRemoteState(await api<unknown>(BENCH_STATE_API));
      const chosen = chooseInitialBenchRows(local, remote);
      chosenLocal = chosen.source === "local";
      applyRowsAndIds(chosen.rows, chosen.rowJobIds);
      flashBench.revision = remote.revision;
      flashBench.syncEnabled = true;
      flashBench.serverLoadError = "";
      if (local && chosenLocal) {
        Object.entries(local.boundJobs || {}).forEach(([key, job]) => {
          if (currentBoundJobIds().some((id) => String(id) === key) && job && typeof job.id === "number") {
            flashBench.boundJobs[Number(key)] = job as FlashJob;
          }
        });
      }
      initialNeedsSave = chosenLocal || chosen.rows.length === 0;
      lastAcknowledgedSignature = initialNeedsSave ? "" : stateSignature();
    } catch (error) {
      applyRowsAndIds(local?.rows ?? [createEmptyBenchRow()], local?.rowJobIds ?? [null]);
      if (local) {
        flashBench.revision = local.baseRevision;
        Object.entries(local.boundJobs || {}).forEach(([key, job]) => {
          if (currentBoundJobIds().some((id) => String(id) === key) && job && typeof job.id === "number") {
            flashBench.boundJobs[Number(key)] = job as FlashJob;
          }
        });
      }
      flashBench.syncEnabled = false;
      flashBench.serverLoadError = `服务端工位状态读取失败：${(error as Error).message}（当前先使用本机缓存，恢复同步前不会覆盖服务端工位）`;
      lastAcknowledgedSignature = "";
      initialNeedsSave = true;
    }
    metaState = { baseRevision: flashBench.revision, dirty: initialNeedsSave, clientId: flashBench.clientId };
    writeLocalMemory(initialNeedsSave);
    flashBench.loaded = true;
    if (initialNeedsSave && flashBench.syncEnabled) void persistFlashBenchNow();
  })().finally(() => {
    loadPromise = null;
  });
  return loadPromise;
}

export function rememberBoundJob(job: FlashJob): void {
  rememberBoundJobs([job]);
}

export function rememberBoundJobs(jobs: FlashJob[]): void {
  jobs.forEach((job) => {
    flashBench.boundJobs[job.id] = job;
  });
  writeLocalMemory(stateSignature() !== lastAcknowledgedSignature);
}

export function releaseBoundJobBinding(index: number): void {
  const id = flashBench.rowJobIds[index];
  if (index >= 0 && index < flashBench.rowJobIds.length) flashBench.rowJobIds[index] = null;
  if (id != null) {
    delete flashBench.boundJobs[id];
    benchFreshJobIds.delete(id);
    benchSubmittedSn.delete(id);
  }
}

export function clearAllBoundJobIds(): void {
  flashBench.rowJobIds.splice(0, flashBench.rowJobIds.length, ...flashBench.rowJobIds.map(() => null));
}

let listenersInstalled = false;

watch(
  () => [flashBench.rows, flashBench.rowJobIds],
  () => {
    if (!flashBench.loaded) return;
    const dirty = stateSignature() !== lastAcknowledgedSignature;
    writeLocalMemory(dirty);
    if (dirty) scheduleServerSave();
  },
  { deep: true },
);

if (typeof window !== "undefined" && !listenersInstalled) {
  listenersInstalled = true;
  window.addEventListener("pagehide", keepaliveSnapshot);
}

export { metaState };
