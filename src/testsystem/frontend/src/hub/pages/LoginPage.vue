<script setup lang="ts">
/**
 * 控制台登录页：用户名 + 密码。不显示“默认账号”快捷提示——主服务端对异地同事开放，
 * 初始密码不该出现在登录页上（要换初始密码请找管理员或看部署文档）。
 */
import { onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { login } from "../../stores/session";
import { hubConsole } from "../stores/console";
import { landingPath } from "../router";
import PasswordInput from "../../components/PasswordInput.vue";

const route = useRoute();
const router = useRouter();
const username = ref("");
const password = ref("");
const error = ref("");
const busy = ref(false);
const firstField = ref<HTMLInputElement | null>(null);

async function submit() {
  if (busy.value) return;
  if (!username.value.trim() || !password.value) {
    error.value = "请输入用户名和密码";
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    await login(username.value.trim(), password.value);
    password.value = "";
    await router.replace(landingPath(String(route.query.redirect || "/")));
  } catch (failure) {
    error.value = (failure as Error).message || "登录失败";
    password.value = "";
    firstField.value?.focus();
  } finally {
    busy.value = false;
  }
}

onMounted(() => firstField.value?.focus());
</script>

<template>
  <main class="login-wrap">
    <!-- 背景装饰：同心轨道与几颗数据节点 -->
    <svg class="login-orbit" viewBox="0 0 1200 800" preserveAspectRatio="xMidYMid slice" aria-hidden="true">
      <g fill="none" stroke="rgba(34, 211, 238, .13)" stroke-width="1">
        <ellipse cx="600" cy="400" rx="520" ry="300" />
        <ellipse cx="600" cy="400" rx="410" ry="236" />
        <ellipse cx="600" cy="400" rx="300" ry="172" />
        <ellipse cx="600" cy="400" rx="190" ry="108" stroke="rgba(59, 130, 246, .16)" />
      </g>
      <g fill="none" stroke="rgba(96, 156, 255, .08)" stroke-width="1">
        <path d="M80 400h1040M600 100v600M214 184l772 432M986 184 214 616" />
      </g>
      <circle cx="150" cy="250" r="3.5" fill="#22d3ee" />
      <circle cx="1044" cy="548" r="4.5" fill="#3b82f6" />
      <circle cx="912" cy="176" r="3" fill="#34d399" />
      <circle cx="268" cy="632" r="3" fill="#fbbf24" />
      <circle cx="600" cy="100" r="2.5" fill="#8ecbff" />
    </svg>

    <form class="login-card" @submit.prevent="submit">
      <i class="corner tl" /><i class="corner tr" /><i class="corner bl" /><i class="corner br" />
      <span class="eyebrow">PILOT · {{ hubConsole.cloud ? "CLOUD" : "HUB" }}</span>
      <h1>{{ hubConsole.cloud ? "云端汇总服务" : "测试数据云" }}</h1>
      <p class="lead">
        {{ hubConsole.cloud
          ? "各厂测试数据的汇总视图：看板、统计、报告与追溯。"
          : "生产数据看板、测试流程与固件下发、产品与工站主数据，都在这里。" }}
      </p>
      <label class="field">
        <span>用户名</span>
        <input ref="firstField" v-model="username" class="input" name="username" autocomplete="username" autocapitalize="off" spellcheck="false" />
      </label>
      <label class="field">
        <span>密码</span>
        <PasswordInput v-model="password" class="input" name="password" autocomplete="current-password" />
      </label>
      <div v-if="error" class="notice danger" role="alert">{{ error }}</div>
      <button class="btn btn-primary login-submit" type="submit" :disabled="busy">{{ busy ? "正在登录…" : "登录" }}</button>
      <div class="login-chips">
        <span class="login-chip">良率 · 一次通过率</span>
        <span class="login-chip">产能 · 维修</span>
        <span class="login-chip">流程 / 固件下发</span>
        <span class="login-chip">老化 · 烧录</span>
      </div>
    </form>
  </main>
</template>

<style scoped>
.login-submit { width: 100%; height: 38px; margin-top: 4px; }
</style>
