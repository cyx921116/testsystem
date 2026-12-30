export interface FlashBenchRowData {
  uid: string;
  backend: string;
  param: string;
  product: string;
  firmware: string;
  sn: string;
  target: string;
  config: Record<string, any>;
  options: Record<string, any>;
}

export interface BenchBackendSpec {
  known(backend: string): boolean;
  primaryKey(backend: string): string;
  defaultParam(backend: string): string;
  legacyProfile?(name: string): { backend: string; config?: Record<string, any> } | undefined;
}

export interface BenchSnapshotState {
  rows: any[];
  row_job_ids: unknown;
  revision: number;
  client_id?: string;
  exists: boolean;
  updated_at?: string;
}

export interface LocalBenchMemory {
  rows: FlashBenchRowData[];
  rowJobIds: (number | null)[];
  boundJobs: Record<string, any>;
  baseRevision: number;
  dirty: boolean;
  clientId: string;
}

export function newRowUid(): string {
  const uuid = globalThis.crypto?.randomUUID?.();
  if (uuid) return uuid;
  return `row-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export function normalizeJobIds(value: unknown, length: number): (number | null)[] {
  const source = Array.isArray(value) ? value : [];
  return Array.from({ length }, (_, index) => {
    const id = source[index];
    return typeof id === "number" && Number.isInteger(id) && id > 0 ? id : null;
  });
}

export function rowFromStored(memory: any, spec: BenchBackendSpec): FlashBenchRowData {
  const legacyProfile = memory?.profile && !memory?.backend ? spec.legacyProfile?.(String(memory.profile)) : undefined;
  const raw = legacyProfile
    ? {
        ...memory,
        backend: legacyProfile.backend,
        config: { ...(legacyProfile.config || {}), ...(memory?.config || {}) },
      }
    : memory || {};
  const backend = spec.known(raw.backend) ? String(raw.backend) : "flashmagic";
  const config = raw.config && typeof raw.config === "object" && !Array.isArray(raw.config)
    ? { ...(raw.config as Record<string, any>) }
    : {};
  const primaryKey = spec.primaryKey(backend);
  let param = String(raw.param ?? "");
  if (primaryKey) {
    if (!param) {
      const value = config[primaryKey];
      param = value == null ? "" : String(value);
    }
    delete config[primaryKey];
  }
  return {
    uid: typeof raw.uid === "string" && raw.uid.trim() ? raw.uid : newRowUid(),
    backend,
    param: param || spec.defaultParam(backend),
    product: String(raw.product ?? ""),
    firmware: String(raw.firmware ?? ""),
    sn: String(raw.sn ?? ""),
    target: String(raw.target ?? ""),
    config,
    options: raw.options && typeof raw.options === "object" && !Array.isArray(raw.options)
      ? { ...(raw.options as Record<string, any>) }
      : {},
  };
}

export function serializeBenchRows(rows: FlashBenchRowData[]): FlashBenchRowData[] {
  return rows.map((row) => ({
    uid: row.uid,
    backend: row.backend,
    param: row.param,
    product: row.product,
    firmware: row.firmware,
    sn: row.sn,
    target: row.target,
    config: { ...(row.config || {}) },
    options: { ...(row.options || {}) },
  }));
}

export function findJobById<T extends { id: number }>(
  id: number,
  active: T[],
  cached: Record<string, T> | Map<number, T>,
  history: T[],
): T | null {
  const inActive = active.find((job) => job.id === id);
  if (inActive) return inActive;
  const inCache = cached instanceof Map ? cached.get(id) : cached[String(id)];
  if (inCache) return inCache;
  return history.find((job) => job.id === id) || null;
}

export function missingBoundJobIds(
  ids: (number | null)[],
  active: { id: number }[],
  history: { id: number }[],
): number[] {
  const present = new Set<number>();
  active.forEach((job) => present.add(job.id));
  history.forEach((job) => present.add(job.id));
  const result = new Set<number>();
  ids.forEach((id) => {
    if (typeof id === "number" && Number.isInteger(id) && id > 0 && !present.has(id)) result.add(id);
  });
  return [...result];
}

export function shouldClearSnOnJobOk(
  currentSn: string,
  jobSn: string,
  submittedInputSn?: string | null,
): boolean {
  const expected = (submittedInputSn ?? jobSn).trim();
  return currentSn.trim() === expected;
}

export function chooseInitialBenchRows(
  local: Pick<LocalBenchMemory, "rows" | "rowJobIds" | "baseRevision" | "dirty" | "clientId"> | null,
  remote: BenchSnapshotState,
): { rows: any[]; rowJobIds: unknown; source: "local" | "server" } {
  if (local?.rows.length && local.dirty) {
    // clientId 存在 sessionStorage 中，只可能代表当前标签页；跨标签页的脏缓存不会被视为 sameClient。
    const sameClient = Boolean(local.clientId && remote.client_id && remote.client_id === local.clientId);
    if (!remote.exists || local.baseRevision === remote.revision || sameClient) {
      return { rows: local.rows, rowJobIds: local.rowJobIds, source: "local" };
    }
  }
  return { rows: remote.rows, rowJobIds: remote.row_job_ids, source: "server" };
}

export function isActiveFlashJobStatus(status: unknown): boolean {
  return status === "QUEUED" || status === "RUNNING";
}

/** 清除已结束历史时只解绑非活动绑定，并返回需要从 boundJobs 删除的任务 ID。 */
export function retainActiveBindings(
  rowJobIds: (number | null)[],
  boundJobs: Record<string, { id: number; status?: string }>,
  activeJobs: { id: number; status?: string }[],
): { rowJobIds: (number | null)[]; removeJobIds: number[] } {
  const activeIds = new Set<number>();
  activeJobs.forEach((job) => {
    if (isActiveFlashJobStatus(job.status)) activeIds.add(job.id);
  });
  Object.values(boundJobs || {}).forEach((job) => {
    if (job && isActiveFlashJobStatus(job.status)) activeIds.add(job.id);
  });
  const nextIds = rowJobIds.map((id) => (id != null && activeIds.has(id) ? id : null));
  const keepIds = new Set(nextIds.filter((id): id is number => id != null).map(String));
  const removeJobIds = Object.keys(boundJobs || {})
    .map(Number)
    .filter((id) => Number.isInteger(id) && id > 0 && !keepIds.has(String(id)));
  return { rowJobIds: nextIds, removeJobIds };
}

export function mergeBenchRowsOnConflict(
  localRows: FlashBenchRowData[],
  localIds: (number | null)[],
  remoteRows: FlashBenchRowData[],
  remoteIds: (number | null)[],
): { rows: FlashBenchRowData[]; rowJobIds: (number | null)[] } {
  const localUidSet = new Set(localRows.map((row) => row.uid));
  const rows: FlashBenchRowData[] = [];
  const rowJobIds: (number | null)[] = [];
  localRows.forEach((row, index) => {
    rows.push(row);
    rowJobIds.push(index < localIds.length ? localIds[index] : null);
  });
  remoteRows.forEach((row, index) => {
    if (localUidSet.has(row.uid)) return;
    rows.push(row);
    rowJobIds.push(index < remoteIds.length ? remoteIds[index] : null);
  });
  return { rows, rowJobIds };
}

export class SerialSaveQueue {
  private tail: Promise<void> = Promise.resolve();
  private readonly send: () => Promise<void>;
  private readonly onError: (error: unknown) => void;

  constructor(send: () => Promise<void>, onError: (error: unknown) => void) {
    this.send = send;
    this.onError = onError;
  }

  enqueue(): Promise<void> {
    const next = this.tail.then(() => this.send(), () => this.send());
    this.tail = next.catch((error) => {
      this.onError(error);
    });
    return this.tail;
  }

  whenIdle(): Promise<void> {
    return this.tail;
  }
}

interface PollerOptions {
  setTimer?: (callback: () => void, delay: number) => any;
  clearTimer?: (handle: any) => void;
  onError?: (error: unknown) => boolean;
}

export class SingleFlightPoller {
  private started = false;
  private stopped = true;
  private timer: any = null;
  private inFlight: Promise<void> | null = null;
  private requested = false;
  private generation = 0;
  private readonly setTimer: (callback: () => void, delay: number) => any;
  private readonly clearTimer: (handle: any) => void;
  private readonly onError: (error: unknown) => boolean;
  private readonly task: () => Promise<void>;
  private readonly nextDelay: () => number;

  constructor(
    task: () => Promise<void>,
    nextDelay: () => number,
    options: PollerOptions = {},
  ) {
    this.task = task;
    this.nextDelay = nextDelay;
    this.setTimer = options.setTimer ?? ((callback, delay) => setTimeout(callback, delay));
    this.clearTimer = options.clearTimer ?? ((handle) => clearTimeout(handle));
    this.onError = options.onError ?? (() => true);
  }

  start(): void {
    if (this.started) return;
    this.started = true;
    this.stopped = false;
    this.generation += 1;
    void this.trigger();
  }

  trigger(): Promise<void> {
    if (this.stopped) return Promise.resolve();
    this.requested = true;
    if (this.timer !== null) {
      this.clearTimer(this.timer);
      this.timer = null;
    }
    const generation = this.generation;
    if (!this.inFlight) {
      this.inFlight = (async () => {
        while (generation === this.generation && !this.stopped && this.requested) {
          this.requested = false;
          try {
            await this.task();
          } catch (error) {
            if (generation !== this.generation || this.stopped) break;
            if (!this.onError(error)) {
              this.stop();
              break;
            }
          }
        }
      })().finally(() => {
        if (generation !== this.generation) return;
        this.inFlight = null;
        if (!this.stopped && !this.requested) {
          this.timer = this.setTimer(() => {
            this.timer = null;
            void this.trigger();
          }, this.nextDelay());
        }
      });
    }
    return this.inFlight;
  }

  whenIdle(): Promise<void> {
    return this.inFlight ?? Promise.resolve();
  }

  stop(): void {
    this.stopped = true;
    this.started = false;
    this.requested = false;
    this.generation += 1;
    if (this.timer !== null) {
      this.clearTimer(this.timer);
      this.timer = null;
    }
  }
}
