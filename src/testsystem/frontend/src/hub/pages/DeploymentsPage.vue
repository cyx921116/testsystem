<script setup lang="ts">
/**
 * 工站部署（主服务端控制台）：流程下发与终端同步状态，按工站聚合。
 * - 「按工站」：每张工站卡片 = 该站绑定的流程 + 该站的终端，一眼看出哪个工位缺哪个版本；
 * - 「按流程」：以流程为行，看每条流程的下发进度与未同步终端；
 * - 明细进抽屉（终端的别名 / 主机 / App 版本 / 同步态 / 上次在线），不再整页平铺；
 * - 「发布中心」把有草稿的流程批量「发布并下发」。
 * 同步判定口径：终端主数据游标 ≥ 服务端最新 revision 即「已同步最新」；离线终端上线后自动补齐。
 */
import { computed, onBeforeUnmount, ref } from "vue";
import { api } from "../../lib/api";
import type { MasterItem, ScriptInfo } from "../../lib/types";
import { data, loadScripts, loadMasterData } from "../../stores/data";
import { toast } from "../../stores/toast";
import AppModal from "../../components/AppModal.vue";
import Icon from "../Icon.vue";

/** GET /api/hub/live 里的一台终端（hub/live.py build_live）。 */
interface LiveTerminal {
  device_pk: number;
  station_code: string;
  name: string;
  site_code: string;
  device_id: string;
  app_version: string;
  enabled: boolean;
  online: boolean;
  state: string;
  last_seen_at: string;
  last_seen_s: number;
  master_cursor: number;
  latest_revision: number;
  synced: boolean;
}

interface LiveOverview {
  supported: boolean;
  latest_revision: number;
  terminals: LiveTerminal[];
  summary: { total: number; enabled: number; online: number; offline: number; synced: number; testing: number; aging: number; debug: number; flash: number; idle: number };
}

const live = ref<LiveOverview | null>(null);
const liveError = ref("");
const loading = ref(false);
const view = ref<"station" | "flow">("station");
const drawerStation = ref<string | null>(null);
const publishOpen = ref(false);
const publishing = ref(false);
const publishRows = ref<{ id: number; name: string; from: number | null; to: string; status: "" | "done" | "failed"; result: string }[]>([]);

let timer: number | undefined;

async function refresh() {
  loading.value = live.value === null;
  try {
    const [overview] = await Promise.all([
      api<LiveOverview>("/api/hub/live"),
      loadScripts(),
      loadMasterData(),
    ]);
    live.value = overview;
    liveError.value = "";
  } catch (error) {
    liveError.value = (error as Error).message;
  } finally {
    loading.value = false;
  }
}

timer = window.setInterval(() => {
  if (!document.hidden) void refresh();
}, 8000);
void refresh();
onBeforeUnmount(() => window.clearInterval(timer));

// ---------- 数据组装 ----------

const stations = computed<MasterItem[]>(() => data.master.stations.filter((item) => item.enabled));
const terminals = computed<LiveTerminal[]>(() => live.value?.terminals ?? []);
const flows = computed<ScriptInfo[]>(() => data.scripts);

/** 有终端报上来、但不在主数据里的工站编号：也占一张卡，避免这些终端在页面上消失 */
const orphanStations = computed(() => {
  const known = new Set(stations.value.map((item) => item.code));
  const codes = [...new Set(terminals.value.map((item) => item.station_code).filter(Boolean))].filter((code) => !known.has(code));
  return codes.map((code) => ({ code, name: "", product_model: "", line: "", spec: "", description: "", source: "", enabled: true } as MasterItem));
});

const stationList = computed(() => [...stations.value, ...orphanStations.value]);

function terminalsOf(code: string): LiveTerminal[] {
  return terminals.value.filter((item) => item.station_code === code);
}
function flowsOf(code: string): ScriptInfo[] {
  return flows.value.filter((item) => item.enabled && item.station_code === code);
}

const stationCards = computed(() =>
  stationList.value.map((station) => {
    const stationTerminals = terminalsOf(station.code);
    const stationFlows = flowsOf(station.code);
    const online = stationTerminals.filter((item) => item.online).length;
    const synced = stationTerminals.filter((item) => item.synced && item.enabled).length;
    const enabledCount = stationTerminals.filter((item) => item.enabled).length || stationTerminals.length;
    return {
      station,
      terminals: stationTerminals,
      flows: stationFlows,
      online,
      synced,
      total: stationTerminals.length,
      enabledCount,
      drafts: stationFlows.filter((item) => item.has_draft).length,
    };
  }),
);

const draftFlows = computed(() => flows.value.filter((item) => item.has_draft));

/** 按流程视图的一行：目标版本 + 全局下发进度 + 未同步终端 */
const flowRows = computed(() =>
  flows.value
    .filter((item) => item.enabled)
    .map((flow) => {
      const unsynced = terminals.value.filter((item) => !item.synced || !item.enabled);
      return {
        flow,
        unsynced,
      };
    }),
);

const STATE_TEXT: Record<string, string> = {
  idle: "空闲",
  testing: "测试中",
  aging: "老化中",
  debug: "调试中",
  flash: "烧录中",
  offline: "离线",
};

// ---------- 发布中心 ----------

function openPublish() {
  if (!draftFlows.value.length) {
    toast("没有待发布的草稿", "error");
    return;
  }
  publishRows.value = draftFlows.value.map((flow) => ({
    id: flow.id,
    name: flow.name,
    from: flow.published ? flow.version : null,
    to: flow.has_draft ? "草稿" : "",
    status: "",
    result: "",
  }));
  publishOpen.value = true;
}

/** 批量发布：逐条取草稿时间戳（乐观锁），失败不中断其余流程。 */
async function publishAll() {
  if (publishing.value) return;
  publishing.value = true;
  let okCount = 0;
  try {
    for (const row of publishRows.value) {
      if (row.status === "done") continue;
      try {
        const detail = await api<ScriptInfo>(`/api/scripts/${row.id}`);
        if (!detail.has_draft) {
          row.status = "done";
          row.result = "草稿已不存在（别人刚发布或放弃）";
          continue;
        }
        const result = await api<{ message: string }>(
          `/api/scripts/${row.id}/publish?expected_draft_at=${encodeURIComponent(detail.draft?.saved_at ?? "")}`,
          { method: "POST", changeTarget: row.name },
        );
        row.status = "done";
        row.result = result.message;
        okCount += 1;
      } catch (error) {
        row.status = "failed";
        row.result = (error as Error).message;
      }
    }
  } finally {
    publishing.value = false;
  }
  toast(okCount ? `已发布 ${okCount} 条并下发，离线终端上线后自动补齐` : "没有流程发布成功（见逐条结果）", okCount ? "success" : "error");
  await refresh();
}

// ---------- 抽屉 ----------

const drawerOpen = computed(() => drawerStation.value !== null);
function openDrawer(code: string) {
  drawerStation.value = code;
}
function closeDrawer() {
  drawerStation.value = null;
}
const drawer = computed(() => stationCards.value.find((card) => card.station.code === drawerStation.value) ?? null);
</script>

<template>
  <div class="deploy-page">
    <div class="deploy-head">
      <div class="bar-block">
        <span class="dot" :class="{ bad: liveError }" />
        <span class="bar-figure">
          <b class="num">{{ live?.summary.total ?? "…" }}</b> 台终端 ·
          <b class="num" style="color: var(--pass)">{{ live?.summary.online ?? "…" }}</b> 在线 ·
          <b class="num" style="color: var(--pass)">{{ live?.summary.synced ?? "…" }}</b> 已同步最新
        </span>
        <span v-if="liveError" class="badge badge-fail">{{ liveError }}</span>
      </div>
      <div class="head-actions">
        <div class="seg" role="group" aria-label="视图切换">
          <button type="button" :class="{ active: view === 'station' }" @click="view = 'station'">按工站</button>
          <button type="button" :class="{ active: view === 'flow' }" @click="view = 'flow'">按流程</button>
        </div>
        <button class="btn btn-primary btn-small" type="button" @click="openPublish">
          <Icon name="cloud-up" />发布中心
          <span v-if="draftFlows.length" class="badge badge-warning">{{ draftFlows.length }}</span>
        </button>
      </div>
    </div>

    <!-- 按工站 -->
    <div v-if="view === 'station'" class="station-grid">
      <div v-for="card in stationCards" :key="card.station.code" class="panel station-card">
        <div class="sc-head">
          <span class="sc-code mono">{{ card.station.code }}</span>
          <div class="sc-titlebox">
            <div class="sc-title">{{ card.station.name || "（未命名的工站）" }}</div>
            <div class="sc-sub">
              {{ card.station.product_model || "未绑定产品" }}
              <template v-if="card.station.line"> · {{ card.station.line }}</template>
            </div>
          </div>
          <div class="sc-right">
            <div class="num sc-online">
              <span :style="{ color: card.online === card.total ? 'var(--pass)' : 'var(--warning)' }">{{ card.online }}</span>
              <span class="muted">/{{ card.total }}</span> 在线
            </div>
            <div class="sc-sub">已同步最新 {{ card.synced }}/{{ card.enabledCount || card.total }}</div>
          </div>
        </div>
        <div class="sc-flows">
          <div v-for="flow in card.flows" :key="flow.id" class="sc-flow">
            <span class="fname" :title="flow.name">{{ flow.name }}</span>
            <span v-if="!flow.published" class="badge badge-warning">未发布</span>
            <span v-else class="badge badge-pass">v{{ flow.version }}</span>
            <span v-if="flow.has_draft" class="badge badge-warning" title="有草稿待发布">草稿</span>
            <span class="num sc-sync">{{ card.synced }}/{{ card.total }}</span>
            <span class="progress" :class="{ bad: card.synced < card.total }"><i :style="{ width: `${card.total ? Math.round((card.synced / card.total) * 100) : 0}%` }" /></span>
          </div>
          <div v-if="!card.flows.length" class="sc-empty">该工站暂无绑定流程</div>
        </div>
        <div class="sc-terms">
          <span
            v-for="terminal in card.terminals"
            :key="terminal.device_pk"
            class="t-dot"
            :class="terminal.synced && terminal.enabled ? 'ok' : terminal.online ? 'pull' : 'off'"
            :title="`${terminal.name || terminal.device_id} · v${terminal.app_version || '?'} · ${STATE_TEXT[terminal.state] || terminal.state}${terminal.synced ? ' · 已同步' : terminal.online ? ' · 待拉取' : ' · 离线，上线自动补齐'}`"
          >{{ (terminal.name || "?").slice(-2) }}</span>
          <span v-if="!card.terminals.length" class="sc-empty-inline">没有终端接入该工站</span>
        </div>
        <div class="sc-foot">
          <span class="sum">
            <template v-if="card.synced === card.total && card.total">✔ 全部终端已是最新</template>
            <template v-else-if="card.total">{{ card.total - card.synced }} 台待同步<template v-if="card.total - card.online > 0">（{{ card.total - card.online }} 台离线，上线自动补齐）</template></template>
            <template v-else>没有登记终端</template>
          </span>
          <button class="btn btn-small btn-ghost" type="button" @click="openDrawer(card.station.code)">明细 ›</button>
        </div>
      </div>
      <div v-if="!stationCards.length" class="empty-state">还没有工站主数据：先到「产品与工站」里登记</div>
    </div>

    <!-- 按流程 -->
    <div v-else class="panel flow-panel">
      <table class="flow-table">
        <thead>
          <tr>
            <th style="width: 26%">流程</th>
            <th>目标版本</th>
            <th>绑定工站</th>
            <th>下发进度</th>
            <th>未同步终端</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in flowRows" :key="row.flow.id">
            <td>
              <b>{{ row.flow.name }}</b>
              <div class="mono flow-uid">{{ row.flow.uid }}</div>
            </td>
            <td>
              <span v-if="!row.flow.published" class="badge badge-warning">未发布</span>
              <span v-else class="badge badge-pass">v{{ row.flow.version }}</span>
              <span v-if="row.flow.has_draft" class="badge badge-warning">草稿待发布</span>
            </td>
            <td>
              <span class="chip mono">{{ row.flow.station_code || "—" }}</span>
            </td>
            <td>
              <div class="dist-cell">
                <span class="num">{{ row.flow.distribution?.total ? `${row.flow.distribution.synced}/${row.flow.distribution.total}` : "—" }}</span>
                <span v-if="row.flow.distribution?.total" class="progress" :class="{ bad: row.flow.distribution.synced < row.flow.distribution.total }">
                  <i :style="{ width: `${row.flow.distribution.total ? Math.round((row.flow.distribution.synced / row.flow.distribution.total) * 100) : 0}%` }" />
                </span>
              </div>
            </td>
            <td>
              <div class="un-cell">
                <template v-if="row.unsynced.length">
                  <span
                    v-for="terminal in row.unsynced"
                    :key="terminal.device_pk"
                    class="u-chip"
                    :class="terminal.online ? 'pull' : 'off'"
                    :title="`${terminal.name || terminal.device_id} · v${terminal.app_version || '?'} · ${STATE_TEXT[terminal.state] || terminal.state}`"
                  >{{ terminal.name || terminal.device_id }} {{ terminal.online ? "· 待拉取" : "· 离线" }}</span>
                </template>
                <span v-else style="color: var(--pass); font-size: 12px">✔ 全部已同步</span>
              </div>
            </td>
          </tr>
          <tr v-if="!flowRows.length"><td colspan="5" class="empty-row">流程库为空</td></tr>
        </tbody>
      </table>
      <p class="flow-note">下发范围 = 绑定产品的全部启用终端；同步判定 = 终端主数据游标 ≥ 流程版本号。</p>
    </div>

    <!-- 工站明细抽屉 -->
    <div v-if="drawerOpen" class="drawer-scrim" @click="closeDrawer" />
    <aside class="drawer" :class="{ open: drawerOpen }" aria-label="工站明细">
      <div class="drawer-head">
        <span class="sc-code mono">{{ drawer?.station.code }}</span>
        <div class="sc-titlebox">
          <div class="sc-title">{{ drawer?.station.name || "（未命名的工站）" }}</div>
          <div class="sc-sub">{{ drawer?.station.product_model || "未绑定产品" }} · {{ drawer?.total ?? 0 }} 台终端</div>
        </div>
        <button class="btn btn-ghost btn-small" type="button" @click="closeDrawer">✕</button>
      </div>
      <div class="drawer-body" v-if="drawer">
        <h4>绑定流程（{{ drawer.flows.length }}）</h4>
        <div v-for="flow in drawer.flows" :key="flow.id" class="d-row">
          <div class="d-main">
            <b>{{ flow.name }}</b>
            <small>目标 {{ flow.published ? `v${flow.version}` : "未发布" }}{{ flow.has_draft ? " · 有草稿" : "" }}</small>
          </div>
          <span class="d-side">{{ drawer.synced }}/{{ drawer.total }} 已同步</span>
        </div>
        <div v-if="!drawer.flows.length" class="d-empty">该工站暂无绑定流程</div>
        <h4>终端（{{ drawer.terminals.length }}）</h4>
        <div v-for="terminal in drawer.terminals" :key="terminal.device_pk" class="d-row">
          <span class="dot" :class="terminal.synced && terminal.enabled ? '' : terminal.online ? 'is-run' : 'is-warn'" />
          <div class="d-main">
            <b>{{ terminal.name || "（未命名终端）" }}</b>
            <small class="mono">{{ terminal.device_id || "—"}} · v{{ terminal.app_version || "?" }} · {{ STATE_TEXT[terminal.state] || terminal.state }}</small>
          </div>
          <span class="d-side" :style="{ color: terminal.synced && terminal.enabled ? 'var(--pass)' : terminal.online ? 'var(--running)' : 'var(--warning)' }">
            {{ terminal.synced && terminal.enabled ? "✔ 已同步" : terminal.online ? "待拉取" : `离线 · ${terminal.last_seen_s >= 3600 ? `${Math.round(terminal.last_seen_s / 3600)} 小时前` : terminal.last_seen_s >= 60 ? `${Math.round(terminal.last_seen_s / 60)} 分钟前` : "刚刚"}在线` }}
          </span>
        </div>
        <p class="drawer-note">说明：同步状态 = 终端主数据游标 ≥ 服务端最新版本号；离线终端在下次上线时自动拉取补齐。</p>
      </div>
    </aside>

    <!-- 发布中心 -->
    <AppModal :open="publishOpen" title="发布中心" eyebrow="PUBLISH" width="680px" @close="!publishing && (publishOpen = false)">
      <div class="publish-body">
        <p class="publish-hint">以下流程有草稿待发布。发布后版本号 +1，几秒内下发到全部启用终端；离线终端上线后自动补齐。</p>
        <div v-for="row in publishRows" :key="row.id" class="publish-row">
          <div class="d-main">
            <b>{{ row.name }}</b>
            <small>
              <template v-if="row.from !== null">正式 v{{ row.from }}</template>
              <template v-else>未发布</template>
              → 草稿
            </small>
          </div>
          <span class="import-result" :class="row.status">{{ row.result || (row.status === "done" ? "已发布" : "待发布") }}</span>
        </div>
        <div class="publish-scope">发布范围：绑定产品的全部启用终端（<b class="num">{{ live?.summary.enabled ?? "…" }}</b> 台），离线终端上线后自动补齐。</div>
      </div>
      <template #footer>
        <button class="text-button" type="button" :disabled="publishing" @click="publishOpen = false">仅保存草稿</button>
        <button class="btn btn-primary" type="button" :disabled="publishing" @click="publishAll">{{ publishing ? "发布中…" : `发布并下发 ${publishRows.filter((row) => row.status !== "done").length} 条` }}</button>
      </template>
    </AppModal>
  </div>
</template>

<style scoped>
.deploy-page { display: flex; flex-direction: column; gap: 12px; }
.deploy-head {
  display: flex; align-items: center; flex-wrap: wrap; gap: 8px 16px;
  padding: 10px 14px;
  border: 1px solid var(--border); border-radius: var(--radius-lg);
  background: var(--panel-bg, var(--surface));
}
.head-actions { margin-left: auto; display: flex; align-items: center; gap: 8px; }
.seg { display: inline-flex; background: var(--input-bg); border: 1px solid var(--border-strong); border-radius: 8px; padding: 2px; gap: 2px; }
.seg button { border: none; background: transparent; color: var(--text-3); font: inherit; font-size: 12px; font-weight: 600; padding: 4px 14px; border-radius: 6px; cursor: pointer; }
.seg button.active { background: var(--surface); color: var(--primary-strong); }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--pass); }
.dot.bad { background: var(--fail); }
.dot.is-run { background: var(--running); }
.dot.is-warn { background: var(--warning); }
.muted { color: var(--text-4); }

.station-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(420px, 100%), 1fr)); gap: 12px; }
.station-card { border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--panel-bg, var(--surface)); overflow: hidden; }
.sc-head { display: flex; align-items: center; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border); }
.sc-code { font-weight: 800; font-size: 17px; color: var(--primary-strong); }
.sc-titlebox { min-width: 0; }
.sc-title { font-weight: 700; font-size: 13.5px; overflow-wrap: anywhere; }
.sc-sub { font-size: 11px; color: var(--text-3); }
.sc-right { margin-left: auto; text-align: right; }
.sc-online { font-size: 13px; }
.sc-flows { padding: 4px 16px; display: flex; flex-direction: column; }
.sc-flow { display: flex; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px dashed var(--border); font-size: 12.5px; }
.sc-flow:last-child { border-bottom: none; }
.fname { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sc-sync { font-size: 11px; color: var(--text-3); }
.sc-flows .progress { width: 56px; height: 4px; border-radius: 3px; background: rgba(96, 156, 255, .14); overflow: hidden; flex: none; }
.sc-flows .progress i { display: block; height: 100%; background: linear-gradient(90deg, var(--primary), var(--accent)); }
.sc-flows .progress.bad i { background: linear-gradient(90deg, var(--warning), var(--fail)); }
.sc-empty { font-size: 12px; color: var(--text-4); padding: 8px 0; }
.sc-empty-inline { font-size: 11.5px; color: var(--text-4); }
.sc-terms { display: flex; align-items: center; gap: 6px; padding: 8px 16px; flex-wrap: wrap; }
.t-dot {
  min-width: 24px; height: 22px; padding: 0 4px; border-radius: 6px; display: inline-grid; place-items: center;
  font-size: 10px; font-family: var(--font-mono); cursor: default; border: 1px solid transparent;
}
.t-dot.ok { background: rgba(52, 211, 153, .12); color: #6ee7b7; border-color: rgba(52, 211, 153, .4); }
.t-dot.pull { background: rgba(56, 189, 248, .12); color: #7dd3fc; border-color: rgba(56, 189, 248, .4); }
.t-dot.off { background: rgba(251, 191, 36, .1); color: #fcd34d; border-color: rgba(251, 191, 36, .35); opacity: .8; }
.sc-foot { display: flex; align-items: center; gap: 8px; padding: 10px 16px; border-top: 1px solid var(--border); }
.sc-foot .sum { font-size: 11.5px; color: var(--text-3); }
.sc-foot .btn { margin-left: auto; }

.flow-panel { border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--panel-bg, var(--surface)); overflow: hidden; }
.flow-table { width: 100%; border-collapse: collapse; }
.flow-table th { text-align: left; font-size: 11px; color: var(--text-3); padding: 8px 12px; background: rgba(11, 20, 38, .6); border-bottom: 1px solid var(--border); }
.flow-table td { padding: 9px 12px; border-bottom: 1px solid var(--border); font-size: 12.5px; vertical-align: middle; }
.flow-uid { font-size: 10.5px; color: var(--text-4); }
.dist-cell { display: flex; align-items: center; gap: 8px; }
.dist-cell .num { font-size: 12px; }
.dist-cell .progress { width: 120px; height: 4px; border-radius: 3px; background: rgba(96, 156, 255, .14); overflow: hidden; }
.dist-cell .progress i { display: block; height: 100%; background: linear-gradient(90deg, var(--primary), var(--accent)); }
.dist-cell .progress.bad i { background: linear-gradient(90deg, var(--warning), var(--fail)); }
.un-cell { display: flex; gap: 5px; flex-wrap: wrap; }
.u-chip { display: inline-flex; align-items: center; gap: 5px; font-size: 10.5px; padding: 2px 8px; border-radius: 5px; border: 1px solid; cursor: default; white-space: nowrap; }
.u-chip.pull { color: #7dd3fc; border-color: rgba(56, 189, 248, .4); background: rgba(56, 189, 248, .08); }
.u-chip.off { color: #fcd34d; border-color: rgba(251, 191, 36, .35); background: rgba(251, 191, 36, .07); }
.flow-note { padding: 8px 12px; margin: 0; font-size: 11px; color: var(--text-4); }

.empty-state { padding: 40px; text-align: center; color: var(--text-4); font-size: 13px; border: 1px dashed var(--border); border-radius: var(--radius-lg); }

/* 抽屉 */
.drawer-scrim { position: fixed; inset: 0; z-index: 110; background: rgba(3, 6, 10, .6); }
.drawer {
  position: fixed; top: 0; right: -600px; width: 560px; max-width: 94vw; height: 100vh; z-index: 120;
  background: var(--surface-2); border-left: 1px solid var(--border-strong);
  transition: right .22s ease; display: flex; flex-direction: column;
}
.drawer.open { right: 0; }
@media (prefers-reduced-motion: reduce) { .drawer { transition: none; } }
.drawer-head { padding: 14px 18px; border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 10px; }
.drawer-head .btn { margin-left: auto; }
.drawer-body { padding: 14px 18px; overflow-y: auto; flex: 1; }
.drawer-body h4 { font-size: 12px; color: var(--text-3); margin: 14px 0 8px; letter-spacing: .08em; }
.d-row { display: flex; align-items: center; gap: 10px; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; margin-bottom: 7px; background: rgba(7, 13, 26, .5); }
.d-row .dot { flex: none; }
.d-main { flex: 1; min-width: 0; }
.d-main b { font-size: 12.5px; display: block; overflow-wrap: anywhere; }
.d-main small { font-size: 10.5px; color: var(--text-4); }
.d-side { font-size: 11px; color: var(--text-3); text-align: right; white-space: nowrap; }
.d-empty { font-size: 12px; color: var(--text-4); padding: 6px 0; }
.drawer-note { font-size: 11px; color: var(--text-4); margin-top: 10px; line-height: 1.6; }

/* 发布中心 */
.publish-body { display: flex; flex-direction: column; gap: 10px; }
.publish-hint { margin: 0; color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
.publish-row { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border: 1px solid var(--border); border-radius: 8px; }
.publish-scope { font-size: 12px; color: var(--text-2); }
.import-result { font-size: 12px; }
.import-result.done { color: var(--pass); }
.import-result.failed { color: var(--fail); }
</style>
