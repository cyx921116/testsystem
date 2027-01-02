<script setup lang="ts">
/** 账号权限页（管理员）：账号列表、新建账号、启停、删除、重置密码，以及按账号的功能分配。 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatTime, roleText } from "../lib/format";
import type { User } from "../lib/types";
import NavIcon from "../components/NavIcon.vue";
import AppModal from "../components/AppModal.vue";
import PasswordInput from "../components/PasswordInput.vue";
import { confirmDialog } from "../stores/confirm";
import { session } from "../stores/session";
import { hubMode } from "../stores/hubMode";
import { toast } from "../stores/toast";

const isHub = hubMode.enabled;
const users = ref<User[]>([]);
const featureCatalog = ref<{ key: string; label: string }[]>([]);
const roleDefaults = ref<Record<string, string[]>>({});
const search = ref("");

/** 三种角色的职责速览（Hub 与终端各自的功能目录不同，说明分开写）。 */
const roleNotes: { role: string; short: string; note: string }[] = isHub
  ? [
    { role: "admin", short: "AD", note: "拥有 Hub 全部功能与账号权限管理；所有权限都只能由管理员分配。" },
    { role: "engineer", short: "EN", note: "默认可看数据与报告、维护流程 / 固件 / 维修；回收站、终端、更新等权限可由管理员勾选。" },
    { role: "operator", short: "OP", note: "默认可查看数据看板、统计与测试报告；任何功能和系统管理权限都可由管理员按账号分配。" },
  ]
  : [
    { role: "admin", short: "AD", note: "拥有全部功能，含账号管理、系统设置与删除报告。" },
    { role: "engineer", short: "EN", note: "默认开放生产、老化、报告、流程编排、通讯配置、手动控制与固件烧录（不含 MES 集成），可按账号调整。" },
    { role: "operator", short: "OP", note: "默认开放生产测试、老化测试与报告中心：扫码执行测试，不可修改任何配置。" },
  ];

/** Hub 功能较多，按用途分组展示勾选项（键与 hub/features.py 的 FEATURES 对应）。 */
const hubFeatureGroups: { label: string; keys: string[] }[] = [
  { label: "数据查询", keys: ["dashboard", "aging", "flash", "items", "camera", "stations", "audit", "trace", "reports"] },
  { label: "工程与报告维护", keys: ["scripts", "firmware", "repairs", "reports_trash"] },
  { label: "系统管理", keys: ["terminals", "sites", "uplink", "update", "system"] },
];

const featureGroups = computed(() => {
  if (!isHub) return [] as { label: string; items: { key: string; label: string }[] }[];
  const byKey = new Map(featureCatalog.value.map((item) => [item.key, item]));
  const groups = hubFeatureGroups
    .map((group) => ({
      label: group.label,
      items: group.keys.map((key) => byKey.get(key)).filter((item): item is { key: string; label: string } => Boolean(item)),
    }))
    .filter((group) => group.items.length > 0);
  const groupedKeys = new Set(groups.flatMap((group) => group.items.map((item) => item.key)));
  const rest = featureCatalog.value.filter((item) => !groupedKeys.has(item.key));
  if (rest.length) groups.push({ label: "其他功能", items: rest });
  return groups;
});

const filteredUsers = computed(() => {
  const keyword = search.value.trim().toLowerCase();
  if (!keyword) return users.value;
  return users.value.filter((user) =>
    user.username.toLowerCase().includes(keyword) || (user.display_name || "").toLowerCase().includes(keyword));
});

/** 长列表先渲染前几页：几千个账号整表一次渲染要几秒，搜索时收窄、要看后面的点“显示更多”渐进展开。 */
const PAGE_SIZE = 200;
const visibleCount = ref(PAGE_SIZE);
watch(search, () => { visibleCount.value = PAGE_SIZE; });
const visibleUsers = computed(() => filteredUsers.value.slice(0, visibleCount.value));
const hiddenCount = computed(() => Math.max(0, filteredUsers.value.length - visibleUsers.value.length));
function showMoreUsers() { visibleCount.value += PAGE_SIZE; }

/** 就地更新/移除一行：启停、分配功能、删除后不再整表重拉（几千个账号时全量刷新要 1~2 秒）。 */
function replaceUser(updated: User) {
  const index = users.value.findIndex((item) => item.username === updated.username);
  if (index >= 0) users.value.splice(index, 1, updated);
}

async function loadUsers() {
  try {
    users.value = await api<User[]>("/api/auth/users");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function loadFeatureCatalog() {
  try {
    const result = await api<{ features: { key: string; label: string }[]; role_defaults: Record<string, string[]> }>("/api/auth/features");
    featureCatalog.value = result.features;
    roleDefaults.value = result.role_defaults;
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function featureLabel(key: string): string {
  return featureCatalog.value.find((item) => item.key === key)?.label ?? key;
}

// ---------- 新建账号 ----------

const createOpen = ref(false);
const creating = ref(false);
const createForm = reactive({ username: "", displayName: "", role: "operator", password: "", features: [] as string[] });

function openCreate() {
  Object.assign(createForm, { username: "", displayName: "", role: "operator", password: "" });
  createForm.features = [...(roleDefaults.value.operator ?? [])];
  createOpen.value = true;
}

// 切换角色时带出该角色的默认功能，管理员无需分配
watch(() => createForm.role, (role) => {
  createForm.features = [...(roleDefaults.value[role] ?? [])];
});

async function createUser() {
  if (creating.value) return;
  creating.value = true;
  const username = createForm.username.trim();
  try {
    const created = await api<User>("/api/auth/users", {
      method: "POST",
      body: {
        username,
        display_name: createForm.displayName.trim(),
        role: createForm.role,
        password: createForm.password,
        ...(createForm.role === "admin" ? {} : { features: createForm.features }),
      },
    });
    createOpen.value = false;
    toast(`账号 ${username} 已创建`, "success");
    users.value.push(created);
    // 与后端列表的顺序（角色、用户名）保持一致，新行落在它该在的位置
    users.value.sort((a, b) => a.role.localeCompare(b.role) || a.username.localeCompare(b.username));
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    creating.value = false;
  }
}

// ---------- 启停 / 删除 / 重置密码 ----------

/** 启用/停用账号：停用会让对方立即下线，先确认。 */
async function toggleUser(user: User) {
  if (user.enabled) {
    const ok = await confirmDialog({
      title: "停用账号",
      message: `停用 ${user.display_name}（${user.username}）？对方会立即下线，直到重新启用。`,
      confirmLabel: "停用",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    const updated = await api<User>(`/api/auth/users/${encodeURIComponent(user.username)}/enabled`, { method: "PUT", body: { enabled: !user.enabled } });
    toast(`账号 ${user.username} 已${user.enabled ? "停用" : "启用"}`, "success");
    replaceUser(updated);
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 删除已停用的账号：不可恢复，先确认。启用中的账号要先停用才能删；历史报告和操作日志按用户名保留。 */
const deleting = ref(false);

async function deleteUser(user: User) {
  const ok = await confirmDialog({
    title: "删除账号",
    message: `删除 ${user.display_name}（${user.username}）？删除后不可恢复；历史报告和操作日志仍按用户名保留。`,
    confirmLabel: "删除",
    danger: true,
  });
  if (!ok || deleting.value) return;
  deleting.value = true;
  try {
    await api(`/api/auth/users/${encodeURIComponent(user.username)}`, { method: "DELETE" });
    toast(`账号 ${user.username} 已删除`, "success");
    const index = users.value.findIndex((item) => item.username === user.username);
    if (index >= 0) users.value.splice(index, 1);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    deleting.value = false;
  }
}

/** 管理员重置他人密码：弹窗输入两次新密码。 */
const resetTarget = ref<User | null>(null);
const resetForm = reactive({ password: "", confirm: "" });
const resetting = ref(false);

function openReset(user: User) {
  resetTarget.value = user;
  resetForm.password = "";
  resetForm.confirm = "";
}

async function submitReset() {
  if (!resetTarget.value || resetting.value) return;
  if (resetForm.password !== resetForm.confirm) {
    toast("两次输入的新密码不一致", "error");
    return;
  }
  resetting.value = true;
  try {
    const result = await api<{ message: string }>(`/api/auth/users/${encodeURIComponent(resetTarget.value.username)}/password`, {
      method: "PUT",
      body: { password: resetForm.password },
    });
    toast(result.message, "success");
    resetTarget.value = null;
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    resetting.value = false;
  }
}

// ---------- 功能分配 ----------

const assignTarget = ref<User | null>(null);
const assignFeatures = ref<string[]>([]);
const assignSaving = ref(false);

function openAssign(user: User) {
  assignTarget.value = user;
  assignFeatures.value = [...(user.features ?? [])];
}

async function saveAssign() {
  if (!assignTarget.value || assignSaving.value) return;
  assignSaving.value = true;
  try {
    const updated = await api<User>(`/api/auth/users/${encodeURIComponent(assignTarget.value.username)}/features`, {
      method: "PUT",
      body: { features: assignFeatures.value },
    });
    toast(`已更新 ${assignTarget.value.display_name} 的功能分配`, "success");
    assignTarget.value = null;
    replaceUser(updated);
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    assignSaving.value = false;
  }
}

onMounted(() => {
  void loadUsers();
  void loadFeatureCatalog();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>账号与角色权限</h2>
        <p v-if="isHub">管理员拥有全部功能；工程师与操作工的所有权限（数据查询、流程固件、维修、报告回收站、终端、上报、更新、系统维护等）都由管理员在此按账号勾选分配，保存后立即生效。只有管理员能进入本页分配权限。</p>
        <p v-else>管理员拥有全部功能；工程师与操作工的功能按账号分配。本地与 Hub 双向同步：任一端修改后自动上传到 Hub 并分发到其它终端，同名账号冲突时以最后修改的最新版本为准。</p>
      </div>
      <button class="btn btn-primary" type="button" @click="openCreate"><NavIcon name="plus" />新建账号</button>
    </div>

    <!-- 角色说明：一行三张小卡，与下面的角色徽标同色 -->
    <div class="role-strip">
      <article v-for="item in roleNotes" :key="item.role" class="role-note" :class="item.role">
        <span class="role-icon">{{ item.short }}</span>
        <div><strong>{{ roleText(item.role) }}</strong><p>{{ item.note }}</p></div>
      </article>
    </div>

    <article class="card">
      <div class="card-header">
        <div><span class="eyebrow">ACCOUNTS</span><h2>账号列表</h2></div>
        <div class="toolbar-actions">
          <input v-model="search" class="input user-search" placeholder="搜索用户名或显示名称" spellcheck="false">
          <span class="count-badge">{{ users.length }}</span>
        </div>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>用户</th><th>角色</th><th>可用功能</th><th>状态</th><th>更新时间</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="user in visibleUsers" :key="user.username">
              <td>
                <span class="sn-primary">{{ user.display_name || user.username }}<span v-if="user.username === session.user?.username" class="me-tag">当前登录</span></span>
                <span class="sn-secondary">{{ user.username }}</span>
              </td>
              <td><span class="badge" :class="`badge-${user.role === 'admin' ? 'running' : user.role === 'engineer' ? 'pass' : 'idle'}`">{{ roleText(user.role) }}</span></td>
              <td>
                <span v-if="user.role === 'admin'" class="sn-secondary">全部功能</span>
                <template v-else>
                  <span v-for="key in user.features" :key="key" class="feature-chip">{{ featureLabel(key) }}</span>
                  <span v-if="!user.features?.length" class="sn-secondary">未分配</span>
                </template>
              </td>
              <td><span class="badge" :class="user.enabled ? 'badge-pass' : 'badge-fail'">{{ user.enabled ? "启用" : "停用" }}</span></td>
              <td class="num">{{ formatTime(user.updated_at) }}</td>
              <td>
                <div class="table-actions">
                  <button v-if="user.role !== 'admin'" class="btn btn-small btn-secondary" @click="openAssign(user)">分配功能</button>
                  <button class="btn btn-small btn-secondary" @click="openReset(user)">重置密码</button>
                  <button
                    class="text-button"
                    :class="{ danger: user.enabled }"
                    :disabled="user.username === session.user?.username"
                    :title="user.username === session.user?.username ? '不能停用当前登录的账号' : ''"
                    @click="toggleUser(user)"
                  >{{ user.enabled ? "停用" : "启用" }}</button>
                  <button
                    v-if="!user.enabled"
                    class="text-button danger"
                    :disabled="!user.deletable"
                    :title="user.deletable ? '删除后不可恢复；历史报告和操作日志保留' : '内置账号只能停用，不能删除'"
                    @click="deleteUser(user)"
                  >删除</button>
                </div>
              </td>
            </tr>
            <tr v-if="hiddenCount > 0">
              <td colspan="6" class="load-more-row">
                <button class="btn btn-ghost btn-small" type="button" @click="showMoreUsers">显示更多（还有 {{ hiddenCount }} 个）</button>
              </td>
            </tr>
            <tr v-if="!filteredUsers.length"><td colspan="6" class="empty-row">{{ search ? "没有匹配的账号" : "暂无账号" }}</td></tr>
          </tbody>
        </table>
      </div>
    </article>

    <!-- 新建账号 -->
    <AppModal :open="createOpen" title="新建账号" eyebrow="NEW ACCOUNT" width="560px" @close="createOpen = false">
      <form id="create-user-form" class="config-grid" @submit.prevent="createUser">
        <div class="field">
          <label for="new-username">用户名</label>
          <input id="new-username" v-model="createForm.username" autocomplete="off" placeholder="字母开头，2~32 位" required>
        </div>
        <div class="field">
          <label for="new-display-name">显示名称</label>
          <input id="new-display-name" v-model="createForm.displayName" placeholder="例如：一班操作员" required>
        </div>
        <div class="field">
          <label for="new-role">角色</label>
          <select id="new-role" v-model="createForm.role">
            <option value="operator">操作工</option>
            <option value="engineer">工程师</option>
            <option value="admin">管理员</option>
          </select>
        </div>
        <div class="field">
          <label for="new-password">初始密码</label>
          <PasswordInput id="new-password" v-model="createForm.password" autocomplete="new-password" minlength="8" maxlength="128" placeholder="至少 8 位" required />
        </div>
        <div v-if="createForm.role !== 'admin'" class="field span-2">
          <label>可用功能（已按角色默认勾选，可调整）</label>
          <div v-if="featureGroups.length" class="feature-groups">
            <div v-for="group in featureGroups" :key="group.label" class="feature-group">
              <div class="feature-group-title">{{ group.label }}</div>
              <div class="feature-checks">
                <label v-for="item in group.items" :key="item.key" class="checkbox-card" :class="{ checked: createForm.features.includes(item.key) }">
                  <input v-model="createForm.features" type="checkbox" :value="item.key">{{ item.label }}
                </label>
              </div>
            </div>
          </div>
          <div v-else class="feature-checks">
            <label v-for="item in featureCatalog" :key="item.key" class="checkbox-card" :class="{ checked: createForm.features.includes(item.key) }">
              <input v-model="createForm.features" type="checkbox" :value="item.key">{{ item.label }}
            </label>
          </div>
        </div>
      </form>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="createOpen = false">取消</button>
        <button class="btn btn-primary" type="submit" form="create-user-form" :disabled="creating">{{ creating ? "创建中…" : "创建账号" }}</button>
      </template>
    </AppModal>

    <!-- 重置密码 -->
    <AppModal :open="!!resetTarget" title="重置密码" :eyebrow="resetTarget ? `${resetTarget.display_name} · ${resetTarget.username}` : ''" width="440px" @close="resetTarget = null">
      <form id="reset-password-form" class="config-grid single" @submit.prevent="submitReset">
        <p class="form-tip">重置后对方需要用新密码重新登录。</p>
        <div class="field">
          <label for="reset-password">新密码</label>
          <PasswordInput id="reset-password" v-model="resetForm.password" autocomplete="new-password" minlength="8" maxlength="128" placeholder="8~128 位" required />
        </div>
        <div class="field">
          <label for="reset-password-confirm">确认新密码</label>
          <PasswordInput id="reset-password-confirm" v-model="resetForm.confirm" autocomplete="new-password" minlength="8" required />
        </div>
      </form>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="resetTarget = null">取消</button>
        <button class="btn btn-primary" type="submit" form="reset-password-form" :disabled="resetting">{{ resetting ? "保存中…" : "重置密码" }}</button>
      </template>
    </AppModal>

    <!-- 分配功能 -->
    <AppModal :open="!!assignTarget" title="分配功能" :eyebrow="assignTarget ? `${assignTarget.display_name} · ${assignTarget.username}` : ''" width="640px" @close="assignTarget = null">
      <p class="form-tip">勾选 {{ assignTarget?.username }}（{{ roleText(assignTarget?.role) }}）可以使用的功能，保存后立即生效。</p>
      <div v-if="featureGroups.length" class="assign-toolbar">
        <button class="btn btn-ghost btn-small" type="button" @click="assignFeatures = featureCatalog.map((item) => item.key)">全选</button>
        <button class="btn btn-ghost btn-small" type="button" @click="assignFeatures = []">清空</button>
      </div>
      <div v-if="featureGroups.length" class="feature-groups">
        <div v-for="group in featureGroups" :key="group.label" class="feature-group">
          <div class="feature-group-title">{{ group.label }}</div>
          <div class="feature-checks">
            <label v-for="item in group.items" :key="item.key" class="checkbox-card" :class="{ checked: assignFeatures.includes(item.key) }">
              <input v-model="assignFeatures" type="checkbox" :value="item.key">{{ item.label }}
            </label>
          </div>
        </div>
      </div>
      <div v-else class="feature-checks">
        <label v-for="item in featureCatalog" :key="item.key" class="checkbox-card" :class="{ checked: assignFeatures.includes(item.key) }">
          <input v-model="assignFeatures" type="checkbox" :value="item.key">{{ item.label }}
        </label>
      </div>
      <template #footer>
        <button class="btn btn-ghost" type="button" @click="assignTarget = null">取消</button>
        <button class="btn btn-primary" type="button" :disabled="assignSaving" @click="saveAssign">{{ assignSaving ? "保存中…" : "保存分配" }}</button>
      </template>
    </AppModal>
  </div>
</template>

<style scoped>
.btn :deep(svg) { width: 15px; height: 15px; }

/* 角色说明：一行三张小卡 */
.role-strip { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
.role-note {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  padding: 12px 14px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.role-icon {
  display: grid;
  place-items: center;
  width: 34px;
  height: 34px;
  border-radius: 9px;
  font-size: 12.5px;
  font-weight: 800;
  flex: none;
}
.role-note.admin .role-icon { background: var(--running-soft); color: var(--running); }
.role-note.engineer .role-icon { background: var(--pass-soft); color: var(--pass); }
.role-note.operator .role-icon { background: var(--pending-soft); color: var(--pending); }
.role-note strong { font-size: 13.5px; }
.role-note p { margin-top: 2px; color: var(--text-3); font-size: 12px; line-height: 1.55; }

.user-search { width: 240px; max-width: 100%; height: 32px; padding: 0 10px; font-size: 12.5px; }
.load-more-row { text-align: center; }
/* 用户、时间、操作列不折行；空间不够时让“可用功能”的功能芯片换行 */
.data-table td:nth-child(1), .data-table td:nth-child(5), .data-table td:nth-child(6) { white-space: nowrap; }
.data-table .table-actions { flex-wrap: nowrap; }
.me-tag { margin-left: 8px; padding: 1px 7px; border: 1px solid var(--primary-border); border-radius: 999px; color: var(--primary-strong); font-size: 11px; font-weight: 600; vertical-align: 1px; }
.feature-chip { display: inline-block; margin: 1px 4px 1px 0; padding: 2px 8px; background: var(--surface-2); border: 1px solid var(--border); border-radius: 999px; font-size: 11.5px; color: var(--text-2); white-space: nowrap; }

/* 功能勾选：两列的描边小卡，勾上后高亮 */
.feature-groups { display: flex; flex-direction: column; gap: 14px; }
.feature-group-title { margin-bottom: 6px; font-size: 12.5px; font-weight: 600; color: var(--text-2); }
.assign-toolbar { display: flex; justify-content: flex-end; gap: 6px; margin: -6px 0 12px; }
.feature-checks { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.checkbox-card {
  display: flex;
  align-items: center;
  gap: 9px;
  min-height: 36px;
  padding: 6px 11px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface-2);
  font-size: 13px;
  cursor: pointer;
  transition: border-color .12s, background .12s;
}
.checkbox-card:hover { border-color: var(--border-strong); }
.checkbox-card input { width: 15px; height: 15px; margin: 0; accent-color: var(--primary); flex: none; }
.checkbox-card.checked { border-color: var(--primary-border); background: var(--primary-soft); }
.form-tip { margin: 0 0 14px; color: var(--text-2); font-size: 12.5px; line-height: 1.6; }

@media (max-width: 1000px) { .role-strip { grid-template-columns: 1fr; } .user-search { width: 180px; } }
@media (max-width: 600px) { .feature-checks { grid-template-columns: 1fr; } }
</style>
