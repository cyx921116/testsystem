/**
 * 量元素的实际宽高：图表是手写 SVG，要按容器的实际像素定坐标。
 *
 * 取整后再比较：亚像素抖动不至于让图反复重画。除了 ResizeObserver 还监听窗口 resize——
 * 宿主内嵌浏览器不一定出动画帧（ResizeObserver 的回调跟着渲染步走），窗口事件总能收到。
 */
import { onBeforeUnmount, onMounted, ref, type Ref } from "vue";

export function useElementSize(target: Ref<HTMLElement | null>) {
  const width = ref(0);
  const height = ref(0);
  let observer: ResizeObserver | null = null;

  function measure() {
    const element = target.value;
    if (!element) return;
    const rect = element.getBoundingClientRect();
    const nextWidth = Math.round(rect.width);
    const nextHeight = Math.round(rect.height);
    if (nextWidth !== width.value) width.value = nextWidth;
    if (nextHeight !== height.value) height.value = nextHeight;
  }

  onMounted(() => {
    measure();
    window.addEventListener("resize", measure);
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(measure);
      if (target.value) observer.observe(target.value);
    }
  });
  onBeforeUnmount(() => {
    observer?.disconnect();
    window.removeEventListener("resize", measure);
  });
  return { width, height };
}

/** 纵轴上限：取一个“整”数（1 / 2 / 5 / 10 × 10ⁿ），刻度才落在好读的位置。 */
export function niceMax(value: number): number {
  if (!(value > 0)) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  const scaled = value / power;
  const step = scaled <= 1 ? 1 : scaled <= 2 ? 2 : scaled <= 5 ? 5 : 10;
  return step * power;
}

/** 刻度间隔：把上限分成大约 ``count`` 格后的“整”间隔。 */
export function tickStep(max: number, count = 4): number {
  const rough = Math.max(max, 1) / count;
  const power = 10 ** Math.floor(Math.log10(rough));
  const scaled = rough / power;
  const step = scaled <= 1 ? 1 : scaled <= 2 ? 2 : scaled <= 2.5 ? 2.5 : scaled <= 5 ? 5 : 10;
  return step * power;
}
