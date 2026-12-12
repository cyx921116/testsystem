/**
 * 大纲编辑器的折叠 / 动作展开状态放在模块作用域：
 * 大纲与 JSON 互斥挂载（v-if），切个模式再回来不该丢掉刚才的展开状态。
 * 同一时刻只有一个大纲编辑器实例（ScriptsPage 单实例），换流程时由 OutlineEditor 的 watch 复位。
 */
import { ref } from "vue";

/** 折叠的容器节点（pathKey 集合，v2 大纲）。 */
export const outlineCollapsed = ref<Set<string>>(new Set());

/** 展开了动作明细的步骤（pathKey 集合；v1 步骤列表与 v2 大纲里的测试项共用）。 */
export const outlineExpandedSteps = ref<Set<string>>(new Set());
