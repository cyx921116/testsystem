<script setup lang="ts">
/**
 * 脚本库表格（主服务端控制台专用）：按产品分组的表格化管理视图，
 * 替代原来「一行塞下工站/版本/下发/草稿」的紧凑树。每列一件事，长名不再截成谜语。
 * 行操作（下载/导出 Excel/复制/移动/启停/删除）与编辑器里的「⋯」菜单同源，走同一批接口；
 * 「编辑」由外层（FlowsPage）切到编辑器工作台。
 */
import { computed, ref, watch } from "vue";
import { api, apiBlob } from "../../lib/api";
import type { MasterItem, ScriptInfo } from "../../lib/types";
import { data, loadScripts } from "../../stores/data";
import { toast } from "../../stores/toast";
import { confirmDialog } from "../../stores/confirm";
import { downloadBlob, downloadText } from "../../lib/format";
import { fmtTime } from "../format";

const emit = defineEmits<{ open: [script: ScriptInfo]; changed: [] }>();

// ---------- 筛选 ----------
const search = ref("");
const productFilter = ref("*");
const stationFilter = ref("*");
const statusFilter = ref<"all" | "enabled" | "disabled" | "draft">("all");

const productOptions = computed(() => data.master.products.map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
const stationOptions = computed(() => [...new Set(data.scripts.map((item) => item.station_code || ""))].sort());

interface ScriptGroup {
  code: string;
  name: string;
  scripts: ScriptInfo[];
}

const groups = computed<ScriptGroup[]>(() => {
  const byProduct = new Map<string, ScriptInfo[]>();
  data.scripts.forEach((script) => {
    const key = script.product_model || "";
    if (!byProduct.has(key)) byProduct.set(key, []);
    byProduct.get(key)!.push(script);
  });
  const result: ScriptGroup[] = data.master.products
    .filter((item) => item.enabled)
    .map((item) => {
      const scripts = byProduct.get(item.code) || [];
      byProduct.delete(item.code);
      return { code: item.code, name: item.name, scripts };
    });
  const masterLoaded = data.master.products.length > 0;
  byProduct.forEach((scripts, code) => {
    const known = data.master.products.find((item) => item.code === code);
    result.push({ code, name: known ? `${known.name}（已停用）` : masterLoaded ? "不在主数据" : "", scripts });
  });
  return result;
});

const filteredGroups = computed<ScriptGroup[]>(() => {
  const words = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return groups.value
    .map((group) => {
      if (productFilter.value !== "*" && group.code !== productFilter.value) return { ...group, scripts: [] };
      const scripts = group.scripts.filter((script) => {
        if (statusFilter.value === "enabled" && !script.enabled) return false;
        if (statusFilter.value === "disabled" && script.enabled) return false;
        if (statusFilter.value === "draft" && !script.has_draft) return false;
        if (stationFilter.value !== "*" && (script.station_code || "") !== stationFilter.value) return false;
        const text = [group.code, group.name, script.name, script.station_code, script.uid, `v${script.version}`].join(" ").toLowerCase();
        return words.every((word) => text.includes(word));
      });
      scripts.sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""));
      return { ...group, scripts };
    })
    .filter((group) => group.scripts.length);
});

const matchesCount = computed(() => filteredGroups.value.reduce((sum, group) => sum + group.scripts.length, 0));
const draftCount = computed(() => data.scripts.filter((item) => item.has_draft).length);

function resetFilters() {
  search.value = "";
  productFilter.value = "*";
  stationFilter.value = "*";
  statusFilter.value = "all";
}

// ---------- 分组折叠 ----------
const collapsed = ref<Set<string>>(new Set());
function toggleGroup(group: ScriptGroup) {
  const next = new Set(collapsed.value);
  if (next.has(group.code)) next.delete(group.code);
  else next.add(group.code);
  collapsed.value = next;
}
watch(search, (keyword) => {
  if (keyword.trim()) collapsed.value = new Set();
});

// ---------- 行操作菜单 ----------
const menuId = ref<number | null>(null);
function toggleMenu(scriptId: number) {
  menuId.value = menuId.value === scriptId ? null : scriptId;
}
function closeMenu() {
  menuId.value = null;
}

function safeFileName(name: string) {
  return name.replace(/[\\/:*?"<>|]/g, "_").trim() || "flow";
}

async function downloadScript(script: ScriptInfo) {
  closeMenu();
  try {
    const full = await api<ScriptInfo>(`/api/scripts/${script.id}`);
    downloadText(`${safeFileName(script.name)}-v${full.version}.json`, JSON.stringify(full.definition, null, 2));
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

const exportingExcel = ref(false);
async function exportScriptExcel(script: ScriptInfo) {
  closeMenu();
  if (exportingExcel.value) return;
  exportingExcel.value = true;
  try {
    const blob = await apiBlob(`/api/scripts/${script.id}/export-table`);
    downloadBlob(`${safeFileName(script.name)}-v${script.version}.xlsx`, blob);
    toast("已导出 Excel 表格", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    exportingExcel.value = false;
  }
}

/** 复制为新流程：以当前内容（草稿优先，没有草稿用正式版本）新建一份未发布流程。 */
async function duplicateScript(script: ScriptInfo) {
  closeMenu();
  try {
    const full = await api<ScriptInfo>(`/api/scripts/${script.id}`);
    const definition = { ...(full.draft?.definition as Record<string, unknown> | null ?? full.definition as Record<string, unknown>) };
    definition.name = `${script.name}（副本）`;
    const saved = await api<ScriptInfo>("/api/scripts", { method: "POST", body: { definition } });
    toast(`已复制为「${saved.name}」（未发布草稿）`, "success");
    await loadScripts();
    emit("changed");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function toggleEnabled(script: ScriptInfo) {
  closeMenu();
  try {
    if (script.enabled) {
      await api(`/api/scripts/${script.id}/disable`, { method: "POST" });
      toast(`流程「${script.name}」已停用，历史报告保留快照`, "success");
    } else {
      await api(`/api/scripts/${script.id}/enable`, { method: "POST" });
      toast(`流程「${script.name}」已重新启用，正在下发到各终端`, "success");
    }
    await loadScripts();
    emit("changed");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function removeScript(script: ScriptInfo) {
  closeMenu();
  const ok = await confirmDialog({
    title: "删除测试流程？",
    message: `所属产品：${script.product_model || "未关联产品"}\n流程名称：${script.name}\n`
      + "删除后将从流程库移除，执行台/老化无法再选用它（历史运行与报告保留脚本快照，不受影响）。此操作不可撤销。",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/scripts/${script.id}`, { method: "DELETE" });
    toast(result.message, "success");
    await loadScripts();
    emit("changed");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// ---------- 移动到产品/工站 ----------
const moveOpen = ref(false);
const moving = ref(false);
const moveTarget = ref<ScriptInfo | null>(null);
const moveProduct = ref("");
const moveStation = ref("");

function stationCompatibleWith(stationCode: string, productCode: string) {
  const known = data.master.stations.find((item) => item.code === stationCode);
  return !known?.product_model || known.product_model === productCode ? stationCode : "";
}

function openMove(script: ScriptInfo) {
  closeMenu();
  moveTarget.value = script;
  moveProduct.value = script.product_model || "";
  moveStation.value = stationCompatibleWith(script.station_code || "", script.product_model || "");
  moveOpen.value = true;
}

const moveProductOptions = computed(() => data.master.products.map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
const moveStationOptions = computed(() => {
  const product = moveProduct.value;
  const compatible = data.master.stations.filter((item) => !product || !item.product_model || item.product_model === product);
  const options = [{ value: "", label: "不限工站" }];
  options.push(...compatible.filter((item) => item.enabled).map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));
  const current = moveStation.value;
  if (current && !options.some((option) => option.value === current)) {
    const known: MasterItem | undefined = data.master.stations.find((item) => item.code === current);
    options.push({ value: current, label: `${current} · ${known ? `${known.name}（${known.enabled ? "不适用于当前产品" : "已停用"}）` : "不在主数据"}` });
  }
  return options;
});

watch(moveProduct, (product) => {
  const station = data.master.stations.find((item) => item.code === moveStation.value);
  if (station?.product_model && station.product_model !== product) moveStation.value = "";
});

async function confirmMove() {
  const target = moveTarget.value;
  if (!target || moving.value) return;
  const product = moveProduct.value;
  const station = moveStation.value;
  if (!product) {
    toast("请选择目标产品型号", "error");
    return;
  }
  if (product === (target.product_model || "") && station === (target.station_code || "")) {
    moveOpen.value = false;
    toast("流程归属未变化");
    return;
  }
  moving.value = true;
  try {
    const result = await api<{ message: string }>(`/api/scripts/${target.id}/move`, {
      method: "POST",
      body: {
        product_model: product,
        station_code: station,
        expected_version: target.version,
        expected_draft_at: target.draft_saved_at ?? target.draft?.saved_at ?? "",
      },
    });
    moveOpen.value = false;
    toast(result.message, "success");
    await loadScripts();
    emit("changed");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    moving.value = false;
  }
}

// ---------- 展示辅助 ----------
function versionBadges(script: ScriptInfo): { text: string; cls: string; title?: string }[] {
  const badges: { text: string; cls: string; title?: string }[] = [];
  if (!script.published) {
    badges.push({ text: "未发布", cls: "is-draft" });
    badges.push({ text: "草稿编辑中", cls: "is-muted" });
    return badges;
  }
  badges.push({ text: `v${script.version} 正式`, cls: "is-live" });
  if (script.has_draft) {
    badges.push({
      text: script.draft_outdated ? "草稿 · 正式版已更新" : "草稿待发布",
      cls: "is-draft",
      title: script.draft_saved_at ? `草稿保存于 ${fmtTime(script.draft_saved_at)}` : undefined,
    });
  }
  return badges;
}

const distPct = (script: ScriptInfo) =>
  script.distribution?.total ? Math.round((script.distribution.synced / script.distribution.total) * 100) : 0;
</script>

<template>
  <div class="lib-table-wrap">
    <div class="lib-toolbar">
      <input v-model="search" class="input lib-search" placeholder="搜索名称 / 工站 / UID…" spellcheck="false" aria-label="搜索流程">
      <select v-model="productFilter" class="input input-sm" aria-label="按产品筛选">
        <option value="*">全部产品</option>
        <option v-for="option in productOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
      </select>
      <select v-model="stationFilter" class="input input-sm" aria-label="按工站筛选">
        <option value="*">全部工站</option>
        <option v-for="code in stationOptions" :key="code" :value="code">{{ code || "不限工站" }}</option>
      </select>
      <div class="lib-status" role="group" aria-label="流程状态筛选">
        <button type="button" :class="{ active: statusFilter === 'all' }" @click="statusFilter = 'all'">全部</button>
        <button type="button" :class="{ active: statusFilter === 'enabled' }" @click="statusFilter = 'enabled'">启用</button>
        <button type="button" :class="{ active: statusFilter === 'disabled' }" @click="statusFilter = 'disabled'">停用</button>
        <button type="button" :class="{ active: statusFilter === 'draft' }" @click="statusFilter = 'draft'">有草稿</button>
      </div>
      <span class="lib-spacer" />
      <span class="lib-count"><span class="num">{{ matchesCount }}</span> 条<span v-if="draftCount"> · <span class="num">{{ draftCount }}</span> 条有草稿</span></span>
      <button class="text-button" type="button" @click="resetFilters">重置筛选</button>
    </div>

    <div class="lib-table-card">
      <table class="lib-table">
        <thead>
          <tr>
            <th class="col-name">流程名称</th>
            <th class="col-station">工站</th>
            <th class="col-version">版本状态</th>
            <th class="col-num">项数</th>
            <th class="col-dist">下发进度</th>
            <th class="col-time">最近修改</th>
            <th class="col-ops">操作</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="group in filteredGroups" :key="group.code">
            <tr class="group-row">
              <td colspan="7">
                <button type="button" class="g-head" @click="toggleGroup(group)">
                  <span class="g-chev" :class="{ open: !collapsed.has(group.code) }">▶</span>
                  <span class="g-code mono">{{ group.code || "未关联产品" }}</span>
                  <span class="g-name">{{ group.name }}</span>
                  <span class="count-badge">{{ group.scripts.length }} 条</span>
                  <span v-if="group.scripts.some((item) => item.has_draft)" class="badge badge-warning g-drafts">
                    {{ group.scripts.filter((item) => item.has_draft).length }} 条有草稿
                  </span>
                </button>
              </td>
            </tr>
            <template v-if="!collapsed.has(group.code)">
              <tr v-for="script in group.scripts" :key="script.id" class="flow-row" :class="{ disabled: !script.enabled }">
                <td class="col-name">
                  <button type="button" class="flow-name" :title="`编辑「${script.name}」`" @click="emit('open', script)">{{ script.name }}</button>
                  <span class="flow-uid mono">{{ script.uid }}</span>
                </td>
                <td class="col-station">
                  <span class="chip mono">{{ script.station_code || "—" }}</span>
                </td>
                <td class="col-version">
                  <span
                    v-for="badge in versionBadges(script)"
                    :key="badge.text"
                    class="v-badge"
                    :class="badge.cls"
                    :title="badge.title"
                  >{{ badge.text }}</span>
                </td>
                <td class="col-num num">{{ script.step_count ?? "…" }}</td>
                <td class="col-dist">
                  <div class="dist-cell">
                    <span class="num dist-text">{{ script.distribution?.total ? `${script.distribution.synced}/${script.distribution.total}` : "—" }}</span>
                    <span v-if="script.distribution?.total" class="progress" :class="{ bad: script.distribution.synced < script.distribution.total }">
                      <i :style="{ width: `${distPct(script)}%` }" />
                    </span>
                  </div>
                </td>
                <td class="col-time num">{{ script.updated_at ? fmtTime(script.updated_at) : "—" }}</td>
                <td class="col-ops">
                  <div class="ops">
                    <button class="btn btn-small" type="button" @click="emit('open', script)">编辑</button>
                    <button class="btn btn-small btn-ghost ops-more" type="button" title="更多操作" @click="toggleMenu(script.id)">⋯</button>
                    <div v-if="menuId === script.id" class="ops-menu" @click.stop>
                      <button type="button" @click="downloadScript(script)">下载 JSON</button>
                      <button type="button" @click="exportScriptExcel(script)">导出 Excel（仅 v1）</button>
                      <button type="button" @click="duplicateScript(script)">复制为新流程</button>
                      <button type="button" @click="openMove(script)">移动到产品/工站…</button>
                      <button type="button" @click="toggleEnabled(script)">{{ script.enabled ? "停用" : "启用" }}</button>
                      <button type="button" class="danger" @click="removeScript(script)">删除</button>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </template>
          <tr v-if="!filteredGroups.length">
            <td colspan="7" class="empty-row">没有匹配的流程，可重置筛选或新建</td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 移动到产品/工站 -->
    <div v-if="moveOpen" class="move-scrim" @click="!moving && (moveOpen = false)">
      <div class="move-card" @click.stop>
        <h3>移动到产品/工站</h3>
        <p class="move-sub">「{{ moveTarget?.name }}」当前：{{ moveTarget?.product_model || "未关联产品" }} / {{ moveTarget?.station_code || "不限工站" }}</p>
        <div class="field">
          <label for="move-product">目标产品型号</label>
          <select id="move-product" v-model="moveProduct" class="input">
            <option v-for="option in moveProductOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </div>
        <div class="field">
          <label for="move-station">绑定工站</label>
          <select id="move-station" v-model="moveStation" class="input">
            <option v-for="option in moveStationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </div>
        <div class="move-actions">
          <button class="btn btn-ghost" type="button" :disabled="moving" @click="moveOpen = false">取消</button>
          <button class="btn btn-primary" type="button" :disabled="moving" @click="confirmMove">{{ moving ? "移动中…" : "移动并下发" }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.lib-toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.lib-search { flex: 1 1 220px; max-width: 360px; }
.lib-spacer { flex: 1; }
.lib-count { color: var(--text-3); font-size: 12px; white-space: nowrap; }
.lib-status { display: inline-flex; background: var(--input-bg); border: 1px solid var(--border-strong); border-radius: 8px; padding: 2px; gap: 2px; }
.lib-status button { border: none; background: transparent; color: var(--text-3); font: inherit; font-size: 12px; font-weight: 600; padding: 3px 12px; border-radius: 6px; cursor: pointer; }
.lib-status button.active { background: var(--surface); color: var(--primary-strong); }

.lib-table-card { border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--panel-bg, var(--surface)); overflow: hidden; }
.lib-table { width: 100%; border-collapse: collapse; }
.lib-table th {
  text-align: left; padding: 8px 12px; font-size: 11px; font-weight: 600; color: var(--text-3);
  background: rgba(11, 20, 38, .6); border-bottom: 1px solid var(--border); white-space: nowrap;
}
.lib-table td { padding: 9px 12px; border-bottom: 1px solid var(--border); font-size: 12.5px; vertical-align: middle; }
.flow-row:hover td { background: rgba(96, 156, 255, .05); }
.flow-row.disabled td { opacity: .45; }
.group-row td { background: rgba(11, 20, 38, .85); padding: 6px 12px; }
.g-head { display: inline-flex; align-items: center; gap: 9px; background: none; border: none; color: var(--text); cursor: pointer; font: inherit; padding: 0; }
.g-chev { color: var(--text-3); font-size: 10px; display: inline-block; transition: transform .15s; }
.g-chev.open { transform: rotate(90deg); }
.g-code { font-weight: 700; font-size: 12.5px; color: var(--primary-strong); }
.g-name { font-size: 12px; color: var(--text-2); }
.g-drafts { margin-left: 4px; }

.flow-name { background: none; border: none; color: var(--text); font: inherit; font-weight: 600; cursor: pointer; padding: 0; }
.flow-name:hover { color: var(--primary-strong); }
.flow-uid { margin-left: 8px; font-size: 10.5px; color: var(--text-4); }

.v-badge { display: inline-flex; align-items: center; height: 20px; padding: 0 8px; border-radius: 6px; font-size: 11px; font-weight: 700; margin-right: 6px; white-space: nowrap; }
.v-badge.is-live { background: rgba(52, 211, 153, .13); color: #6ee7b7; }
.v-badge.is-draft { background: rgba(139, 92, 246, .14); color: #c4b5fd; }
.v-badge.is-muted { background: var(--surface-3); color: var(--text-3); font-weight: 600; }

.dist-cell { display: flex; align-items: center; gap: 8px; }
.dist-text { font-size: 11.5px; color: var(--text-2); min-width: 34px; }
.dist-cell .progress { width: 90px; height: 4px; border-radius: 3px; background: rgba(96, 156, 255, .14); overflow: hidden; }
.dist-cell .progress i { display: block; height: 100%; border-radius: 3px; background: linear-gradient(90deg, var(--primary), var(--accent)); }
.dist-cell .progress.bad i { background: linear-gradient(90deg, var(--warning), var(--fail)); }

.updated, .col-time { color: var(--text-3); font-size: 11.5px; white-space: nowrap; }
.ops { display: flex; align-items: center; gap: 4px; justify-content: flex-end; position: relative; }
.ops-more { padding: 0 8px; }
.ops-menu {
  position: absolute; right: 0; top: calc(100% + 4px); z-index: 30;
  min-width: 190px; padding: 5px;
  background: var(--surface-2); border: 1px solid var(--border-strong); border-radius: 8px;
  box-shadow: 0 12px 32px rgba(0, 0, 0, .5); display: flex; flex-direction: column;
}
.ops-menu button { border: none; background: none; color: var(--text-2); text-align: left; font-size: 12.5px; padding: 7px 10px; border-radius: 6px; cursor: pointer; white-space: nowrap; }
.ops-menu button:hover { background: rgba(96, 156, 255, .1); color: var(--text); }
.ops-menu button.danger { color: var(--fail); }
.ops-menu button.danger:hover { background: rgba(251, 113, 133, .12); }

.empty-row { padding: 26px 12px; text-align: center; color: var(--text-4); }

.move-scrim { position: fixed; inset: 0; z-index: 120; background: rgba(3, 6, 10, .7); backdrop-filter: blur(3px); display: flex; align-items: flex-start; justify-content: center; padding-top: 14vh; }
.move-card { width: 480px; max-width: 94vw; background: var(--surface-2); border: 1px solid var(--border-strong); border-radius: 12px; padding: 18px 20px; box-shadow: 0 16px 40px rgba(0, 0, 0, .55); }
.move-card h3 { font-size: 14.5px; margin-bottom: 4px; }
.move-sub { color: var(--text-3); font-size: 12px; margin: 0 0 12px; }
.move-card .field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 10px; }
.move-card .field label { font-size: 12px; color: var(--text-2); font-weight: 600; }
.move-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }

@media (max-width: 1100px) {
  .col-time, .col-num { display: none; }
}
</style>
