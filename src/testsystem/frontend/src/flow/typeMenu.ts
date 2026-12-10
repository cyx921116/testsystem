/**
 * 类型选择浮层的共享状态：页面里可能同时存在上百个 TypeAdder（动作插入线/嵌套节点追加器），
 * 同一时刻只允许打开一个菜单，避免多个浮层叠在一起。
 */
import { ref } from "vue";

/** 当前打开的菜单实例 ID（null = 全部关闭）。 */
export const openTypeMenu = ref<number | null>(null);

let sequence = 0;

/** 给每个 TypeAdder 实例分配稳定 ID。 */
export function nextTypeMenuId(): number {
  sequence += 1;
  return sequence;
}
