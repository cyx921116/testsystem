<script setup lang="ts">
/**
 * 时间线节点卡片：编号 + 类型色轨 + 自然语言摘要 + 类型徽标；点击展开内嵌 Inspector，
 * 容器节点（条件/并行/循环）的分支泳道始终可见，泳道头可「插入」、并行可「添加分支」，
 * 子节点递归渲染为小卡片；拖拽卡片头排序 / 移入泳道（moveNode 不可变更新）。
 */
import { computed, inject, ref } from "vue";
import Inspector from "./Inspector.vue";
import ItemChartModal from "../components/ItemChartModal.vue";
import type { ResolvedItemChart } from "../lib/itemCharts";
import TimelineInsert from "./TimelineInsert.vue";
import TimelinePalette from "./TimelinePalette.vue";
import { createId, getAt, pathKey } from "./model";
import type { FlowNode, NodeType, Path } from "./types";
import { nodeLabels } from "./types";
import { nodeSentence } from "./sentence";
import { timelineCtlKey, typeIcons, typeRails } from "./timelineCtl";
import { copyNodeToClipboard, flowClipboard } from "./clipboard";

const props = defineProps<{ node: FlowNode; path: Path; index: number; top: boolean }>();
const ctl = inject(timelineCtlKey)!;

const key = computed(() => pathKey(props.path));
const type = computed<NodeType>(() => (props.node.type || "test") as NodeType);
const expanded = computed(() => ctl.expandedKey === key.value);
const rail = computed(() => typeRails[type.value]);
const icon = computed(() => typeIcons[type.value]);
const sentence = computed(() => nodeSentence(props.node));
const hit = computed(() => {
  const q = ctl.nodeQuery.trim();
  if (!q) return false;
  return (props.node.name || "").includes(q) || sentence.value.includes(q);
});

/** v1 步骤没有 type：给 Inspector 合成 test 视图（写回仍作用于原始节点，保持 v1）。 */
const viewNode = computed<FlowNode>(() => (props.node.type ? props.node : { ...props.node, type: "test" }));

interface Lane {
  label: string;
  tone: "cond" | "par" | "loop";
  stepsPath: Path;
  steps: FlowNode[];
}

const lanes = computed<Lane[]>(() => {
  const node = props.node;
  if (type.value === "condition") {
    return [
      { label: "✓ 条件成立", tone: "cond", stepsPath: [...props.path, "then"], steps: node.then || [] },
      { label: "✗ 否则", tone: "cond", stepsPath: [...props.path, "else"], steps: node.else || [] },
    ];
  }
  if (type.value === "parallel") {
    return (node.branches || []).map((branch, i) => ({
      label: branch.name || `分支 ${i + 1}`,
      tone: "par" as const,
      stepsPath: [...props.path, "branches", i, "steps"],
      steps: branch.steps || [],
    }));
  }
  if (type.value === "loop") {
    const times = node.mode === "while" ? "· 条件循环" : `×${node.count ?? 1}`;
    return [{ label: `⟳ 循环体 ${times}`, tone: "loop", stepsPath: [...props.path, "steps"], steps: node.steps || [] }];
  }
  return [];
});

const siblingCount = computed(() => {
  try {
    return getAt<FlowNode[]>(ctl.draft, props.path.slice(0, -1)).length;
  } catch {
    return 0;
  }
});

/** 这一项里被屏蔽的动作数（执行时跳过）：卡片头标一下，收起时也看得出里面有动作不执行 */
const maskedActions = computed(() => (props.node.actions || []).filter((action) => action.disabled === true).length);

function lanePaletteId(lane: Lane) {
  return `${pathKey(lane.stepsPath)}@${lane.steps.length}`;
}

function addBranch() {
  ctl.inspectorUpdate(props.path, (node) => ({
    ...node,
    branches: [...(node.branches || []), { id: createId("branch"), name: `分支 ${(node.branches || []).length + 1}`, steps: [] }],
  }));
}

function copyCrossScript() {
  copyNodeToClipboard(props.node, { scriptName: ctl.draft.name, definition: ctl.draft });
}

// ---------- 拖拽 ----------
const dragOver = ref(false);

function onDragStart(event: DragEvent) {
  event.dataTransfer?.setData("text/plain", key.value);
  if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
  ctl.dragStart(props.path);
}

function onDragOver(event: DragEvent) {
  if (!ctl.dragKey || ctl.dragKey === key.value) return;
  event.preventDefault();
  event.stopPropagation();
  dragOver.value = true;
}

function onDrop(event: DragEvent) {
  event.preventDefault();
  event.stopPropagation();
  dragOver.value = false;
  ctl.dropAt(props.path.slice(0, -1), props.index);
}

function onLaneDrop(event: DragEvent, lane: Lane) {
  event.preventDefault();
  event.stopPropagation();
  ctl.dropAt(lane.stepsPath, lane.steps.length);
}

const chartPreviewOpen = ref(false);
/** 编辑器内预览：按节点 charts 配置的曲线数与参考线生成示例波形展示弹窗样式；真实数值运行后在生产/调试/报告页看。 */
const previewCharts = computed<ResolvedItemChart[]>(() =>
  (props.node.charts || []).map((c, ci) => {
    const rawSeries = Array.isArray(c.series) ? c.series : [];
    const len = 8;
    const palette = ["#ef4444", "#3b82f6", "#22c55e", "#d946ef", "#eab308", "#14b8a6"];
    return {
      title: `${c.title || `曲线 ${ci + 1}`}（示例预览）`,
      y_unit: c.y_unit || "",
      x_title: c.x_title || "",
      auto_open: false,
      x_labels: Array.from({ length: len }, (_, i) => String(i * 50)),
      ref_lines: (Array.isArray(c.ref_lines) ? c.ref_lines : []).flatMap((l) => {
        if (typeof l === "number") return [{ value: l, label: `${l}`, color: "#eab308" }];
        if (l && typeof l === "object" && typeof (l as { value?: unknown }).value === "number") {
          const v = (l as { value: number }).value;
          return [{ value: v, label: `${v}`, color: "#eab308" }];
        }
        return [];
      }),
      series: rawSeries.slice(0, 6).map((s, si) => {
        const name = typeof s === "string" ? s : String(s.name || s.values || `曲线${si + 1}`);
        const color = typeof s === "string" ? palette[si % palette.length] : s.color || palette[si % palette.length];
        return {
          name,
          color,
          points: Array.from({ length: len }, (_, i) => Number((Math.sin(i * 0.7 + si) * (1 + si * 0.3)).toFixed(4))),
        };
      }),
    };
  }).filter((c) => c.series.length > 0),
);
</script>

<template>
  <div
    class="flw-card"
    :class="{ on: expanded, dis: node.disabled, mini: !top, drop: dragOver, hit }"
    :style="{ '--rail': rail }"
    @dragover="onDragOver"
    @dragleave="dragOver = false"
    @drop="onDrop"
  >
    <div class="flw-h" draggable="true" @dragstart="onDragStart" @dragend="ctl.dragEnd(); dragOver = false" @click="ctl.toggle(path)">
      <span class="grip" title="拖动排序 / 移入分支">⠿</span>
      <span v-if="top" class="flw-num">{{ index + 1 }}</span>
      <span class="flw-ic" :style="{ color: rail, background: `color-mix(in srgb, ${rail} 10%, transparent)`, borderColor: `color-mix(in srgb, ${rail} 22%, transparent)` }">{{ icon }}</span>
      <div class="flw-t">
        <b>{{ node.name || nodeLabels[type] }}</b>
        <small>{{ sentence }}</small>
      </div>
      <span v-if="node.disabled" class="flw-chip warn">已屏蔽</span>
      <span v-if="maskedActions" class="flw-chip warn" :title="`${maskedActions} 个动作已屏蔽（执行时跳过）；展开后点动作行的 ⊘ 恢复`">{{ maskedActions }} 个动作已屏蔽</span>
      <span v-if="node.retry_ask" class="flw-chip">失败询问</span>
      <span class="flw-chip type">{{ nodeLabels[type] }}</span>
      <div class="flw-ops" @click.stop>
        <button
          v-if="type === 'test' && (node.charts || []).length"
          type="button"
          class="node-chart-btn"
          title="预览曲线图表弹窗（运行后显示实测曲线）"
          aria-label="预览曲线图表弹窗"
          @click.stop="chartPreviewOpen = true"
        >
          <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M2 2v12h12M4.5 11l3-4 2.5 2 3.5-5" /></svg>
        </button>
        <button type="button" title="上移" :disabled="index === 0" @click="ctl.move(path, -1)">↑</button>
        <button type="button" title="下移" :disabled="index >= siblingCount - 1" @click="ctl.move(path, 1)">↓</button>
        <button type="button" title="在本流程内复制（含分支内容）" @click="ctl.duplicate(path)">⧉</button>
        <button type="button" class="node-copy-cross" title="复制整个步骤/节点到其他脚本" aria-label="复制整个步骤/节点到其他脚本" @click="copyCrossScript">
          <svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="1.5" y="3" width="8" height="10" rx="1.5"/><path d="M12 8h2.5M12.5 6l2 2-2 2"/></svg>
        </button>
        <button v-if="flowClipboard?.kind === 'node'" type="button" class="node-paste-card" title="在下方粘贴剪贴板里的步骤/节点" aria-label="在下方粘贴剪贴板节点" @click="ctl.pasteNode(path.slice(0, -1), index + 1)">贴</button>
        <button type="button" title="删除" class="del" @click="ctl.remove(path)">✕</button>
      </div>
      <span class="flw-caret">{{ expanded ? "▾" : "▸" }}</span>
    </div>

    <div v-if="expanded" class="flw-b" @click.stop>
      <Inspector
        :definition="ctl.draft"
        :node="viewNode"
        :path="path"
        :current-flow="ctl.currentFlow"
        :simple="ctl.simple"
        @update="(updater) => ctl.inspectorUpdate(path, updater)"
        @delete="ctl.remove(path)"
        @duplicate="ctl.duplicate(path)"
        @add-nested="(p, t) => ctl.addNested(p, t)"
        @edit-subflow="ctl.editSubflow"
        @update-definition="ctl.updateDefinition"
      />
    </div>

    <div v-if="lanes.length" class="flw-lanes" @click.stop>
      <div
        v-for="lane in lanes"
        :key="lane.label"
        class="flw-lane"
        :class="lane.tone"
        @dragover.prevent
        @drop="onLaneDrop($event, lane)"
      >
        <div class="flw-lane-h">
          <span>{{ lane.label }}</span>
          <small>{{ lane.steps.length }} 项</small>
          <span class="sp" />
          <button type="button" class="flw-lane-add" @click.stop="ctl.togglePalette(lanePaletteId(lane))">＋ 插入</button>
          <button v-if="flowClipboard?.kind === 'node'" type="button" class="flw-lane-add node-paste-lane" title="粘贴剪贴板里的步骤/节点到此分支末尾" @click.stop="ctl.pasteNode(lane.stepsPath, lane.steps.length)">粘贴</button>
        </div>
        <TimelinePalette :sequence-path="lane.stepsPath" :index="lane.steps.length" />
        <template v-for="(child, ci) in lane.steps" :key="child.id || ci">
          <TimelineNode :node="child" :path="[...lane.stepsPath, ci]" :index="ci" :top="false" />
          <TimelineInsert v-if="ci < lane.steps.length - 1" :sequence-path="lane.stepsPath" :index="ci + 1" />
        </template>
        <div v-if="!lane.steps.length" class="flw-empty">空 · 点「插入」或拖入节点</div>
      </div>
      <button v-if="type === 'parallel'" type="button" class="flw-branch-add" @click.stop="addBranch">＋ 添加分支</button>
    </div>
    <ItemChartModal
      :open="chartPreviewOpen"
      :title="`${node.name || '测试项'} · 曲线预览`"
      note="当前为流程编辑器预览（示例波形，示意弹窗样式）；真实曲线在运行 / 调试结束后于测试项旁点击曲线图标查看。曲线变量可在右侧「曲线图表」里修改。"
      :charts="previewCharts"
      @close="chartPreviewOpen = false"
    />
  </div>
</template>

<style scoped>
.node-chart-btn { display: inline-flex; align-items: center; justify-content: center; color: #22c55e !important; border-color: rgba(34, 197, 94, .4) !important; }
.flw-card { position: relative; border: 1px solid var(--border); border-radius: 12px; background: var(--surface-2); overflow: hidden; transition: border-color .12s, box-shadow .12s, background .12s; }
.flw-card::before { content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 3px; background: var(--rail, var(--border-strong)); }
.flw-card:hover { border-color: var(--border-strong); }
.flw-card.on { border-color: var(--primary-border); box-shadow: 0 0 0 1px var(--primary-border); }
.flw-card.drop { border-color: var(--primary); box-shadow: 0 0 0 2px var(--primary-soft); }
.flw-card.hit { background: var(--warning-soft); border-color: rgba(245, 192, 68, .45); }
.flw-card.dis .flw-t, .flw-card.dis .flw-ic { opacity: .5; }
.flw-h { display: flex; align-items: center; gap: 9px; padding: 9px 12px 9px 15px; cursor: pointer; }
.flw-h .grip { cursor: grab; color: var(--text-4); font-size: 11px; opacity: 0; flex: none; }
.flw-card:hover .grip, .flw-card.on .grip { opacity: 1; }
.flw-num { flex: none; width: 20px; height: 20px; border-radius: 6px; background: var(--surface-3); border: 1px solid var(--border); color: var(--text-2); font-size: 10.5px; font-weight: 600; display: flex; align-items: center; justify-content: center; font-variant-numeric: tabular-nums; }
.flw-ic { flex: none; width: 26px; height: 26px; border-radius: 8px; border: 1px solid transparent; display: flex; align-items: center; justify-content: center; font-size: 13px; }
.flw-t { flex: 1; min-width: 0; }
.flw-t b { display: block; font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.flw-t small { display: block; color: var(--text-3); font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 1px; }
.flw-chip { flex: none; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border); background: var(--surface-3); color: var(--text-3); font-size: 10px; font-weight: 600; }
.flw-chip.warn { color: var(--warning); border-color: rgba(245, 192, 68, .4); background: var(--warning-soft); }
.flw-chip.type { color: var(--text-2); }
.flw-ops { display: flex; gap: 2px; opacity: 0; flex: none; }
.flw-card:hover .flw-ops, .flw-card.on .flw-ops { opacity: 1; }
.flw-ops button { width: 22px; height: 22px; padding: 0; border: 1px solid var(--border); border-radius: 5px; background: var(--surface-3); color: var(--text-2); font-size: 11px; line-height: 1; }
.flw-ops button:hover { border-color: var(--primary-border); color: var(--primary); }
.flw-ops button.del:hover { border-color: rgba(244, 100, 106, .5); color: var(--fail); }
.flw-ops button:disabled { opacity: .3; pointer-events: none; }
.flw-caret { flex: none; color: var(--text-4); font-size: 10px; width: 12px; text-align: center; }
.flw-b { padding: 2px 14px 14px 15px; border-top: 1px dashed var(--border); }
.flw-b :deep(.pilot-inspector-content) { padding: 10px 2px 2px; }
.flw-lanes { padding: 0 12px 12px 15px; }
.flw-lane { margin-top: 8px; padding: 7px 10px 9px; border-left: 2px solid var(--border-strong); border-radius: 0 10px 10px 0; background: rgba(255, 255, 255, .015); }
.flw-lane.cond { border-color: rgba(140, 194, 240, .55); }
.flw-lane.par { border-color: rgba(63, 210, 127, .5); }
.flw-lane.loop { border-color: rgba(233, 144, 63, .55); }
.flw-lane-h { display: flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 600; color: var(--text-2); padding: 1px 0 6px; }
.flw-lane-h small { color: var(--text-4); font-weight: 400; font-size: 10.5px; }
.flw-lane-h .sp { flex: 1; }
.flw-lane-add { padding: 1px 7px; border: none; border-radius: 5px; background: transparent; color: var(--link); font-size: 10.5px; font-weight: 600; }
.flw-lane-add:hover { background: var(--surface-3); color: var(--primary); }
.flw-branch-add { margin-top: 8px; padding: 4px 10px; border: 1px dashed var(--border-strong); border-radius: 8px; background: transparent; color: var(--text-3); font-size: 11px; font-weight: 600; }
.flw-branch-add:hover { border-color: var(--primary-border); color: var(--primary); background: var(--primary-soft); }
.flw-empty { font-size: 11px; color: var(--text-4); padding: 2px 0 4px; text-align: center; }
.flw-card.mini .flw-h { padding: 7px 10px 7px 13px; }
.flw-card.mini .flw-t b { font-size: 12px; }
.flw-card.mini .flw-ic { width: 22px; height: 22px; font-size: 11px; }
</style>