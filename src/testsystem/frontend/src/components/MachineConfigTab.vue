<script setup lang="ts">
/**
 * 机器配置标签页：读写设备 SD 卡 config.txt（官方控制器同源的键目录）。
 *
 * - 取值：config-get sd <key>（逐键查询；后端手动会话是单锁且设备忙时直接拒绝不排队，
 *   所以整页取值必须逐条顺序下发，读到的值即时上屏，不再等整页读完）；
 * - 写入：改过的键统一「应用」，逐键 config-set sd <key> <value>，失败的键逐条提示；
 * - 恢复页：恢复默认（RESTORE）/ 保存为默认（DEFAULT）走 config-restore / config-default，
 *   与官方控制器一致要求输入大写确认词防误触。
 * 需要先连接设备（与手动控制/设备诊断共享同一连接）。
 */
import { computed, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { MACHINE_CONFIG_GROUPS, MACHINE_CONFIG_KEYS, type MachineConfigEntry } from "../lib/machineConfig";
import { connected } from "../stores/carveraConnection";
import { toast } from "../stores/toast";

type Section = "basic" | "advanced" | "restore";
const section = ref<Section>("basic");
const loading = ref(false);
/** 本轮已读到的键数（工具栏按钮上显示进度） */
const readCount = ref(0);
const applying = ref(false);
const values = reactive<Record<string, string>>({});
const failed = reactive<Record<string, string>>({});
const dirty = reactive<Record<string, boolean>>({});
const failedKeys = computed(() => Object.keys(failed));
const dirtyKeys = computed(() => Object.keys(dirty).filter((key) => dirty[key]));
const sections = [
  { key: "basic" as Section, label: "基础" },
  { key: "advanced" as Section, label: "高级" },
  { key: "restore" as Section, label: "恢复" },
];

async function execute<T>(operation: string, params: Record<string, unknown>): Promise<T> {
  const result = await api<{ result: T }>("/api/manual/carvera/execute", {
    method: "POST",
    body: { operation, params },
  });
  return result.result;
}

/**
 * 读取轮次令牌：后端手动会话单锁、设备忙时直接拒绝（不排队），并发多条 config_get 只会有一条拿到锁，
 * 其余全部报「设备忙」——整页取值必须逐键串行下发。重新读取/断开时令牌递增，旧轮次读完当前键就停。
 */
let loadGeneration = 0;

/** 逐键串行读取当前值并记录原始值：失败的键记进 failed（值留空），不阻塞其他键。 */
async function loadAllWithOriginals() {
  const generation = ++loadGeneration;
  loading.value = true;
  readCount.value = 0;
  Object.keys(failed).forEach((key) => delete failed[key]);
  Object.keys(dirty).forEach((key) => delete dirty[key]);
  for (const key of MACHINE_CONFIG_KEYS) {
    if (generation !== loadGeneration || !connected.value) return;
    await loadOne(key);
    readCount.value += 1;
  }
  loading.value = false;
}

/** 设备返回的当前值（dirty 判定的基准）。 */
const originals = reactive<Record<string, string>>({});
function originalOf(entry: MachineConfigEntry): string {
  return originals[entry.key] ?? "";
}

async function loadOne(key: string) {
  // 读取期间（值是逐条上屏的）用户已经改过的键不覆盖：它的原值留空，按「未应用」处理
  if (dirty[key]) return;
  try {
    originals[key] = String(await execute<string>("config_get", { key }));
    values[key] = originals[key];
    delete failed[key];
  } catch (error) {
    failed[key] = (error as Error).message;
  }
}

// connected 首次转真时整页取值；断开时让在途的读取轮次停在当前键，不再对已断开的会话继续下发
watch(connected, (value) => {
  if (value) void loadAllWithOriginals();
  else {
    loadGeneration += 1;
    loading.value = false;
  }
}, { immediate: true });

function onEdit(entry: MachineConfigEntry, value: string) {
  values[entry.key] = value;
  dirty[entry.key] = value !== originalOf(entry);
}

/** 应用：逐键写回改过的键；失败的键保留 dirty 以便再次应用。 */
async function apply() {
  const targets = dirtyKeys.value;
  if (!targets.length) return;
  applying.value = true;
  const failures: string[] = [];
  for (const key of targets) {
    try {
      await execute("config_set", { key, value: values[key] ?? "" });
      originals[key] = values[key] ?? "";
      delete dirty[key];
      delete failed[key];
    } catch (error) {
      failed[key] = (error as Error).message;
      failures.push(`${key}：${(error as Error).message}`);
    }
  }
  applying.value = false;
  if (failures.length) toast(`部分参数写入失败：${failures.join("；")}`, "error");
  else toast(`已写入 ${targets.length} 个参数`, "success");
}

// ---------- 恢复 ----------
const restoreWord = ref("");
const defaultWord = ref("");

async function restoreDefaults() {
  if (restoreWord.value !== "RESTORE") {
    toast("请先输入大写 RESTORE 确认恢复默认", "error");
    return;
  }
  try {
    await execute("config_restore", {});
    toast("已恢复默认设置", "success");
    restoreWord.value = "";
    await loadAllWithOriginals();
  } catch (error) {
    toast(`恢复失败：${(error as Error).message}`, "error");
  }
}

async function saveAsDefault() {
  if (defaultWord.value !== "DEFAULT") {
    toast("请先输入大写 DEFAULT 确认保存为默认", "error");
    return;
  }
  try {
    await execute("config_default", {});
    toast("已将当前设置保存为默认", "success");
    defaultWord.value = "";
  } catch (error) {
    toast(`保存失败：${(error as Error).message}`, "error");
  }
}

const groupsBySection = computed(() =>
  MACHINE_CONFIG_GROUPS.filter((group) => group.section === section.value),
);
</script>

<template>
  <div class="machine-config">
    <div class="config-toolbar">
      <div class="section-tabs">
        <button
          v-for="item in sections"
          :key="item.key"
          type="button"
          class="section-tab"
          :class="{ active: section === item.key }"
          @click="section = item.key"
        >{{ item.label }}</button>
      </div>
      <div class="config-toolbar-right">
        <span v-if="dirtyKeys.length" class="config-dirty">{{ dirtyKeys.length }} 个参数未应用</span>
        <button
          type="button"
          class="btn btn-primary"
          :disabled="!connected || applying || !dirtyKeys.length"
          @click="apply"
        >{{ applying ? "写入中…" : "应用" }}</button>
        <button type="button" class="btn btn-secondary" :disabled="!connected || loading" @click="loadAllWithOriginals">
          {{ loading ? `读取中 ${readCount}/${MACHINE_CONFIG_KEYS.length}` : "重新读取" }}
        </button>
      </div>
    </div>

    <div v-if="!connected" class="config-empty">连接设备后可读取与修改机器配置（与手动控制共享同一连接）。</div>

    <!-- 读取期间照常渲染分组：逐键串行取值要几秒，读到的值即时上屏，进度见工具栏按钮 -->
    <template v-else>
      <div v-if="section !== 'restore'" class="config-groups">
        <div v-for="group in groupsBySection" :key="group.group" class="config-group">
          <div class="config-group-title">{{ group.group }}</div>
          <div v-for="entry in group.entries" :key="entry.key" class="config-entry" :class="{ failed: failed[entry.key], dirty: dirty[entry.key] }">
            <div class="config-entry-info">
              <div class="config-entry-title">
                {{ entry.title }}
                <span v-if="dirty[entry.key]" class="config-chip">未应用</span>
                <em v-if="entry.default" class="config-default" :title="`出厂默认 ${entry.default}`">默认 {{ entry.default }}</em>
              </div>
              <small v-if="entry.desc" class="config-entry-desc">{{ entry.desc }}</small>
              <small v-if="failed[entry.key]" class="config-entry-failed">读取失败：{{ failed[entry.key] }}</small>
              <code v-if="failed[entry.key] === undefined" class="config-key">{{ entry.key }}</code>
            </div>
            <div class="config-entry-editor">
              <label v-if="entry.type === 'bool'" class="config-switch">
                <input
                  type="checkbox"
                  :checked="(values[entry.key] || '').toLowerCase() === 'true'"
                  @change="onEdit(entry, ($event.target as HTMLInputElement).checked ? 'true' : 'false')"
                >
              </label>
              <select
                v-else-if="entry.type === 'options'"
                :value="values[entry.key] || ''"
                @change="onEdit(entry, ($event.target as HTMLSelectElement).value)"
              >
                <option v-for="option in entry.options" :key="option" :value="option">{{ option }}</option>
              </select>
              <input
                v-else
                :type="entry.type === 'numeric' ? 'text' : 'text'"
                inputmode="decimal"
                :value="values[entry.key] ?? ''"
                spellcheck="false"
                @input="onEdit(entry, ($event.target as HTMLInputElement).value)"
              >
            </div>
          </div>
        </div>
        <div v-if="failedKeys.length" class="config-failed-note">{{ failedKeys.length }} 个键读取失败（上方红框列出），不影响其余参数读写。</div>
      </div>

      <div v-else class="config-restore">
        <div class="config-entry">
          <div class="config-entry-info">
            <div class="config-entry-title">恢复默认设置</div>
            <small class="config-entry-desc">输入大写字母 'RESTORE' 确认恢复（config.txt 全部参数回到出厂默认）</small>
          </div>
          <div class="config-restore-editor">
            <input v-model="restoreWord" type="text" placeholder="RESTORE" spellcheck="false">
            <button type="button" class="btn btn-danger" :disabled="!connected" @click="restoreDefaults">恢复默认设置</button>
          </div>
        </div>
        <div class="config-entry">
          <div class="config-entry-info">
            <div class="config-entry-title">将当前设置保存为默认</div>
            <small class="config-entry-desc">输入大写字母 'DEFAULT' 保存为默认（当前 config.txt 固化为开机默认）</small>
          </div>
          <div class="config-restore-editor">
            <input v-model="defaultWord" type="text" placeholder="DEFAULT" spellcheck="false">
            <button type="button" class="btn btn-secondary" :disabled="!connected" @click="saveAsDefault">保存为默认</button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.machine-config { display: flex; flex-direction: column; gap: 10px; min-height: 0; }
.config-toolbar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; }
.section-tabs { display: inline-flex; flex-wrap: wrap; max-width: 100%; border: 1px solid var(--border-strong); border-radius: 8px; overflow: hidden; }
.section-tab { padding: 6px 18px; border: none; background: var(--surface); color: var(--text-2); font-size: 12px; cursor: pointer; }
.section-tab + .section-tab { border-left: 1px solid var(--border); }
.section-tab.active { background: var(--primary-soft); color: var(--primary-strong); font-weight: 700; }
.config-toolbar-right { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; min-width: 0; }
.config-dirty { color: var(--warning); font-size: 11.5px; }
.config-empty { padding: 40px 16px; color: var(--text-3); text-align: center; font-size: 12.5px; }
.config-groups { display: flex; flex-direction: column; gap: 14px; overflow-y: auto; min-height: 0; padding-bottom: 12px; }
.config-group { border: 1px solid var(--border); border-radius: 8px; background: var(--surface); padding: 10px 12px; }
.config-group-title { font-weight: 700; color: var(--text); font-size: 12.5px; margin-bottom: 6px; }
.config-entry { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px 14px; padding: 7px 4px; border-top: 1px solid var(--border); }
.config-entry:first-of-type, .config-group-title + .config-entry { border-top: none; }
.config-entry.dirty { background: var(--warning-soft); border-radius: 6px; }
.config-entry.failed { background: var(--fail-soft); border-radius: 6px; }
.config-entry-info { min-width: 0; flex: 1 1 220px; }
.config-entry-title { color: var(--text); font-size: 12px; font-weight: 600; display: flex; align-items: center; gap: 6px; }
.config-chip { padding: 1px 6px; border-radius: 4px; color: var(--warning); background: var(--warning-soft); font-size: 10px; font-weight: 700; }
.config-default { color: var(--text-3); font-size: 10px; font-style: normal; }
.config-entry-desc { display: block; color: var(--text-3); font-size: 10.5px; }
.config-entry-failed { display: block; color: var(--fail); font-size: 10.5px; }
.config-key { display: block; color: var(--text-3); font-size: 9.5px; opacity: .7; }
.config-entry-editor { display: flex; align-items: center; gap: 6px; min-width: 0; max-width: 100%; }
.config-entry-editor input, .config-entry-editor select { min-width: 0; width: 190px; max-width: 100%; padding: 5px 8px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 11.5px; }
.config-switch input { width: 17px; height: 17px; accent-color: var(--primary); }
.config-restore { display: flex; flex-direction: column; gap: 12px; }
.config-restore .config-entry { border: 1px dashed var(--border-strong); border-radius: 8px; padding: 12px; }
.config-restore-editor { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; flex: none; max-width: 100%; }
.config-restore-editor input { width: min(130px, 100%); padding: 6px 8px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 11.5px; }
@media (max-width: 700px) {
  .config-entry { align-items: stretch; flex-direction: column; }
  .config-entry-editor { justify-content: flex-start; }
  .config-entry-editor input, .config-entry-editor select { flex: 1 1 auto; width: auto; }
  .config-restore-editor { width: 100%; }
  .config-restore-editor input { flex: 1 1 100px; }
}
.btn { padding: 6px 14px; border-radius: 6px; border: 1px solid var(--border-strong); cursor: pointer; font-size: 12px; }
.btn:disabled { opacity: .45; cursor: not-allowed; }
.btn-primary { background: var(--primary); border-color: var(--primary); color: #fff; }
.btn-secondary { background: var(--surface); color: var(--text); }
.btn-danger { background: var(--fail); border-color: var(--fail); color: #fff; }
.config-failed-note { color: var(--text-3); font-size: 11px; }
</style>
