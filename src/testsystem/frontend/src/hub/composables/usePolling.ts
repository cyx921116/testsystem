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

/**
 * 周期拉取一个接口：页面可见时按间隔刷新，切到后台时暂停（回来立刻刷一次），出错后退避重试。
 * 只认最后一次请求的结果：筛选条件连续变化时，先发后到的旧响应不会覆盖新数据。
 *
 * ``sources`` 变化（换了时间范围 / 产品 / 站点）时立刻重新拉取；``paused`` 为真时不发请求
 * （大屏挂着看的人按了“暂停刷新”），恢复后立刻刷一次。
 */
export function usePolling<T>(
  fetcher: () => Promise<T>, intervalMs: number, sources: () => unknown, paused?: () => boolean,
): Polling<T> {
  const data = shallowRef<T | null>(null);
  const loading = ref(true);
  const busy = ref(false);
  const error = ref("");
  const updatedAt = ref(0);
  let timer = 0;
  let sequence = 0;
  let failures = 0;
  let stopped = false;

  async function refresh(): Promise<void> {
    const ticket = ++sequence;
    busy.value = true;
    try {
      const result = await fetcher();
      if (ticket !== sequence) return;
      data.value = result;
      error.value = "";
      updatedAt.value = Date.now();
      failures = 0;
    } catch (failure) {
      if (ticket !== sequence) return;
      error.value = failure instanceof Error ? failure.message : String(failure);
      failures += 1;
    } finally {
      if (ticket === sequence) {
        loading.value = false;
        busy.value = false;
      }
    }
  }

  function schedule() {
    window.clearTimeout(timer);
    if (stopped || document.hidden || paused?.()) return;
    timer = window.setTimeout(async () => {
      await refresh();
      schedule();
    }, failures ? Math.max(intervalMs, ERROR_RETRY_MS) : intervalMs);
  }

  /** 筛选条件变了 / 恢复刷新：立刻拉一次并重排下一次 */
  function kick() {
    sequence += 1;
    if (paused?.()) return;
    void refresh();
    schedule();
  }

  function onVisibility() {
    window.clearTimeout(timer);
    if (!document.hidden && !stopped) {
      void refresh();
      schedule();
    }
  }

  document.addEventListener("visibilitychange", onVisibility);
  onBeforeUnmount(() => {
    stopped = true;
    window.clearTimeout(timer);
    document.removeEventListener("visibilitychange", onVisibility);
  });
  watch(sources, kick, { immediate: true });
  if (paused) watch(paused, kick);

  return { data, loading, busy, error, updatedAt, refresh };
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
