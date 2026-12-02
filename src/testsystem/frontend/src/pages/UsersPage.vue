<script setup lang="ts">
/** 账号权限页（管理员）：用户创建/启停/重置密码，以及按角色的功能分配。 */
import { onMounted, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatTime, roleText } from "../lib/format";
import type { User } from "../lib/types";
import { session } from "../stores/session";
import { toast } from "../stores/toast";
import AppModal from "../components/AppModal.vue";

/** 账号与角色权限页（仅管理员）：用户列表、新建用户、启停、重置密码与功能分配。 */
const users = ref<User[]>([]);
const featureCatalog = ref<{ key: string; label: string }[]>([]);
const roleDefaults = ref<Record<string, string[]>>({});
const createForm = reactive({ username: "", display_name: "", role: "operator", password: "", features: [] as string[] });

/** 功能分配弹窗：目标用户与勾选中的功能键。 */
const assignTarget = ref<User | null>(null);
const assignFeatures = ref<string[]>([]);
const assignSaving = ref(false);

async function loadUsers() {
  try {
    users.value = await api<User[]>("/api/auth/users");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function loadFeatureCatalog() {
  try {
    const data = await api<{ features: { key: string; label: string }[]; role_defaults: Record<string, string[]> }>("/api/auth/features");
    featureCatalog.value = data.features;
    roleDefaults.value = data.role_defaults;
    createForm.features = [...(data.role_defaults[createForm.role] ?? [])];
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

// 切换角色时带出该角色的默认功能，管理员无需分配
watch(() => createForm.role, (role) => {
  createForm.features = [...(roleDefaults.value[role] ?? [])];
});

function featureLabel(key: string): string {
  return featureCatalog.value.find((item) => item.key === key)?.label ?? key;
}

async function createUser() {
  try {
    await api("/api/auth/users", {
      method: "POST",
      body: {
        username: createForm.username.trim(),
        display_name: createForm.display_name.trim(),
        role: createForm.role,
        password: createForm.password,
        ...(createForm.role === "admin" ? {} : { features: createForm.features }),
      },
    });
    Object.assign(createForm, { username: "", display_name: "", role: "operator", password: "" });
    createForm.features = [...(roleDefaults.value.operator ?? [])];
    toast("用户已创建", "success");
    await loadUsers();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 启用/停用账号。 */
async function toggleUser(user: User) {
  try {
    await api(`/api/auth/users/${encodeURIComponent(user.username)}/enabled`, { method: "PUT", body: { enabled: !user.enabled } });
    toast("账号状态已更新", "success");
    await loadUsers();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

/** 管理员重置他人密码（弹窗输入新密码）。 */
async function resetPassword(user: User) {
  const password = window.prompt(`为用户 ${user.username} 设置新密码（至少 8 位）`);
  if (password === null) return;
  try {
    await api(`/api/auth/users/${encodeURIComponent(user.username)}/password`, { method: "PUT", body: { password } });
    toast("密码已重置，该用户需要重新登录", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

function openAssign(user: User) {
  assignTarget.value = user;
  assignFeatures.value = [...(user.features ?? [])];
}

async function saveAssign() {
  if (!assignTarget.value) return;
  assignSaving.value = true;
  try {
    await api(`/api/auth/users/${encodeURIComponent(assignTarget.value.username)}/features`, {
      method: "PUT",
      body: { features: assignFeatures.value },
    });
    toast(`已更新 ${assignTarget.value.display_name} 的功能分配`, "success");
    assignTarget.value = null;
    await loadUsers();
  } catch (error) {
    toast((error as Error).message, "error");
  } finally {
    assignSaving.value = false;
  }
}

onMounted(() => {
  loadUsers();
  loadFeatureCatalog();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>账号与角色权限</h2>
        <p>管理员拥有全部功能；工程师与操作工的功能由管理员按账号分配，未调整时按角色默认功能生效。</p>
      </div>
    </div>

    <!-- 角色说明卡带：三种角色的职责速览 -->
    <div class="role-summary-grid">
      <article class="role-summary">
        <span class="role-icon admin">AD</span>
        <div><strong>管理员</strong><p>全部功能，含账号管理、功能分配与 MES 集成配置。</p></div>
      </article>
      <article class="role-summary">
        <span class="role-icon engineer">EN</span>
        <div><strong>工程师</strong><p>默认开放流程编排、通讯配置、手动控制、固件烧录与生产/报告，可按账号调整。</p></div>
      </article>
      <article class="role-summary">
        <span class="role-icon operator">OP</span>
        <div><strong>操作工</strong><p>默认仅生产测试与报告中心，扫码执行测试，不可修改任何配置。</p></div>
      </article>
    </div>

    <!-- 下区：左新建用户表单，右用户列表 -->
    <div class="users-layout">
      <article class="card user-create-card">
        <div class="card-header"><div><span class="eyebrow">NEW ACCOUNT</span><h2>新建用户</h2></div></div>
        <form class="user-form" @submit.prevent="createUser">
          <div class="field"><label for="new-username">用户名</label><input id="new-username" v-model="createForm.username" autocomplete="off" placeholder="字母开头，2~32 位" required></div>
          <div class="field"><label for="new-display-name">显示名称</label><input id="new-display-name" v-model="createForm.display_name" placeholder="例如：一班操作员" required></div>
          <div class="field">
            <label for="new-role">角色</label>
            <select id="new-role" v-model="createForm.role">
              <option value="operator">操作工</option>
              <option value="engineer">工程师</option>
              <option value="admin">管理员</option>
            </select>
          </div>
          <div v-if="createForm.role !== 'admin'" class="field">
            <label>功能分配（默认按角色，可调整）</label>
            <div class="feature-checks">
              <label v-for="item in featureCatalog" :key="item.key" class="feature-check">
                <input v-model="createForm.features" type="checkbox" :value="item.key">{{ item.label }}
              </label>
            </div>
          </div>
          <div class="field"><label for="new-password">初始密码</label><input id="new-password" v-model="createForm.password" type="password" autocomplete="new-password" minlength="8" placeholder="至少 8 位" required></div>
          <button class="btn btn-primary btn-block" type="submit">创建用户</button>
        </form>
      </article>

      <article class="card users-card">
        <div class="card-header"><div><span class="eyebrow">ACCESS CONTROL</span><h2>用户列表</h2></div><span class="count-badge">{{ users.length }}</span></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>用户</th><th>角色</th><th>功能</th><th>状态</th><th>更新时间</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="user in users" :key="user.username">
                <td>
                  <span class="sn-primary">{{ user.display_name }}</span>
                  <span class="sn-secondary">{{ user.username }}</span>
                </td>
                <td><span class="badge" :class="user.role === 'admin' ? 'badge-running' : user.role === 'engineer' ? 'badge-pass' : 'badge-idle'">{{ roleText(user.role) }}</span></td>
                <td>
                  <span v-if="user.role === 'admin'" class="sn-secondary">全部功能</span>
                  <template v-else>
                    <span v-for="key in user.features" :key="key" class="feature-chip">{{ featureLabel(key) }}</span>
                    <span v-if="!user.features?.length" class="sn-secondary">未分配</span>
                  </template>
                </td>
                <td><span class="badge" :class="user.enabled ? 'badge-pass' : 'badge-fail'">{{ user.enabled ? "启用" : "停用" }}</span></td>
                <td>{{ formatTime(user.updated_at) }}</td>
                <td>
                  <div class="table-actions">
                    <button v-if="user.role !== 'admin'" class="btn btn-small btn-secondary" @click="openAssign(user)">分配功能</button>
                    <button class="btn btn-small btn-secondary" @click="resetPassword(user)">重置密码</button>
                    <button
                      class="btn btn-small btn-ghost"
                      :disabled="user.username === session.user?.username"
                      @click="toggleUser(user)"
                    >{{ user.enabled ? "停用" : "启用" }}</button>
                  </div>
                </td>
              </tr>
              <tr v-if="!users.length"><td colspan="6" class="empty-row">暂无用户</td></tr>
            </tbody>
          </table>
        </div>
      </article>
    </div>

    <AppModal :open="!!assignTarget" width="440px" @close="assignTarget = null">
      <div class="card-header">
        <div><span class="eyebrow">FEATURE ACCESS</span><h2>分配功能 · {{ assignTarget?.display_name }}</h2></div>
        <button class="modal-close" aria-label="关闭" @click="assignTarget = null">×</button>
      </div>
      <div class="assign-form">
        <p class="assign-tip">勾选 {{ assignTarget?.username }}（{{ roleText(assignTarget?.role) }}）可使用的功能，保存后立即生效。</p>
        <div class="feature-checks">
          <label v-for="item in featureCatalog" :key="item.key" class="feature-check">
            <input v-model="assignFeatures" type="checkbox" :value="item.key">{{ item.label }}
          </label>
        </div>
        <div class="form-actions">
          <button class="btn btn-primary" :disabled="assignSaving" @click="saveAssign">保存分配</button>
          <button class="btn btn-ghost" @click="assignTarget = null">取消</button>
        </div>
      </div>
    </AppModal>
  </div>
</template>

<style scoped>
/* 角色说明卡带：三列等宽，图标气泡按角色分色 */
.role-summary-grid { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 16px; margin-bottom: 18px; }
.role-summary {
  display: flex;
  align-items: center;
  gap: 13px;
  padding: 15px 17px;
  background: var(--card-grad);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  transition: transform .18s, border-color .18s;
}
.role-summary:hover { transform: translateY(-2px); border-color: var(--border-strong); }
.role-icon { display: grid; place-items: center; width: 42px; height: 42px; border-radius: 11px; font-weight: 800; font-size: 14px; flex: none; }
/* 角色图标辉光统一走 color-mix 引用语义令牌，随设计令牌换色 */
.role-icon.admin { background: var(--primary-soft); color: var(--primary-strong); box-shadow: 0 0 12px color-mix(in srgb, var(--primary) 19%, transparent); }
.role-icon.engineer { background: var(--running-soft); color: var(--running); box-shadow: 0 0 12px color-mix(in srgb, var(--running) 19%, transparent); }
.role-icon.operator { background: var(--pass-soft); color: var(--pass); box-shadow: 0 0 12px color-mix(in srgb, var(--pass) 19%, transparent); }
.role-summary strong { font-size: 14px; }
.role-summary p { color: var(--text-2); font-size: 12px; margin-top: 2px; }

/* 下区双栏：左新建用户（窄），右用户列表（宽） */
.users-layout { display: grid; grid-template-columns: 300px minmax(0, 1fr); gap: 16px; align-items: start; }
.user-form { display: flex; flex-direction: column; gap: 13px; padding: 16px 18px 18px; }

/* 功能勾选项与功能芯片 */
.feature-checks { display: flex; flex-wrap: wrap; gap: 7px 14px; padding: 4px 0; }
.feature-check { display: flex; align-items: center; gap: 6px; font-size: 12.5px; cursor: pointer; }
.feature-check input { accent-color: var(--primary); }
.feature-chip { display: inline-block; margin: 1px 4px 1px 0; padding: 2px 8px; background: var(--surface-2); border: 1px solid var(--border); border-radius: 999px; font-size: 11px; color: var(--text-2); }

/* 功能分配弹窗表单 */
.assign-form { display: flex; flex-direction: column; gap: 13px; padding: 16px 18px 18px; }
.assign-tip { color: var(--text-2); font-size: 12.5px; }

/* 窄屏：单栏堆叠 */
@media (max-width: 1000px) { .users-layout, .role-summary-grid { grid-template-columns: 1fr; } }
</style>
