export interface HealthRoleSyncOptions {
  setTimer?: (callback: () => void, delay: number) => any;
  clearTimer?: (handle: any) => void;
  initialDelayMs?: number;
  maxDelayMs?: number;
  onError?: (error: unknown) => void;
}

/** 健康检查角色确认失败后按指数退避持续重试；成功后停止并返回 true。 */
export function startHealthRoleSync<T>(
  fetchHealth: () => Promise<T>,
  applyHealth: (health: T) => void,
  options: HealthRoleSyncOptions = {},
): () => void {
  const setTimer = options.setTimer ?? ((callback: () => void, delay: number) => setTimeout(callback, delay));
  const clearTimer = options.clearTimer ?? ((handle: any) => clearTimeout(handle));
  const maxDelay = options.maxDelayMs ?? 10000;
  let delay = options.initialDelayMs ?? 500;
  let timer: any = null;
  let stopped = false;
  let running = false;

  const schedule = () => {
    if (stopped) return;
    timer = setTimer(() => {
      timer = null;
      void run();
    }, delay);
    delay = Math.min(maxDelay, delay * 2);
  };

  const run = async () => {
    if (stopped || running) return;
    running = true;
    try {
      const health = await fetchHealth();
      if (stopped) return;
      applyHealth(health);
      stopped = true;
    } catch (error) {
      if (stopped) return;
      options.onError?.(error);
      schedule();
    } finally {
      running = false;
    }
  };

  schedule();
  return () => {
    stopped = true;
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
  };
}
