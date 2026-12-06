<script setup lang="ts">
/** 画布节点渲染：按节点类型展示名称、摘要与连接桩（Handle），选中态高亮。 */
import { computed } from "vue";
import { Handle, Position } from "@vue-flow/core";
import type { PilotNodeData } from "./graph";
import type { Action } from "./types";
import type { FrameSpec } from "../lib/types";
import { protocolLabel } from "../lib/constants";
import { commItems } from "../stores/commItems";
import { actionLabels, nodeLabels } from "./types";

/** 自定义画布节点：按节点类型渲染摘要信息（测试项动作、条件分支计数、并行分支等）。 */
const props = defineProps<{ data: PilotNodeData; selected?: boolean }>();

function actionSummary(action: Action): string {
  if (["request", "send"].includes(action.type)) {
    const mode = String(action.send_mode || "config");
    if (mode === "frame") return `结构化帧 · ${(action.frame as FrameSpec | undefined)?.fields?.length || 0} 个字段`;
    return mode === "config" ? String(action.data ?? "") : `${mode} · ${String(action.data ?? "")}`;
  }
  if (action.type === "assert") return `${String(action.actual ?? "")} ${String(action.operator)} ${String(action.expected ?? "")}`;
  if (action.type === "execute") return String(action.operation ?? "");
  if (action.type === "set") return `${String(action.variable)} = ${String(action.value)}`;
  if (action.type === "extract") return `${String(action.variable ?? "")} ← /${String(action.pattern ?? "")}/`;
  if (action.type === "print") return `${String(action.label || action.value || "")}`;
  if (action.type === "sleep") return `${String(action.duration_ms)} ms`;
  if (action.type === "flash") return `烧录 ${String(action.firmware || "未选择固件")}`;
  if (action.type === "confirm") return String(action.message || "（未填提示文字）");
  if (action.type === "input") return `${String(action.variable || "?")} ← 员工输入`;
  if (String(action.receive_mode || "config") === "fields") return `按字段拆分 → ${String(action.save_as ?? "")}`;
  return String(action.save_as ?? action.type);
}

const ast = computed(() => props.data.ast!);
/** 测试项选用的自定义通讯项显示名（如“串口-主板”）；没选或已删除时为空。 */
const commLabel = computed(() => {
  const name = ast.value.comm;
  return name ? commItems.items.find((item) => item.name === name)?.label || name : "";
});
</script>

<template>
  <div v-if="data.kind === 'join'" class="pilot-join">
    <Handle type="target" :position="Position.Top" />
    JOIN
    <Handle type="source" :position="Position.Bottom" />
  </div>
  <div v-else class="pilot-rf-node" :class="[`pilot-rf-${ast.type}`, { selected }]">
    <Handle type="target" :position="Position.Top" />
    <div class="pilot-rf-heading">
      <span>{{ nodeLabels[ast.type] }}</span>
      <strong>{{ ast.name }}</strong>
      <small>{{ ast.id }}</small>
    </div>
    <div v-if="ast.type === 'test'" class="pilot-rf-body">
      <span>{{ protocolLabel(ast.protocol) }}<template v-if="commLabel"> · {{ commLabel }}</template> · {{ ast.timeout_ms }} ms · 重试 {{ ast.retries }}</span>
      <div class="pilot-rf-actions">
        <code v-for="(action, index) in (ast.actions || []).slice(0, 3)" :key="index">{{ index + 1 }}. {{ actionLabels[action.type] }} · {{ actionSummary(action) }}</code>
        <small v-if="(ast.actions || []).length > 3">另 {{ ast.actions!.length - 3 }} 个动作</small>
      </div>
    </div>
    <div v-if="ast.type === 'condition'" class="pilot-rf-body">
      <code>{{ String(ast.condition?.actual) }} {{ ast.condition?.operator }} {{ String(ast.condition?.expected) }}</code>
      <div class="branch-labels"><span>TRUE {{ ast.then?.length || 0 }}</span><span>FALSE {{ ast.else?.length || 0 }}</span></div>
    </div>
    <div v-if="ast.type === 'parallel'" class="pilot-rf-body">
      <span>{{ ast.branches?.length || 0 }} 路并行 · 最多 {{ ast.max_workers }} 个工作线程</span>
      <div class="branch-labels"><span v-for="branch in ast.branches" :key="branch.id">{{ branch.name }}</span></div>
    </div>
    <div v-if="ast.type === 'loop'" class="pilot-rf-body">
      <span>{{ ast.mode === "count" ? `COUNT ${ast.count} 次` : `WHILE ${String(ast.condition?.actual)} ${ast.condition?.operator} ${String(ast.condition?.expected)}` }}</span>
      <small>上限 {{ ast.max_iterations }} · {{ ast.break_on_fail ? "失败中断" : "失败继续" }}</small>
    </div>
    <div v-if="ast.type === 'subflow'" class="pilot-rf-body">
      <code>CALL {{ ast.subflow }}</code>
      <small>{{ Object.keys(ast.inputs || {}).length }} 个输入变量</small>
    </div>
    <div class="pilot-rf-fail" :class="ast.on_fail">FAIL {{ ast.on_fail === "stop" ? "停止后续" : "继续" }}</div>
    <Handle type="source" :position="Position.Bottom" />
  </div>
</template>

<style>
/* 节点样式不 scoped：画布节点由 Vue Flow 渲染到库内部容器 */
.pilot-rf-node { width: 250px; min-height: 120px; border: 1px solid var(--border-strong); border-top: 3px solid var(--primary); border-radius: 8px; background: var(--surface); box-shadow: 0 5px 15px rgba(0, 0, 0, .35); color: var(--text); }
.pilot-rf-node.selected { border-color: var(--primary); box-shadow: 0 0 0 3px color-mix(in srgb, var(--primary) 22%, transparent), 0 0 18px color-mix(in srgb, var(--primary) 25%, transparent); }
.pilot-rf-condition { border-top-color: var(--warning); }
.pilot-rf-parallel { border-top-color: var(--running); }
.pilot-rf-loop { border-top-color: var(--accent); }
.pilot-rf-subflow { border-top-color: var(--pass); }
.pilot-rf-heading { padding: 10px 12px 8px; }
.pilot-rf-heading > span { display: block; margin-bottom: 4px; color: var(--text-3); font-size: 10px; font-weight: 700; letter-spacing: .5px; }
.pilot-rf-heading strong { display: block; font-size: 13px; }
.pilot-rf-heading small { display: block; margin-top: 3px; color: var(--text-3); font: 10px var(--mono); overflow-wrap: anywhere; }
.pilot-rf-body { padding: 8px 12px; border-top: 1px solid var(--border); color: var(--text-2); font-size: 11px; }
.pilot-rf-body > small { display: block; margin-top: 6px; color: var(--text-3); font-size: 10px; }
.pilot-rf-body code { display: block; overflow: hidden; color: var(--text-2); font: 10px/1.5 var(--mono); text-overflow: ellipsis; white-space: nowrap; }
.pilot-rf-actions { display: grid; gap: 4px; margin-top: 7px; }
.pilot-rf-actions code { padding: 4px 5px; border-radius: 3px; background: var(--surface-2); }
.branch-labels { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
.branch-labels span { padding: 3px 5px; border-radius: 3px; color: var(--text-2); background: var(--surface-3); font-size: 10px; }
.pilot-rf-fail { padding: 6px 12px; color: var(--warning); background: var(--warning-soft); font-size: 10px; border-radius: 0 0 8px 8px; }
.pilot-rf-fail.stop { color: var(--fail); background: var(--fail-soft); }
.pilot-join { display: grid; place-items: center; width: 76px; height: 38px; border: 1px dashed var(--border-strong); border-radius: 19px; color: var(--text-2); background: var(--surface); font: 700 9px var(--mono); }
</style>
