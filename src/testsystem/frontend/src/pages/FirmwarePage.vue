<script setup lang="ts">
/** 固件管理页：固件登记与列表、烧录器后端配置与测试、烧录记录查询。 */
import { onMounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { formatTime, parseJsonField } from "../lib/format";
import type { FlasherInfo } from "../lib/types";
import { data, loadFirmware } from "../stores/data";
import { toast } from "../stores/toast";

/** 固件烧录管理页：固件登记入仓（SHA-256 校验和）+ 烧录后端配置与连接测试。 */
const flashers = ref<FlasherInfo[]>([]);
const flasherBackend = ref("");
const flasherConfigText = ref("{}");
const flasherResult = reactive<{ kind: "" | "success" | "error"; text: string }>({ kind: "", text: "" });
const verifying = ref("");
const registerForm = reactive({ source: "", version: "", model: "", description: "" });
const firmwareFile = ref<File | null>(null);
const fileInput = ref<HTMLInputElement | null>(null);

async function loadFlashers() {
  try {
    const [flasherList, config] = await Promise.all([
      api<FlasherInfo[]>("/api/flashers"),
      api<{ backend: string; config: Record<string, unknown> }>("/api/flasher/config"),
    ]);
    flashers.value = flasherList;
    flasherBackend.value = config.backend;
    flasherConfigText.value = JSON.stringify(config.config || {}, null, 2);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function onFileChange(event: Event) {
  firmwareFile.value = (event.target as HTMLInputElement).files?.[0] || null;
}

/** 登记固件：优先上传选择的文件，否则按工作站本地路径入仓。 */
async function register() {
  try {
    const meta = {
      version: registerForm.version.trim(),
      product_model: registerForm.model.trim(),
      description: registerForm.description.trim(),
    };
    let entry: any;
    if (firmwareFile.value) {
      const query = new URLSearchParams({ name: firmwareFile.value.name, ...meta });
      entry = await api(`/api/firmware/upload?${query}`, { method: "POST", body: firmwareFile.value });
    } else {
      const source = registerForm.source.trim();
      if (!source) throw new Error("请填写固件文件路径，或打开文件夹选择固件文件");
      entry = await api("/api/firmware", { method: "POST", body: { source, ...meta } });
    }
    Object.assign(registerForm, { source: "", version: "", model: "", description: "" });
    firmwareFile.value = null;
    if (fileInput.value) fileInput.value.value = "";
    toast(`固件 ${entry.name} v${entry.version} 已登记入仓`, "success");
    await loadFirmware();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 校验固件 SHA-256 与登记一致。 */
async function verify(name: string) {
  verifying.value = name;
  try {
    const result = await api<{ message: string }>(`/api/firmware/${encodeURIComponent(name)}/verify`, { method: "POST" });
    toast(result.message, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    verifying.value = "";
  }
}

/** 解析后端参数文本；不是 JSON 对象时抛出可读错误。 */
function parseFlasherConfig(): Record<string, unknown> {
  const config = parseJsonField(flasherConfigText.value, "烧录后端参数");
  if (!config || Array.isArray(config) || typeof config !== "object") throw new Error("烧录后端参数必须是 JSON 对象");
  return config;
}

async function saveFlasherConfig(showToast = true) {
  const config = parseFlasherConfig();
  const saved = await api<{ backend: string; config: Record<string, unknown> }>("/api/flasher/config", {
    method: "PUT",
    body: { backend: flasherBackend.value, config },
  });
  if (showToast) toast("烧录后端配置已保存", "success");
  return saved;
}

async function onSaveFlasher() {
  try { await saveFlasherConfig(); } catch (error) { toast((error as Error).message, "error"); }
}

const testing = ref(false);

/** 探测烧录后端可用性：用表单里的当前参数直接探测（不保存），通过后再保存。 */
async function testFlasher() {
  if (testing.value) return;
  let config: Record<string, unknown>;
  try {
    config = parseFlasherConfig();
  } catch (error) {
    toast((error as Error).message, "error");
    return;
  }
  testing.value = true;
  flasherResult.kind = "";
  flasherResult.text = "正在检查…";
  try {
    const response = await api<{ ok: boolean; message: string }>("/api/flasher/test", {
      method: "POST",
      body: { backend: flasherBackend.value, config },
    });
    flasherResult.kind = response.ok ? "success" : "error";
    flasherResult.text = response.message;
  } catch (error) {
    flasherResult.kind = "error";
    flasherResult.text = (error as Error).message;
  } finally {
    testing.value = false;
  }
}

onMounted(() => {
  loadFirmware();
  loadFlashers();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>固件烧录管理</h2>
        <p>固件登记入仓并记录 SHA-256 校验和，防止烧入被替换的文件；测试流程通过“固件烧录”动作引用已登记固件。</p>
      </div>
    </div>

    <div class="mes-layout">
      <!-- 固件仓清单：已登记固件及其 SHA-256 校验和 -->
      <article class="card">
        <div class="card-header">
          <div><span class="eyebrow">FIRMWARE REPOSITORY</span><h2>固件仓清单</h2></div>
          <span class="count-badge">{{ data.firmware.length }}</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>固件</th><th>版本 / 型号</th><th>大小</th><th>SHA-256</th><th>登记时间</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="item in data.firmware" :key="item.name">
                <td>
                  <span class="sn-primary">{{ item.name }}</span>
                  <span class="sn-secondary">{{ item.description || "" }}</span>
                </td>
                <td>
                  <span class="sn-primary">v{{ item.version }}</span>
                  <span class="sn-secondary">{{ item.product_model || "通用" }}</span>
                </td>
                <td>{{ (Number(item.size || 0) / 1024).toFixed(1) }} KB</td>
                <td><span class="sn-secondary mono" :title="item.sha256">{{ String(item.sha256 || "").slice(0, 16) }}…</span></td>
                <td>{{ formatTime(item.registered_at) }}</td>
                <td><button class="btn btn-small btn-secondary" :disabled="verifying === item.name" @click="verify(item.name)">校验</button></td>
              </tr>
              <tr v-if="!data.firmware.length"><td colspan="6" class="empty-row">固件仓为空，请先登记固件</td></tr>
            </tbody>
          </table>
        </div>
      </article>

      <!-- 右列：登记固件 + 烧录后端配置 -->
      <div class="stacked-cards">
        <article class="card config-card">
          <div class="card-header"><div><span class="eyebrow">REGISTER</span><h2>登记固件</h2></div></div>
          <form class="config-grid single card-body" @submit.prevent="register">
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
            <div class="field"><label for="firmware-model">适用产品型号（可选）</label><input id="firmware-model" v-model="registerForm.model" placeholder="DEMO-100"></div>
            <div class="field"><label for="firmware-description">说明（可选）</label><input id="firmware-description" v-model="registerForm.description" placeholder="量产固件"></div>
            <button class="btn btn-primary btn-block" type="submit">登记入仓</button>
          </form>
        </article>

        <article class="card config-card">
          <div class="card-header"><div><span class="eyebrow">FLASHER BACKEND</span><h2>烧录后端</h2></div></div>
          <div class="config-grid single card-body">
            <div class="field">
              <label for="flasher-backend">后端类型</label>
              <select id="flasher-backend" v-model="flasherBackend">
                <option v-for="item in flashers" :key="item.name" :value="item.name">{{ item.name }}{{ item.driver_available ? "" : "（驱动缺失）" }} · {{ item.description }}</option>
              </select>
            </div>
            <div class="field">
              <label for="flasher-config">后端参数（JSON）</label>
              <textarea id="flasher-config" v-model="flasherConfigText" class="code-input" rows="6" spellcheck="false" />
              <small>仿真器：step_delay_ms、fail_at_stage；J-Link：chip_name、interface、speed_khz、base_address；外部工具：command、timeout_ms、success_text。</small>
            </div>
          </div>
          <div class="form-actions backend-actions">
            <span v-if="flasherResult.text" :class="flasherResult.kind">{{ testing ? "" : flasherResult.text }}</span>
            <button class="btn btn-secondary" type="button" :disabled="testing" @click="testFlasher">{{ testing ? "检查中…" : "测试连接" }}</button>
            <button class="btn btn-primary" type="button" @click="onSaveFlasher">保存后端配置</button>
          </div>
        </article>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 双栏布局：左固件仓清单（宽），右登记/烧录后端（窄、纵向堆叠） */
.mes-layout { display: grid; grid-template-columns: minmax(0, 1.6fr) minmax(320px, 1fr); gap: 16px; align-items: start; }
.stacked-cards { display: flex; flex-direction: column; gap: 16px; }
.backend-actions { padding: 0 18px 18px; }
@media (max-width: 1100px) { .mes-layout { grid-template-columns: 1fr; } }
</style>
