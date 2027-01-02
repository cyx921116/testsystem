<script setup lang="ts">
/**
 * 终端管理（厂内主服务端，仅管理员）：设置终端怎么接入——自助接入（开放接入 / 接入码）、发接入码、
 * 允不允许终端自动发现本服务端；也保留了手动登记并生成一次性 token 的老办法。
 * 列表里带每台终端的实时状态（在测 / 老化 / 烧录 / 空闲 / 离线）和主数据同步进度。
 */
import { computed, onMounted, reactive, ref } from "vue";
import { api } from "../../lib/api";
import { confirmDialog } from "../../stores/confirm";
import { toast } from "../../stores/toast";
import { STATE_TEXT, fmtAgo, fmtTime } from "../format";
import { usePolling } from "../composables/usePolling";
import { hubOptions, loadOptions } from "../stores/options";
import { data, loadMasterData } from "../../stores/data";
import type { Device, EnrollmentCode, EnrollmentMode, EnrollmentSettings, Live, Terminal, TerminalState } from "../types";
import Icon from "../Icon.vue";
import Panel from "../components/Panel.vue";
import TokenModal from "../components/TokenModal.vue";

const STATE_COLOR: Record<TerminalState, string> = {
  offline: "var(--text-4)", testing: "var(--running)", aging: "var(--c-violet)", debug: "var(--c-amber)", flash: "var(--c-cyan)", idle: "var(--text-3)",
};

const MODES: { value: EnrollmentMode; label: string; text: string }[] = [
  { value: "off", label: "关闭", text: "终端接不进来，只能由管理员在下面手动登记（和以前一样）" },
  {
    value: "open",
    label: "开放接入",
    text: "能访问到本服务端的终端装上程序就能登记并上传，什么都不用填。只适合可信的厂内网络",
  },
  {
    value: "code",
    label: "接入码",
    text: "终端要填一个接入码才能登记：通用接入码全厂共用；专属接入码只为一个工站编号生成、只给一台终端",
  },
];

const devices = ref<Device[]>([]);

// ---------- 指派终端身份：绑定工站 / 别名 / 脚本下发范围（P3/P4b） ----------
const assignOpen = ref(false);
const assignBusy = ref(false);
const assignTarget = ref<Device | null>(null);
const assignStation = ref("");
const assignName = ref("");
const assignScope = ref<"all" | "station">("all");

function openAssign(item: Device) {
  assignTarget.value = item;
  assignStation.value = item.station_code;
  assignName.value = item.name || "";
  assignScope.value = item.flow_scope === "station" ? "station" : "all";
  void loadMasterData();
  assignOpen.value = true;
}

const assignStationOptions = computed(() =>
  data.master.stations.filter((item) => item.enabled).map((item) => ({ value: item.code, label: `${item.code} · ${item.name}` })));

async function saveAssign() {
  const target = assignTarget.value;
  if (!target || assignBusy.value) return;
  assignBusy.value = true;
  try {
    const saved = await api<Device>(
      `/api/hub/devices/${encodeURIComponent(target.station_code)}/identity?device_pk=${target.id}`,
      { method: "PUT", body: { station_code: assignStation.value, name: assignName.value, flow_scope: assignScope.value } },
    );
    assignOpen.value = false;
    toast(`已指派：${saved.name || saved.station_code} → 工站 ${saved.station_code}（终端心跳即拿到指派）`, "success");
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    assignBusy.value = false;
  }
}
const loading = ref(true);
const error = ref("");
const form = reactive({ station_code: "", name: "" });
const saving = ref(false);
/** 一次性凭证弹窗：终端 token / 接入码只在这里出现一次 */
const token = reactive({ open: false, kind: "device" as "device" | "global-code" | "station-code", value: "", code: "" });

const enrollment = ref<EnrollmentSettings | null>(null);
const enrollmentError = ref("");
const settingBusy = ref(false);
const codeForm = reactive({ station_code: "", note: "", days: 30 });

const { data: liveData, loading: liveLoading, busy: liveBusy, error: liveError, refresh: liveRefresh } = usePolling<Live>(
  () => api<Live>("/api/hub/live"), 5000, () => [],
);
const liveBy = computed(() => new Map((liveData.value?.terminals ?? []).map((item) => [item.device_pk, item])));
const latest = computed(() => liveData.value?.latest_revision ?? 0);

async function load() {
  try {
    devices.value = await api<Device[]>("/api/hub/devices");
    error.value = "";
  } catch (failure) {
    error.value = (failure as Error).message;
  } finally {
    loading.value = false;
  }
}
onMounted(() => { void load(); void loadOptions(true); void loadEnrollment(); });

/** 工站编号下拉提示（同一工站允许多台终端并存，可选任意工站编号） */
const freeStations = computed(() => hubOptions.stations);
function stationName(code: string): string {
  return hubOptions.stations.find((item) => item.code === code)?.name ?? "";
}

// ---------- 终端自助接入 ----------

async function loadEnrollment() {
  try {
    enrollment.value = await api<EnrollmentSettings>("/api/hub/enrollment");
    enrollmentError.value = "";
  } catch (failure) {
    enrollmentError.value = (failure as Error).message;
  }
}

async function saveSettings(changes: { mode?: EnrollmentMode; discovery?: boolean }) {
  settingBusy.value = true;
  try {
    enrollment.value = await api<EnrollmentSettings>("/api/hub/enrollment", { method: "PUT", body: changes });
    enrollmentError.value = "";
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    settingBusy.value = false;
  }
}

async function setMode(mode: EnrollmentMode) {
  const current = enrollment.value;
  if (!current || mode === current.mode) return;
  if (mode === "open") {
    const ok = await confirmDialog({
      title: "打开开放接入",
      message: "打开后，凡是能访问到本服务端的电脑，装上终端程序就能自己登记并上传测试数据，不需要任何凭据。\n只建议在可信的厂内网络里使用；要收紧时再切回「接入码」或「关闭」。",
      confirmLabel: "打开开放接入",
      danger: true,
    });
    if (!ok) return;
  }
  await saveSettings({ mode });
  if (mode === "code" && !enrollment.value?.global_code && !enrollment.value?.station_codes.length) {
    toast("已切到接入码：生成一个通用接入码，或为某台终端生成专属接入码");
  }
}

async function toggleDiscovery() {
  const current = enrollment.value;
  if (!current) return;
  if (!current.discovery) {
    const ok = await confirmDialog({
      title: "允许终端自动发现本服务端",
      message: `打开后，服务端在 UDP ${current.discovery_port || 8100} 端口应答终端的探测：没填地址的终端在同一个网段里自己找到它。\n这一步不做认证，局域网里的任何程序都能探到本服务端的地址；防火墙要放行这个 UDP 端口。确定打开？`,
      confirmLabel: "打开",
    });
    if (!ok) return;
  }
  await saveSettings({ discovery: !current.discovery });
  if (enrollment.value?.discovery && !enrollment.value.discovery_listening) {
    toast(enrollment.value.discovery_error || "自动发现的 UDP 端口没有监听上", "error");
  }
}

async function generateGlobalCode() {
  if (enrollment.value?.global_code) {
    const ok = await confirmDialog({
      title: "重新生成通用接入码",
      message: "旧的通用接入码立即作废：还没接入的终端要换成新的；已经接入的终端不受影响。确定重新生成？",
      confirmLabel: "重新生成",
      danger: true,
    });
    if (!ok) return;
  }
  settingBusy.value = true;
  try {
    const result = await api<EnrollmentSettings & { enroll_code: string }>("/api/hub/enrollment", { method: "POST" });
    enrollment.value = result;
    token.kind = "global-code";
    token.value = result.enroll_code;
    token.code = "";
    token.open = true;
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    settingBusy.value = false;
  }
}

async function createStationCode() {
  if (!codeForm.station_code.trim()) {
    toast("请填写这个接入码用于哪个工站编号", "error");
    return;
  }
  settingBusy.value = true;
  try {
    const result = await api<{ item: EnrollmentCode; enroll_code: string }>("/api/hub/enrollment/codes", {
      method: "POST",
      body: { station_code: codeForm.station_code.trim(), note: codeForm.note.trim(), days: Number(codeForm.days) || 30 },
    });
    codeForm.note = "";
    codeForm.station_code = "";
    token.kind = "station-code";
    token.value = result.enroll_code;
    token.code = result.item.station_code;
    token.open = true;
    await loadEnrollment();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    settingBusy.value = false;
  }
}

async function revokeCode(item: EnrollmentCode) {
  const ok = await confirmDialog({
    title: "作废专属接入码",
    message: `作废工站 ${item.station_code} 的这个接入码？还没用它的终端接不进来；已经接入的终端不受影响。`,
    confirmLabel: "作废",
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/hub/enrollment/codes/${item.id}`, { method: "DELETE" });
    toast("接入码已作废", "success");
    await loadEnrollment();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

function codeState(item: EnrollmentCode): string {
  if (item.expired) return "已过期";
  if (!item.enabled) return "已作废";
  return item.device_id ? "已使用" : "待使用";
}
function codeBadge(item: EnrollmentCode): string {
  return item.enabled ? (item.device_id ? "badge-pass" : "badge-warning") : "badge-pending";
}
/** 接入码是被哪台终端用掉的：设备列表里能对上就报它的名字（自助接入的终端是电脑名） */
function codeUser(item: EnrollmentCode): { name: string } {
  if (!item.device_id) return { name: "" };
  const current = devices.value.find((device) => device.device_id === item.device_id);
  return { name: current ? current.name || current.station_code : "" };
}
const modeText = computed(() => MODES.find((item) => item.value === enrollment.value?.mode)?.text ?? "");

// ---------- 手动登记 ----------

async function create() {
  if (!form.station_code.trim()) {
    toast("请填写工站编号", "error");
    return;
  }
  saving.value = true;
  try {
    const result = await api<{ device: Device; token: string }>("/api/hub/devices", { method: "POST", body: { station_code: form.station_code.trim(), name: form.name.trim() } });
    form.station_code = "";
    form.name = "";
    token.kind = "device";
    token.value = result.token;
    token.code = result.device.station_code;
    token.open = true;
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  } finally {
    saving.value = false;
  }
}

async function rotate(item: Device) {
  const ok = await confirmDialog({
    title: "重置接入 token",
    message: `确定重置这台终端（${item.name || item.station_code}）的接入 token 吗？\n只影响这一台终端（同工站其它电脑不受影响）：它的旧 token 立即失效，一分钟内会自动重新接入；也可把新 token 手动填到该电脑的「数据同步」页。`,
    confirmLabel: "重置",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ token: string }>(`/api/hub/devices/${encodeURIComponent(item.station_code)}/token?device_pk=${item.id}`, { method: "POST" });
    token.kind = "device";
    token.value = result.token;
    token.code = item.station_code;
    token.open = true;
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

async function toggle(item: Device) {
  try {
    await api(`/api/hub/devices/${encodeURIComponent(item.station_code)}/enabled?device_pk=${item.id}`, { method: "PUT", body: { enabled: !item.enabled } });
    toast(`终端 ${item.name || item.station_code} 已${item.enabled ? "停用" : "启用"}`, "success");
    await load();
  } catch (failure) {
    toast((failure as Error).message, "error");
  }
}

function stateOf(item: Device): Terminal | null {
  return liveBy.value.get(item.id) ?? null;
}
function lastSeen(seconds: number | null | undefined, fallback: string | null): string {
  if (seconds !== null && seconds !== undefined) return fmtAgo(seconds);
  return fallback ? fmtAgo(Math.max(0, (Date.now() - new Date(fallback).getTime()) / 1000)) : "从未";
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div class="stat-meta">
        <span>终端 <b class="num">{{ devices.length }}</b> 台<template v-if="liveData"> · 在线 <b class="num">{{ liveData.summary.online }}</b> · 主数据待同步 <b class="num" :class="{ warn: liveData.summary.enabled - liveData.summary.synced > 0 }">{{ Math.max(liveData.summary.enabled - liveData.summary.synced, 0) }}</b></template></span>
        <span class="panel-note">终端在「数据同步」页填一个接入码（开放接入时什么都不用填）就能自己接入，不用逐台发 token</span>
      </div>
      <div class="toolbar-actions">
        <button class="btn btn-secondary btn-small" type="button" @click="load"><Icon name="refresh" />刷新</button>
      </div>
    </div>

    <div class="grid">
      <Panel class="span-12" eyebrow="SELF-ENROLLMENT" title="终端自助接入" :loading="!enrollment && !enrollmentError" :error="enrollmentError" :keep-content="!!enrollment" @retry="loadEnrollment">
        <template v-if="enrollment">
          <div class="enroll-grid">
            <div class="enroll-block">
              <div class="block-title">接入方式</div>
              <div class="seg">
                <button v-for="item in MODES" :key="item.value" type="button" :class="{ active: enrollment.mode === item.value }" :aria-pressed="enrollment.mode === item.value" :disabled="settingBusy" @click="setMode(item.value)">{{ item.label }}</button>
              </div>
              <p class="block-text">{{ modeText }}</p>
              <label class="toggle-row">
                <span>
                  <strong>允许终端自动发现本服务端</strong>
                  <small>没填地址的终端在同一个网段里自己找到本服务端（UDP {{ enrollment.discovery_port || 8100 }} 端口）。不做认证，所以默认关闭</small>
                </span>
                <input type="checkbox" :checked="enrollment.discovery" :disabled="settingBusy" @change="toggleDiscovery" /><i />
              </label>
              <p v-if="enrollment.discovery" class="block-text" :class="{ 'text-fail': !enrollment.discovery_listening }">
                <template v-if="enrollment.discovery_listening">
                  正在 UDP {{ enrollment.discovery_port }} 端口应答终端的探测；服务端的防火墙要放行这个 UDP 端口。
                  <template v-if="enrollment.discovery_url">应答里对外公布的地址是 {{ enrollment.discovery_url }}（配置里的 [hub] advertise_url）。</template>
                  <template v-if="enrollment.discovery_local_only">
                    注意：网页服务目前只监听本机地址（配置里的 host 是 127.0.0.1 或 localhost），只有同一台电脑上的终端能发现并连上它；
                    要让局域网里的终端连上来，把 host 改成 0.0.0.0 或本机的局域网 IP 后重启。
                  </template>
                </template>
                <template v-else>开关开着，但 UDP 端口没有监听上：{{ enrollment.discovery_error || "本部署没有配置自动发现端口" }}</template>
              </p>
            </div>
            <div class="enroll-block">
              <div class="block-title">通用接入码<span class="cell-sub">全厂共用，任何工站编号的终端都能用</span></div>
              <div v-if="enrollment.global_code" class="code-line">
                <span class="badge badge-pass">已生成</span>
                <span class="cell-sub">用过 {{ enrollment.global_code.uses }} 次 · {{ fmtTime(enrollment.global_code.created_at) }} 生成</span>
              </div>
              <div v-else class="cell-sub">还没有通用接入码</div>
              <div class="form-actions">
                <button class="btn btn-secondary btn-small" type="button" :disabled="settingBusy" @click="generateGlobalCode"><Icon name="key" />{{ enrollment.global_code ? "重新生成" : "生成通用接入码" }}</button>
              </div>
              <p v-if="enrollment.mode !== 'code'" class="block-text">接入方式不是「接入码」：接入码现在用不上，终端也接不进来（开放接入除外）。</p>
            </div>
          </div>

          <div class="enroll-codes">
            <div class="block-title">专属接入码<span class="cell-sub">为一个工站编号生成，一码只给一台终端；同一工站编号允许多台终端并存，重置某台的 token 后它可凭自己的专属码重新接入</span></div>
            <form class="form-grid" @submit.prevent="createStationCode">
              <label class="field">
                <span>工站编号</span>
                <input v-model="codeForm.station_code" class="input mono" list="enroll-stations" maxlength="64" autocomplete="off" spellcheck="false" placeholder="如 ST-A" />
              </label>
              <datalist id="enroll-stations">
                <option v-for="item in hubOptions.stations" :key="item.code" :value="item.code">{{ item.name }}</option>
              </datalist>
              <label class="field">
                <span>备注（可选）</span>
                <input v-model="codeForm.note" class="input" maxlength="120" placeholder="如 3 号工位新换的电脑" />
              </label>
              <label class="field">
                <span>有效期（天）</span>
                <input v-model.number="codeForm.days" class="input" type="number" min="1" max="365" />
              </label>
              <div class="form-actions">
                <button class="btn btn-secondary btn-small" type="submit" :disabled="settingBusy"><Icon name="plus" />生成专属接入码</button>
              </div>
            </form>
            <div v-if="enrollment.station_codes.length" class="table-wrap">
              <table class="data-table">
                <thead><tr><th>工站</th><th>备注</th><th>状态</th><th>有效期至</th><th class="num">使用次数</th><th>使用它的终端</th><th>生成时间</th><th class="num">操作</th></tr></thead>
                <tbody>
                  <tr v-for="item in enrollment.station_codes" :key="item.id">
                    <td><span class="cell-main">{{ stationName(item.station_code) || item.station_code }}</span><span class="cell-sub mono">{{ item.station_code }}</span></td>
                    <td>{{ item.note || "—" }}</td>
                    <td><span class="badge" :class="codeBadge(item)">{{ codeState(item) }}</span></td>
                    <td class="mono">{{ item.expires_at ? fmtTime(item.expires_at) : "—" }}</td>
                    <td class="num">{{ item.uses }}</td>
                    <td>
                      <span v-if="!item.device_id" class="mono clipped">还没被使用</span>
                      <template v-else-if="codeUser(item).name">
                        <span class="cell-main" :title="item.device_id">{{ codeUser(item).name }}</span>
                        <span class="cell-sub mono">{{ item.device_id.slice(0, 14) }}…</span>
                      </template>
                      <template v-else>
                        <span class="mono clipped" :title="item.device_id">{{ item.device_id.slice(0, 14) }}…</span>
                      </template>
                    </td>
                    <td class="mono">{{ fmtTime(item.created_at) }}</td>
                    <td class="num actions">
                      <button v-if="item.enabled" class="text-button danger" type="button" @click="revokeCode(item)">作废</button>
                      <span v-else class="cell-sub">—</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="cell-sub">还没有生成过专属接入码。</p>
          </div>
        </template>
      </Panel>
    </div>

    <div class="grid">
      <Panel class="span-4" eyebrow="MANUAL" title="手动登记">
        <p class="block-text">不靠接入码的办法：在这里建一台终端，把生成的 token 手动填到那台电脑「数据同步」页的「手动填写 token」里。</p>
        <form class="form-grid" @submit.prevent="create">
          <label class="field wide">
            <span>工站编号</span>
            <input v-model="form.station_code" class="input mono" list="free-stations" maxlength="64" autocomplete="off" spellcheck="false" placeholder="如 ST-A（先在「产品与工站」里建好）" />
            <datalist id="free-stations">
              <option v-for="item in freeStations" :key="item.code" :value="item.code">{{ item.name }}</option>
            </datalist>
          </label>
          <label class="field wide">
            <span>显示名（可选）</span>
            <input v-model="form.name" class="input" maxlength="120" placeholder="如 1 号功能测试工站" />
          </label>
          <div class="form-actions wide">
            <button class="btn btn-primary" type="submit" :disabled="saving"><Icon name="key" />{{ saving ? "创建中…" : "创建并生成接入 token" }}</button>
          </div>
        </form>
      </Panel>

      <Panel class="span-8" eyebrow="TERMINALS" title="终端列表" :loading="loading || (liveLoading && !liveData)" :error="error || liveError" :keep-content="!!devices.length" :busy="liveBusy" @retry="error ? load() : liveRefresh()" :pad="false">
        <template #tools><span class="panel-note"><i class="dot pulse" style="--dot: var(--c-green)" />每 5 秒刷新</span></template>
        <div v-if="devices.length" class="table-wrap">
          <table class="data-table">
            <thead><tr><th>工站</th><th>状态</th><th>主数据</th><th>设备标识</th><th>版本</th><th>最近在线</th><th>启用</th><th class="num">操作</th></tr></thead>
            <tbody>
              <tr v-for="item in devices" :key="item.id">
                <td><span class="cell-main">{{ item.name || item.station_code }}</span><span class="cell-sub mono">{{ item.station_code }}</span></td>
                <td>
                  <span v-if="stateOf(item)" class="state"><i class="dot" :class="{ pulse: ['testing', 'aging'].includes(stateOf(item)!.state) }" :style="{ '--dot': STATE_COLOR[stateOf(item)!.state] }" />{{ STATE_TEXT[stateOf(item)!.state] }}</span>
                  <span v-else class="state"><i class="dot" style="--dot: var(--text-4)" />{{ item.enabled ? "未连接" : "已停用" }}</span>
                </td>
                <td>
                  <template v-if="stateOf(item)?.online">
                    <span v-if="stateOf(item)?.synced" class="badge badge-pass">已同步</span>
                    <span v-else class="badge badge-warning" title="主数据版本落后于服务端：离线太久，或流程 / 固件还没拉完">待同步 {{ stateOf(item)?.master_cursor }} / {{ latest }}</span>
                  </template>
                  <span v-else class="cell-sub">—</span>
                </td>
                <td><span class="mono clipped" :title="item.device_id">{{ item.device_id ? `${item.device_id.slice(0, 18)}…` : "—" }}</span></td>
                <td>{{ item.app_version || "—" }}</td>
                <td>{{ lastSeen(stateOf(item)?.last_seen_s, item.last_seen_at) }}</td>
                <td><span class="badge" :class="item.enabled ? 'badge-pass' : 'badge-pending'">{{ item.enabled ? "启用" : "停用" }}</span></td>
                <td class="num actions">
                  <button class="text-button" type="button" @click="openAssign(item)">指派</button>
                  <button class="text-button" type="button" @click="rotate(item)">重置 token</button>
                  <button class="text-button" :class="{ danger: item.enabled }" type="button" @click="toggle(item)">{{ item.enabled ? "停用" : "启用" }}</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="panel-state state-empty"><b>还没有终端接入</b><span>在上面选好接入方式后，终端在「数据同步」页填接入码（开放接入时什么都不用填）就能自己接入；也可以在左边手动登记</span></div>
      </Panel>
    </div>

    <TokenModal :open="token.open" :kind="token.kind" :code="token.code" :token="token.value" @close="token.open = false" />

    <!-- 指派终端身份：绑定工站 / 别名 / 下发范围 -->
    <div v-if="assignOpen" class="assign-scrim" @click="!assignBusy && (assignOpen = false)">
      <div class="assign-card" @click.stop>
        <h3>指派终端身份</h3>
        <p class="assign-sub">
          {{ assignTarget?.name || assignTarget?.device_id || "终端" }} 当前绑定：{{ assignTarget?.station_code }}
          <template v-if="assignTarget?.flow_scope"> · 下发范围 {{ assignTarget.flow_scope === "station" ? "仅本工站" : "全部流程" }}</template>
        </p>
        <div class="field">
          <label for="assign-station">绑定工站</label>
          <select id="assign-station" v-model="assignStation" class="input">
            <option v-for="option in assignStationOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
          <small>仅列出已启用的工站；同一工站可绑多台终端。终端在线时下一个心跳即拿到指派</small>
        </div>
        <div class="field">
          <label for="assign-name">终端别名</label>
          <input id="assign-name" v-model="assignName" class="input" maxlength="120" placeholder="如：产线A·校准1号">
          <small>看板、下发明细、终端顶栏均显示此别名；主机名降级为次要信息</small>
        </div>
        <div class="field">
          <label for="assign-scope">脚本下发范围</label>
          <select id="assign-scope" v-model="assignScope" class="input">
            <option value="all">全部流程（默认：终端收全库）</option>
            <option value="station">仅本工站（防呆：别的工站的流程不落地）</option>
          </select>
          <small>按工站过滤时，绑定其他工站的流程不会同步到这台终端</small>
        </div>
        <div class="assign-actions">
          <button class="btn btn-ghost" type="button" :disabled="assignBusy" @click="assignOpen = false">取消</button>
          <button class="btn btn-primary" type="button" :disabled="assignBusy" @click="saveAssign">{{ assignBusy ? "保存中…" : "保存指派" }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.stat-meta b { color: var(--text); font-weight: 600; }
.stat-meta b.warn { color: var(--warning); }
.state { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.clipped { font-size: 12px; }
td.actions { white-space: nowrap; }
/* 自助接入面板：上面两栏（接入方式 + 自动发现 / 通用接入码），下面是专属接入码 */
.enroll-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(360px, 100%), 1fr)); gap: 16px 28px; }
.enroll-block { display: flex; flex-direction: column; gap: 12px; min-width: 0; align-items: flex-start; }
.enroll-block .seg { align-self: stretch; }
.enroll-block .seg button { flex: 1; }
.block-title { display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 8px; color: var(--text); font-size: 13.5px; font-weight: 600; }
.block-title .cell-sub { display: inline; margin-left: 0; white-space: normal; overflow: visible; }
.block-text { margin: 0; color: var(--text-3); font-size: 12.5px; line-height: 1.7; }
.enroll-block .toggle-row { align-self: stretch; }
.code-line { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 12px; }
.enroll-codes { margin-top: 18px; padding-top: 16px; border-top: 1px solid var(--border); display: flex; flex-direction: column; gap: 12px; }
.enroll-codes .form-grid { grid-template-columns: repeat(auto-fit, minmax(min(180px, 100%), 1fr)); }
.enroll-codes .form-actions { margin: 0; }
@media (max-width: 720px) {
  .enroll-codes .form-grid { grid-template-columns: 1fr; }
  .enroll-codes .form-actions .btn { width: 100%; }
}
/* 指派终端身份弹窗 */
.assign-scrim { position: fixed; inset: 0; z-index: 120; background: rgba(3, 6, 10, .7); backdrop-filter: blur(3px); display: flex; align-items: flex-start; justify-content: center; padding-top: 12vh; }
.assign-card { width: 500px; max-width: 94vw; background: var(--surface-2); border: 1px solid var(--border-strong); border-radius: 12px; padding: 18px 20px; box-shadow: 0 16px 40px rgba(0, 0, 0, .55); }
.assign-card h3 { font-size: 14.5px; margin-bottom: 4px; }
.assign-sub { color: var(--text-3); font-size: 12px; margin: 0 0 12px; }
.assign-card .field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 12px; }
.assign-card .field label { font-size: 12px; color: var(--text-2); font-weight: 600; }
.assign-card .field small { font-size: 10.5px; color: var(--text-4); line-height: 1.5; }
.assign-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }
</style>
