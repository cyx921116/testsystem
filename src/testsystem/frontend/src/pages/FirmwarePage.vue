<script setup lang="ts">
/** 固件管理页：固件登记（同名固件按版本保留历史）、清单分组展示与校验，以及测试流程要用的烧录通道（串口/探针参数）。 */
import { computed, nextTick, onMounted, reactive, ref } from "vue";
import { useRoute } from "vue-router";
import { api } from "../lib/api";
import { formatTime } from "../lib/format";
import type { FirmwareItem } from "../lib/types";
import { data, loadFirmware } from "../stores/data";
import { unifiedProductOptions } from "../lib/products";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import FlashChannelsCard from "../components/FlashChannelsCard.vue";
import { FIRMWARE_COMPONENTS } from "../lib/constants";

const verifying = ref("");
const activating = ref("");
const registerForm = reactive({ source: "", version: "", model: "", component: "", description: "", setActive: true });
const firmwareFile = ref<File | null>(null);
const fileInput = ref<HTMLInputElement | null>(null);
/** 清单的产品筛选："" = 全部，"(通用)" = 未指定产品型号的固件，其余为具体产品型号 */
const productFilter = ref("");

/** 产品型号选项：MES 主数据型号（已同步时）+ 固件仓里登记过的型号，去重排序。 */
const modelOptions = computed<string[]>(() => unifiedProductOptions({ firmware: data.firmware }));

/** 固件按名称分组：同名条目 = 同一固件的版本历史（active 标当前版本）。
 *  组内当前版本排最前，其余按登记时间倒序；产品筛选作用在每个版本的登记型号上。 */
const groupedFirmware = computed<{ name: string; items: FirmwareItem[] }[]>(() => {
  const filter = productFilter.value;
  const list = data.firmware.filter((item) => {
    if (!filter) return true;
    const model = (item.product_model || "").trim();
    return filter === "(通用)" ? !model : model === filter;
  });
  const groups = new Map<string, FirmwareItem[]>();
  for (const item of list) {
    const bucket = groups.get(item.name);
    if (bucket) bucket.push(item);
    else groups.set(item.name, [item]);
  }
  return [...groups.entries()]
    .map(([name, items]) => ({
      name,
      items: [...items].sort((a, b) => {
        if (!!a.active !== !!b.active) return a.active ? -1 : 1;
        return String(b.registered_at || "").localeCompare(String(a.registered_at || ""));
      }),
    }))
    .sort((a, b) => a.name.localeCompare(b.name));
});

/** 固件角色（LPC 约定）：引导程序从 0x0 起且不超过 16KB，应用从 0x4000 起；.bin 无地址信息。 */
function firmwareRole(item: FirmwareItem): "" | "引导程序" | "应用程序" | "整片镜像" {
  const start = item.start_address;
  const end = item.end_address;
  if (start == null || end == null) return "";
  if (start >= 0x100000) return "";  // 高位地址（如 STM32 0x08000000）不是 LPC 布局，不做角色标注
  if (start === 0) return end <= 0x4000 ? "引导程序" : "整片镜像";
  if (start >= 0x4000) return "应用程序";
  return "";
}

function firmwareRange(item: FirmwareItem): string {
  if (item.start_address == null || item.end_address == null) return "—";
  return `0x${item.start_address.toString(16).toUpperCase()}–0x${item.end_address.toString(16).toUpperCase()}`;
}

// ---------- 固件登记 ----------

function onFileChange(event: Event) {
  firmwareFile.value = (event.target as HTMLInputElement).files?.[0] || null;
}

/** 登记固件：优先上传选择的文件，否则按工作站本地路径入仓。
 *  同名固件登记为版本历史里的一条；set_active 决定是否把当前版本切到这条登记。 */
async function register() {
  try {
    const meta = {
      version: registerForm.version.trim(),
      product_model: registerForm.model.trim(),
      component: registerForm.component,
      description: registerForm.description.trim(),
    };
    let entry: any;
    if (firmwareFile.value) {
      const query = new URLSearchParams({ name: firmwareFile.value.name, ...meta, set_active: registerForm.setActive ? "true" : "false" });
      entry = await api(`/api/firmware/upload?${query}`, { method: "POST", body: firmwareFile.value });
    } else {
      const source = registerForm.source.trim();
      if (!source) throw new Error("请填写固件文件路径，或打开文件夹选择固件文件");
      entry = await api("/api/firmware", { method: "POST", body: { source, ...meta, set_active: registerForm.setActive } });
    }
    Object.assign(registerForm, { source: "", version: "", model: "", component: "", description: "", setActive: true });
    firmwareFile.value = null;
    if (fileInput.value) fileInput.value.value = "";
    const role = firmwareRole(entry as FirmwareItem);
    const model = ((entry as FirmwareItem).product_model || "").trim();
    productFilter.value = model ? model : "(通用)";
    const activeNote = entry.active ? "已设为当前版本" : "已入库（当前版本不变）";
    toast(`固件 ${entry.name}（v${entry.version}，${activeNote}）登记成功${model ? `（${model}）` : ""}${role ? `，识别为${role}（${firmwareRange(entry as FirmwareItem)}）` : ""}`, "success");
    await loadFirmware();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 校验固件版本的 SHA-256 与登记一致（按条目 ID 定位，历史版本也能校验）。 */
async function verify(item: FirmwareItem) {
  verifying.value = item.id;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}/verify`, { method: "POST" });
    toast(result.message, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    verifying.value = "";
  }
}

/** 把一个历史版本设回当前版本（回滚）：流程与烧录台里没钉版本的引用从此烧这一版。 */
async function activate(item: FirmwareItem) {
  activating.value = item.id;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}/activate`, { method: "POST" });
    toast(result.message, "success");
    await loadFirmware();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    activating.value = "";
  }
}

/** 删除一个固件版本（清单条目 + 仓里文件）；按固件名删全部版本走后端的裸名称语义，这里按版本删。
 *  被启用中的流程钉住、或排队烧录任务占用时后端会拒绝并说明原因。 */
async function removeFirmware(item: FirmwareItem) {
  const ok = await confirmDialog({
    title: "删除固件版本？",
    message: `固件 ${item.name} 的版本 v${item.version} 将从固件仓删除（清单条目与文件），已产生的烧录记录与报告不受影响。${item.active ? "它是当前版本：删除后当前版本会自动切到剩余最新的一版。" : "历史版本删除不影响当前版本。"}`,
    confirmLabel: "删除版本",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(item.id)}`, { method: "DELETE" });
    toast(result.message, "success");
    await loadFirmware();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

const route = useRoute();

onMounted(async () => {
  await loadFirmware();
  // 从烧录台「烧录通道配置」跳过来时滚到通道卡片（?focus=channels）
  if (route.query.focus === "channels") {
    await nextTick();
    document.getElementById("flash-channels")?.scrollIntoView({ behavior: "smooth", block: "start" });
  }
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>固件烧录管理</h2>
        <p>① 登记固件（填适用产品型号，自动识别引导程序 / 应用与地址范围；同名固件重复登记会保留为版本历史，登记即设为当前版本，可随时回滚）→ ② 按需配置烧录通道（烧录方式、波特率、器件等，流程里按通道名引用；串口不写进通道）→ ③ 到「烧录台」按产品索引固件、选烧录方式和串口直接烧录，默认按扇区擦、互不清除。</p>
      </div>
    </div>

    <div class="firmware-page">
      <!-- 左列：固件仓清单（按固件名分组 = 版本历史，可按产品筛选索引） -->
      <article class="card">
        <div class="card-header">
          <div><span class="eyebrow">FIRMWARE REPOSITORY</span><h2>固件仓清单</h2></div>
          <div class="firmware-filter">
            <select id="firmware-product-filter" v-model="productFilter" aria-label="按产品筛选固件">
              <option value="">全部产品（{{ data.firmware.length }}）</option>
              <option v-for="model in modelOptions" :key="model" :value="model">
                {{ model }}（{{ data.firmware.filter((f) => (f.product_model || "").trim() === model).length }}）
              </option>
              <option value="(通用)">通用（未指定产品）（{{ data.firmware.filter((f) => !(f.product_model || "").trim()).length }}）</option>
            </select>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>固件</th><th>版本 / 型号</th><th>类型 / 地址</th><th>大小</th><th>SHA-256</th><th>登记时间</th><th>操作</th></tr></thead>
            <tbody>
              <template v-for="group in groupedFirmware" :key="group.name">
                <tr v-if="groupedFirmware.length > 1" class="group-row">
                  <td colspan="7"><span class="sn-primary">{{ group.name }}</span><span class="sn-secondary">{{ group.items.length }} 个版本 · 当前 v{{ group.items.find((item) => item.active)?.version || "—" }}</span></td>
                </tr>
                <tr v-for="item in group.items" :key="item.id">
                  <td>
                    <span class="sn-primary">{{ item.name }}</span>
                    <span class="sn-secondary">{{ item.description || "" }}</span>
                  </td>
                  <td>
                    <span class="sn-primary">v{{ item.version }}<span v-if="item.active" class="badge-current">当前</span></span>
                    <span class="sn-secondary">{{ [item.product_model || "通用", item.component || ""].filter(Boolean).join(" · ") }}</span>
                  </td>
                  <td>
                    <span v-if="firmwareRole(item)" class="sn-primary">{{ firmwareRole(item) }}</span>
                    <span class="sn-secondary mono">{{ firmwareRange(item) }}</span>
                  </td>
                  <td>{{ (Number(item.size || 0) / 1024).toFixed(1) }} KB</td>
                  <td><span class="sn-secondary mono" :title="item.sha256">{{ String(item.sha256 || "").slice(0, 16) }}…</span></td>
                  <td>{{ formatTime(item.registered_at) }}</td>
                  <td>
                    <button class="btn btn-small btn-secondary" :disabled="verifying === item.id" @click="verify(item)">校验</button>
                    <button v-if="!item.active" class="btn btn-small btn-secondary" :disabled="activating === item.id" @click="activate(item)">设为当前</button>
                    <button class="btn btn-small btn-ghost" @click="removeFirmware(item)">删除</button>
                  </td>
                </tr>
              </template>
              <tr v-if="!groupedFirmware.length"><td colspan="7" class="empty-row">{{ data.firmware.length ? "当前筛选下没有固件" : "固件仓为空，请先登记固件" }}</td></tr>
            </tbody>
          </table>
        </div>
        <div class="card-body">
          <small class="channel-hint">同名固件重复登记 = 版本历史里新增一条，旧版本与文件原样保留；流程和烧录台里没钉版本的引用烧「当前版本」，需要锁版本时用 名称@版本（在流程编辑器里填）。LPC1768：引导程序从 0x0 起（≤16KB），应用从 0x4000 起，登记 HEX 时自动识别；烧录台选引导程序就只烧引导程序、选应用就只烧应用，默认按扇区擦除、互不清除。</small>
        </div>
      </article>

      <!-- 烧录通道：串口/探针参数，流程里的“固件烧录”动作按通道名引用 -->
      <FlashChannelsCard />

      <!-- 登记固件 -->
      <div class="register-wrap">
        <article class="card config-card">
          <div class="card-header"><div><span class="eyebrow">REGISTER</span><h2>登记固件</h2></div></div>
          <form class="config-grid card-body" @submit.prevent="register">
            <div class="field">
              <label for="firmware-source">固件文件路径（工作站本地）</label>
              <input id="firmware-source" v-model="registerForm.source" placeholder="D:\firmware\app_v1.2.0.bin">
            </div>
            <div class="field">
              <label>或从本机选择文件</label>
              <input id="firmware-file" ref="fileInput" type="file" hidden @change="onFileChange">
              <button type="button" class="btn btn-secondary" @click="fileInput?.click()">打开文件夹选择固件…</button>
              <small>{{ firmwareFile ? `已选择：${firmwareFile.name}（${(firmwareFile.size / 1024).toFixed(1)} KB），登记时上传入仓` : "未选择文件；选择后将以上传方式入仓，优先于路径" }}</small>
            </div>
            <div class="field"><label for="firmware-version">固件版本</label><input id="firmware-version" v-model="registerForm.version" placeholder="1.2.0" required></div>
            <div class="field">
              <label for="firmware-model">适用产品（从已建立的产品下拉选择）</label>
              <select id="firmware-model" v-model="registerForm.model">
                <option value="">通用（未指定产品）</option>
                <option v-for="model in modelOptions" :key="model" :value="model">{{ model }}</option>
              </select>
              <small>固件按产品索引：下拉来自「产品与工站主数据」里已建立的产品（新产品先到 MES 集成页添加）</small>
            </div>
            <div class="field">
              <label for="firmware-component">固件部件</label>
              <select id="firmware-component" v-model="registerForm.component">
                <option value="">通用</option>
                <option v-for="component in FIRMWARE_COMPONENTS" :key="component" :value="component">{{ component }}</option>
              </select>
              <small>固件按整机部件区分：运控 / 主控 / 主轴电机 / 打刀电机 / 3D探针无线通讯模块</small>
            </div>
            <div class="field"><label for="firmware-description">说明（可选）</label><input id="firmware-description" v-model="registerForm.description" placeholder="量产固件"></div>
            <div class="field">
              <label class="check-label"><input v-model="registerForm.setActive" type="checkbox"> 登记后设为当前版本</label>
              <small>勾选 = 流程与烧录台里没钉版本的引用从此烧这一版（不勾则只入库，当前版本不变）；旧版本保留在版本历史里，随时可「设为当前」回滚</small>
            </div>
            <button class="btn btn-primary btn-block" type="submit">登记入仓</button>
          </form>
        </article>

      </div>
    </div>
  </div>
</template>

<style scoped>
/* 整页：固件清单全宽在上，登记表单在下面两列排 */
.firmware-page { display: grid; gap: 16px; }
.register-wrap { display: grid; gap: 16px; }
.channel-hint { display: block; margin-top: 10px; color: var(--text-3); font-size: 11px; line-height: 1.6; }
/* 清单按固件名分组（版本历史）：组头行高亮，卡片头部的产品筛选下拉与计数徽章并排 */
.firmware-filter select { height: 30px; padding: 0 8px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--input-bg); color: var(--text); font-size: 12.5px; }
tr.group-row td { padding: 8px 12px; background: var(--surface-2); border-top: 1px solid var(--border); }
tr.group-row .sn-secondary { margin-left: 8px; }
/* 当前版本徽标与登记表单的勾选项 */
.badge-current { display: inline-block; margin-left: 6px; padding: 0 6px; border-radius: 999px; background: var(--accent-weak, rgba(47, 141, 109, 0.16)); color: var(--accent, #2f8d6d); font-size: 10.5px; line-height: 18px; vertical-align: 1px; }
.check-label { display: flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--text); }
.check-label input { width: 14px; height: 14px; }
</style>
