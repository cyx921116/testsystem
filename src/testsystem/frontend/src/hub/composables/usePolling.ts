/**
 * 控制台页面共用的两个小工具：周期拉取（三态 + 页面不可见时暂停 + 可手动暂停）和数字滚动。
 */
import { onBeforeUnmount, ref, shallowRef, watch, type Ref } from "vue";

/** 出错后的最短重试间隔：服务重启、网络抖动时不至于每几秒撞一次。 */
const ERROR_RETRY_MS = 15000;

export interface Polling<T> {
  data: Ref<T | null>;
  /** 当前筛选条件下还没有拿到过数据（首屏用骨架屏） */
  loading: Ref<boolean>;
  /** 有请求在路上（筛选条件刚变、或周期刷新）：数据先留着并压暗，不闪成空白 */
  busy: Ref<boolean>;
  error: Ref<string>;
  updatedAt: Ref<number>;
  refresh: () => Promise<void>;
}

export interface PollingLoopState {
  loading: boolean;
  busy: boolean;
  error: string;
  updatedAt: number;
}

export interface PollingLoopOptions {
  onResult: (value: any) => void;
  onState?: (state: PollingLoopState) => void;
  isPaused?: () => boolean;
  isHidden?: () => boolean;
  setTimer?: (callback: () => void, delay: number) => any;
  clearTimer?: (handle: any) => void;
  now?: () => number;
}

/** 与 Vue 生命周期解耦的单飞轮询循环：kick 先清 timer，暂停/隐藏时不排定时器，旧票据也准确递减 inFlight。 */
export class PollingLoop<T> {
  private timer: any = null;
  private sequence = 0;
  private failures = 0;
  private stopped = false;
  private inFlight = 0;
  private rerun = false;
  private lastRun: Promise<void> = Promise.resolve();
  private loading = true;
  private busy = false;
  private error = "";
  private updatedAt = 0;
  private readonly fetcher: () => Promise<T>;
  private readonly intervalMs: number;
  private readonly options: PollingLoopOptions;

  constructor(fetcher: () => Promise<T>, intervalMs: number, options: PollingLoopOptions) {
    this.fetcher = fetcher;
    this.intervalMs = intervalMs;
    this.options = options;
  }

  private canRun(): boolean {
    return !this.stopped && !this.options.isPaused?.() && !this.options.isHidden?.();
  }

  private emit(): void {
    this.options.onState?.({ loading: this.loading, busy: this.busy, error: this.error, updatedAt: this.updatedAt });
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      this.options.clearTimer?.(this.timer);
      this.timer = null;
    }
  }

  private scheduleTimer(): void {
    this.clearTimer();
    if (!this.canRun() || this.inFlight > 0) return;
    const delay = this.failures ? Math.max(this.intervalMs, ERROR_RETRY_MS) : this.intervalMs;
    this.timer = this.options.setTimer?.(() => {
      this.timer = null;
      if (!this.canRun()) return;
      void this.run();
    }, delay);
  }

  private run(): Promise<void> {
    const ticket = ++this.sequence;
    this.inFlight += 1;
    this.busy = true;
    this.emit();
    const promise = (async () => {
      try {
        const result = await this.fetcher();
        if (this.stopped || ticket !== this.sequence || !this.canRun()) return;
        this.options.onResult(result);
        this.error = "";
        this.updatedAt = this.options.now?.() ?? Date.now();
        this.failures = 0;
      } catch (failure) {
        if (this.stopped || ticket !== this.sequence || !this.canRun()) return;
        this.error = failure instanceof Error ? failure.message : String(failure);
        this.failures += 1;
      } finally {
        this.inFlight = Math.max(0, this.inFlight - 1);
        this.busy = this.inFlight > 0;
        if (ticket === this.sequence || this.inFlight === 0 || !this.canRun()) this.loading = false;
        this.emit();
        if (!this.canRun()) {
          if (this.inFlight === 0) {
            this.rerun = false;
            this.clearTimer();
          }
          return;
        }
        if (this.inFlight > 0) return;
        if (this.rerun) {
          this.rerun = false;
          void this.run();
        } else {
          this.scheduleTimer();
        }
      }
    })();
    this.lastRun = promise;
    return promise;
  }

  kick(): Promise<void> {
    this.clearTimer();
    this.sequence += 1;
    if (!this.canRun()) {
      this.rerun = false;
      return Promise.resolve();
    }
    if (this.inFlight > 0) {
      this.rerun = true;
      return this.lastRun;
    }
    return this.run();
  }

  stop(): void {
    this.stopped = true;
    this.rerun = false;
    this.sequence += 1;
    this.clearTimer();
  }
}

/**
 * 周期拉取一个接口：页面可见时按间隔刷新，切到后台时暂停（回来立刻刷一次），出错后退避重试。
 * 只认最后一次请求的结果；paused 为真时不发请求，恢复后立刻刷一次。
 */
export function usePolling<T>(
  fetcher: () => Promise<T>, intervalMs: number, sources: () => unknown, paused?: () => boolean,
): Polling<T> {
  const data = shallowRef<T | null>(null);
  const loading = ref(true);
  const busy = ref(false);
  const error = ref("");
  const updatedAt = ref(0);

  const loop = new PollingLoop<T>(fetcher, intervalMs, {
    onResult: (value) => { data.value = value; },
    onState: (state) => {
      loading.value = state.loading;
      busy.value = state.busy;
      error.value = state.error;
      updatedAt.value = state.updatedAt;
    },
    isPaused: paused,
    isHidden: () => document.hidden,
    setTimer: (callback, delay) => window.setTimeout(callback, delay),
    clearTimer: (handle) => window.clearTimeout(handle),
  });

  const onVisibility = () => { void loop.kick(); };
  document.addEventListener("visibilitychange", onVisibility);
  onBeforeUnmount(() => {
    loop.stop();
    document.removeEventListener("visibilitychange", onVisibility);
  });
  watch(sources, () => { void loop.kick(); }, { immediate: true });
  if (paused) watch(paused, () => { void loop.kick(); });

  return { data, loading, busy, error, updatedAt, refresh: () => loop.kick() };
}

function prefersReducedMotion(): boolean {
  try {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    return false;
  }
}

/**
 * 数字滚动：来源变化时在 ``durationMs`` 内从旧值缓动到新值；系统开了“减少动态效果”就直接跳到新值。
 * 用定时器而不是 requestAnimationFrame：后台标签页里动画帧不派发，定时器至少还会走。
 */
export function useCountUp(source: Ref<number | null | undefined>, durationMs = 620): Ref<number> {
  const display = ref(source.value ?? 0);
  let timer = 0;

  function animate(from: number, to: number) {
    window.clearTimeout(timer);
    const start = performance.now();
    const step = () => {
      const progress = Math.min(1, (performance.now() - start) / durationMs);
      const eased = 1 - (1 - progress) ** 3;
      display.value = from + (to - from) * eased;
      if (progress < 1) timer = window.setTimeout(step, 16);
      else display.value = to;
    };
    step();
  }

  watch(source, (next, previous) => {
    const target = next ?? 0;
    if (prefersReducedMotion() || previous === null || previous === undefined || target === display.value) {
      window.clearTimeout(timer);
      display.value = target;
      return;
    }
    animate(display.value, target);
  }, { immediate: true });
  onBeforeUnmount(() => window.clearTimeout(timer));
  return display;
}
