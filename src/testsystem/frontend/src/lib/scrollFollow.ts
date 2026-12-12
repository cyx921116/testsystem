/**
 * 光标跟随：滚动容器里“光标所在的那一行”换行时滚进可见范围。
 *
 * 测试项目列表比可视区高时，执行到后面几项，正在执行的那一行会滚出视野——员工只知道“还在测”，
 * 看不出测到哪了。光标换行（换了一项 / 换了一台产品）时调用 reveal()；已经在视野里就不动。
 *
 * 只滚动容器自己（scrollTop），不动页面：执行台的扫码框、结果横幅要一直留在屏幕上
 * （scrollIntoView 会连页面一起滚）。操作员手动滚走了就暂停跟随，不跟人抢滚动条。
 *
 * 直接跳到位、不做平滑动画：平滑滚动靠动画帧推进，窗口不在前台（被遮挡 / 最小化 / 切到别的窗口）时
 * 浏览器不出帧，滚动会停在半路，列表就和光标错开了。
 */
import { nextTick, onUnmounted, ref, type Ref } from "vue";

/** 光标行与可视区上边的空隙（避开吸顶表头后的余量）。 */
const EDGE_TOP = 8;
/** 光标行与可视区下边的空隙：约两行，看得出“接下来还有几项”；矮表上按可视高度的三成封顶。 */
const EDGE_BOTTOM = 80;
/** 滚轮 / 触摸之后这段时间里的 scroll 事件算人工滚动（惯性滚动还在继续），其余是程序滚动。 */
const MANUAL_WINDOW_MS = 400;
const MANUAL_WINDOW_TOUCH_MS = 1500;

/** 把 row 滚进 container 的可见范围（已经在视野里就不动）；insetTop 是顶部被吸顶表头之类遮住的高度。 */
export function revealRow(container: HTMLElement, row: HTMLElement, insetTop = 0): void {
  const viewTop = container.getBoundingClientRect().top + container.clientTop;
  const viewBottom = viewTop + container.clientHeight - Math.min(EDGE_BOTTOM, (container.clientHeight - insetTop) * 0.35);
  const rect = row.getBoundingClientRect();
  // 上边优先：行比可视区还高时至少让人看到这一行的开头
  const delta = rect.top < viewTop + insetTop + EDGE_TOP
    ? rect.top - viewTop - insetTop - EDGE_TOP
    : Math.max(0, rect.bottom - viewBottom);
  if (delta) container.scrollTop += delta;
}

/** row 是否完整落在 container 的可视范围里（不计上下留白）。 */
export function isRowVisible(container: HTMLElement, row: HTMLElement, insetTop = 0): boolean {
  const viewTop = container.getBoundingClientRect().top + container.clientTop + insetTop;
  const viewBottom = viewTop + container.clientHeight - insetTop;
  const rect = row.getBoundingClientRect();
  return rect.top >= viewTop && rect.bottom <= viewBottom;
}

/**
 * 跟随状态：reveal() 只在 following 时滚动。操作员用滚轮 / 触摸 / 拖滚动条把列表滚走了就暂停，
 * 滚回来能看见光标、或调用 resume()（「回到当前项」）时恢复；reset() 给新一台产品用（总是从头跟随）。
 *
 * 把返回的 onScroll / onWheel / onTouchMove / onPointerDown 绑到容器上（前三个加 .passive 修饰符）。
 */
export function useScrollFollow(
  container: Ref<HTMLElement | null>,
  findRow: () => HTMLElement | null,
  insetTop: () => number = () => 0,
) {
  /** 是否跟着光标滚：操作员手动滚走后为 false。 */
  const following = ref(true);
  let manualUntil = 0;
  // 按住滚动条拖动：按住期间的 scroll 事件都是人滚的。松开可能落在容器外，所以 pointerup 监听 window
  let pressed = false;

  function reveal() {
    const element = container.value;
    const row = findRow();
    if (following.value && element && row) revealRow(element, row, insetTop());
  }

  /** 回到光标所在行并恢复跟随。 */
  function resume() {
    manualUntil = 0;
    following.value = true;
    void nextTick(reveal);
  }

  function reset() {
    manualUntil = 0;
    pressed = false;
    following.value = true;
  }

  function onWheel() {
    manualUntil = Date.now() + MANUAL_WINDOW_MS;
  }

  function onTouchMove() {
    manualUntil = Date.now() + MANUAL_WINDOW_TOUCH_MS;
  }

  function onPointerDown() {
    pressed = true;
  }

  function onPointerUp() {
    pressed = false;
  }

  /** 容器的 scroll 事件：只认人工滚动之后的那些。滚到还能看见光标就继续跟随，滚走了就暂停。 */
  function onScroll() {
    if (!pressed && Date.now() > manualUntil) return;
    const element = container.value;
    const row = findRow();
    // 没有光标（还没开测 / 测完合格）时保持跟随，下一台开测才接得上
    following.value = !element || !row || isRowVisible(element, row, insetTop());
  }

  window.addEventListener("pointerup", onPointerUp);
  window.addEventListener("pointercancel", onPointerUp);
  onUnmounted(() => {
    window.removeEventListener("pointerup", onPointerUp);
    window.removeEventListener("pointercancel", onPointerUp);
  });

  return { following, reveal, resume, reset, onWheel, onTouchMove, onPointerDown, onScroll };
}
