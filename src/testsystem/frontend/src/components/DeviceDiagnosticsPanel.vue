<script setup lang="ts">
/**
 * 人工交互弹窗里的「设备诊断状态」面板：把「设备操控 → 设备诊断」页的所有变量当前状态
 * 集中展示在弹窗里，由操作员对照判断后决定确认 / 输入 / 重测 / 终止。
 *
 * 数据来自后端随交互描述下发的 diagnostics 快照（弹窗等待期间每秒刷新一次）：
 * 基本控制 8 项（开关 + 滑条实时值）、状态监测 8 项（限位 / 探针 / 急停 / 上盖）、
 * 设备信息 3 项（温度 / 信号强度）。变量定义与设备诊断页共用 lib/deviceDiagnostics.ts。
 */
import { computed } from "vue";
import {
  DIAG_CONTROLS, DIAG_INFOS, DIAG_MONITORS, diagMonitorState,
} from "../lib/deviceDiagnostics";
import type { DiagnosticSnapshot, DiagControlDef, DiagMonitorDef, DiagInfoDef } from "../lib/deviceDiagnostics";

const props = defineProps<{ diagnostics: DiagnosticSnapshot }>();

const hasData = computed(() => props.diagnostics.status != null || props.diagnostics.diag != null);

const updatedText = computed(() => {
  const raw = props.diagnostics.updated_at;
  if (!raw) return "";
  const date = new Date(raw);
  return Number.isNaN(date.getTime()) ? raw : date.toLocaleTimeString("zh-CN", { hour12: false });
});

function controlState(c: DiagControlDef): "on" | "off" | "unknown" {
  const value = c.state(props.diagnostics);
  if (value === undefined || value === null) return "unknown";
  return Boolean(value) ? "on" : "off";
}

function controlText(c: DiagControlDef): string {
  const state = controlState(c);
  if (state === "unknown") return "—";
  return state === "on" ? "开" : "关";
}

function controlLive(c: DiagControlDef): string {
  const value = c.live?.(props.diagnostics);
  return value === undefined || value === null ? "" : `${value}${c.unit || ""}`;
}

function monitorState(m: DiagMonitorDef): "on" | "off" | "unknown" {
  return diagMonitorState(m.value(props.diagnostics));
}

function monitorText(m: DiagMonitorDef): string {
  const state = monitorState(m);
  if (state === "unknown") return "—";
  if (state === "on") return m.danger ? "已触发" : "触发";
  return m.danger ? "正常" : "未触发";
}

function infoText(info: DiagInfoDef): string {
  const value = info.value(props.diagnostics);
  return value === undefined || value === null || value === "" ? "—" : `${value}${info.unit}`;
}
</script>

<template>
  <section class="diag-status" aria-label="设备诊断状态">
    <div class="diag-status-head">
      <strong>设备诊断状态</strong>
      <span v-if="updatedText" class="diag-status-time">更新于 {{ updatedText }}</span>
    </div>
    <p v-if="diagnostics.error" class="diag-status-error">{{ diagnostics.error }}</p>
    <template v-if="hasData">
      <div class="diag-status-group">
        <span class="diag-status-title">基本控制</span>
        <div class="diag-status-grid">
          <div v-for="c in DIAG_CONTROLS" :key="c.key" class="diag-status-item" :title="c.hint">
            <span class="diag-status-label">{{ c.label }}</span>
            <span class="diag-status-value">
              <small class="diag-status-state" :class="{ on: controlState(c) === 'on' }">
                <i class="diag-status-dot" />{{ controlText(c) }}
              </small>
              <strong v-if="controlLive(c)" class="diag-status-live">{{ controlLive(c) }}</strong>
            </span>
          </div>
        </div>
      </div>
      <div class="diag-status-group">
        <span class="diag-status-title">状态监测</span>
        <div class="diag-status-grid">
          <div v-for="m in DIAG_MONITORS" :key="m.key" class="diag-status-item" :title="m.hint">
            <span class="diag-status-label">{{ m.label }}</span>
            <small
              class="diag-status-state"
              :class="{ on: monitorState(m) === 'on', danger: m.danger && monitorState(m) === 'on' }"
            >
              <i class="diag-status-dot" />{{ monitorText(m) }}
            </small>
          </div>
        </div>
      </div>
      <div class="diag-status-group">
        <span class="diag-status-title">设备信息</span>
        <div class="diag-status-grid">
          <div v-for="info in DIAG_INFOS" :key="info.key" class="diag-status-item" :title="info.hint">
            <span class="diag-status-label">{{ info.label }}</span>
            <strong class="diag-status-live">{{ infoText(info) }}</strong>
          </div>
        </div>
      </div>
    </template>
    <p v-else-if="!diagnostics.error" class="diag-status-empty">正在读取设备诊断状态…</p>
  </section>
</template>

<style scoped>
.diag-status { margin-top: 14px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--input-bg); }
.diag-status-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.diag-status-head strong { color: var(--text-2); font-size: 12.5px; }
.diag-status-time { color: var(--text-3); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.diag-status-error { margin: 0 0 8px; color: var(--warning); font-size: 11.5px; line-height: 1.5; word-break: break-word; }
.diag-status-empty { margin: 0; color: var(--text-3); font-size: 11.5px; }
.diag-status-group + .diag-status-group { margin-top: 9px; padding-top: 8px; border-top: 1px dashed var(--border); }
.diag-status-title { display: block; margin-bottom: 5px; color: var(--text-3); font-size: 10.5px; letter-spacing: .04em; }
.diag-status-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(150px, 100%), 1fr)); gap: 5px 8px; }
.diag-status-item { display: flex; align-items: center; justify-content: space-between; gap: 6px; min-width: 0; padding: 4px 6px; border-radius: 5px; background: rgba(255, 255, 255, .025); font-size: 11.5px; }
.diag-status-label { color: var(--text-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.diag-status-value { display: inline-flex; align-items: center; gap: 5px; flex: none; }
.diag-status-state { display: inline-flex; align-items: center; gap: 4px; color: var(--text-3); font-size: 11px; white-space: nowrap; }
.diag-status-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--border-strong); }
.diag-status-state.on { color: var(--primary-strong); }
.diag-status-state.on .diag-status-dot { background: var(--primary); }
.diag-status-state.on.danger { color: var(--fail); }
.diag-status-state.on.danger .diag-status-dot { background: var(--fail); }
.diag-status-live { color: var(--text); font-family: var(--font-mono); font-size: 11px; font-weight: 600; white-space: nowrap; }
</style>
