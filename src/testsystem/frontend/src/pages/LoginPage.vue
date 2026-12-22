<script setup lang="ts">
/**
 * 登录页：左右分栏布局 —— 左侧品牌视觉区（产品标语 / 特性列点），右侧登录卡。
 * 「初始账号」快捷填充只在后端确认账号还在用初始密码时出现（改过密码后自动消失）。
 * 登录成功后跳转生产测试页；身份会写入测试运行与报告，配置操作由后端按角色授权。
 */
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import { api } from "../lib/api";
import type { LoginHints } from "../lib/types";
import { login, session } from "../stores/session";
import PasswordInput from "../components/PasswordInput.vue";

type HintAccount = LoginHints["accounts"][number];

const router = useRouter();
const username = ref("");
const password = ref("");
const error = ref("");
const submitting = ref(false);
/** 初始账号提示：后端只返回密码仍是初始值的默认账号；取不到就不显示 */
const accounts = ref<HintAccount[]>([]);

const hintText = computed(() => accounts.value.length
  ? `初始账号：${accounts.value.map((item) => `${item.username} / ${item.password}`).join("，")}。首次登录后请点左下角「密码」尽快修改。`
  : "");

onMounted(async () => {
  try {
    accounts.value = (await api<LoginHints>("/api/auth/login-hints")).accounts;
  } catch {
    accounts.value = [];
  }
});

/** 初始账号快捷填充：点击即填入该账号凭据。 */
function fillAccount(account: HintAccount) {
  username.value = account.username;
  password.value = account.password;
}

/** 提交登录：成功后回首页；失败在表单下方展示后端返回的原因。 */
async function submit() {
  submitting.value = true;
  error.value = "";
  try {
    await login(username.value.trim(), password.value);
    router.push("/");
  } catch (err) {
    error.value = session.user ? "" : (err as Error).message;
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="auth-screen">
    <!-- 左侧品牌视觉区：标语 + 特性列点（窄屏时隐藏，仅保留登录卡） -->
    <section class="auth-hero">
      <div class="auth-hero-brand">
        <div class="brand-mark"><span /><span /><span /></div>
        <div><strong>PILOT</strong><small>PRODUCTION TEST OS</small></div>
      </div>
      <h1>生产测试，<br>一屏掌控。</h1>
      <p class="hero-sub">低代码流程编排 · 扫码即测 · 多通道老化 · 报告全程追溯 · MES 无缝集成</p>
      <ul class="hero-points">
        <li><i class="dot dot-gold" />大纲树流程编排，测试逻辑一目了然</li>
        <li><i class="dot dot-orange" />SN 与报告一对一绑定，失败复测受控</li>
        <li><i class="dot dot-blue" />多通道老化并行跑，每个通道独立进程互不干扰</li>
      </ul>
    </section>

    <!-- 右侧登录卡：表单 + 初始账号快捷填充（仅初始密码未修改时显示） -->
    <section class="auth-card" aria-labelledby="login-title">
      <span class="eyebrow">WORKSTATION ACCESS</span>
      <h2 id="login-title">登录生产工作站</h2>
      <p class="auth-desc">身份将写入测试运行与报告，所有配置操作由后端按角色授权。</p>
      <form class="login-form" @submit.prevent="submit">
        <div class="field">
          <label for="login-username">用户名</label>
          <input id="login-username" v-model="username" autocomplete="username" placeholder="请输入用户名" required autofocus>
        </div>
        <div class="field">
          <label for="login-password">密码</label>
          <PasswordInput id="login-password" v-model="password" autocomplete="current-password" placeholder="请输入密码" required />
        </div>
        <p class="login-error" role="alert">{{ error }}</p>
        <button class="btn btn-primary btn-large btn-block" type="submit" :disabled="submitting">{{ submitting ? "登录中…" : "登录工作站" }}</button>
      </form>
      <template v-if="accounts.length">
        <div class="account-shortcuts">
          <button v-for="account in accounts" :key="account.username" type="button" @click="fillAccount(account)">
            <span>{{ account.display_name }}</span>
            <small>{{ account.role === "admin" ? "全部功能：流程、协议、MES、账号与设置" : "扫码、测试与结果追溯" }}</small>
          </button>
        </div>
        <p class="auth-note">{{ hintText }}</p>
      </template>
    </section>
    <div class="auth-footnote">PILOT · 安全、清晰、可追溯的生产测试</div>
  </div>
</template>

<style scoped>
/* 整屏布局：左右两栏居中；左上角一束淡暖光呼应主色，不再铺网格 */
.auth-screen {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 72px;
  min-height: 100vh;
  padding: 32px 48px;
  background:
    radial-gradient(760px 460px at 22% 28%, rgba(245, 185, 75, .10), transparent 62%),
    radial-gradient(620px 420px at 84% 78%, rgba(88, 181, 232, .06), transparent 60%),
    var(--bg);
}

/* 左侧品牌区：大号标语 + 白→金渐变文字强调 */
.auth-hero { max-width: 470px; animation: rise-in .4s ease-out; }
.auth-hero-brand { display: flex; align-items: center; gap: 11px; margin-bottom: 34px; }
.auth-hero-brand strong { display: block; font-size: 18px; letter-spacing: 3px; }
.auth-hero-brand small { display: block; color: var(--text-3); font-size: 9.5px; letter-spacing: 1.6px; }
.brand-mark { display: flex; gap: 3px; }
.brand-mark span { width: 6px; height: 24px; border-radius: 2px; background: var(--grad-primary); }
.brand-mark span:nth-child(2) { height: 17px; margin-top: 7px; opacity: .75; }
.brand-mark span:nth-child(3) { height: 11px; margin-top: 13px; opacity: .5; }
.auth-hero h1 {
  font-size: 46px;
  line-height: 1.18;
  letter-spacing: 1px;
  background: linear-gradient(120deg, #f7f3ea 55%, var(--primary-strong) 90%, var(--accent));
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.hero-sub { margin-top: 14px; color: var(--text-2); font-size: 14.5px; letter-spacing: .3px; }
.hero-points { margin: 30px 0 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 13px; }
.hero-points li { display: flex; align-items: center; gap: 11px; color: var(--text-2); font-size: 13px; }
.dot { width: 8px; height: 8px; border-radius: 50%; flex: none; }
.dot-gold { background: var(--primary); }
.dot-orange { background: var(--accent); }
.dot-blue { background: var(--running); }
@keyframes rise-in { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }

/* 右侧登录卡：单层表面 + 细边框 */
.auth-card {
  width: 100%;
  max-width: 400px;
  padding: 30px 32px 24px;
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: 18px;
  box-shadow: var(--shadow-lg);
  animation: rise-in .35s ease-out;
}
.auth-card h2 { margin: 5px 0 7px; font-size: 21px; }
.auth-desc { color: var(--text-2); font-size: 12.5px; line-height: 1.6; }
.login-form { display: flex; flex-direction: column; gap: 13px; margin-top: 20px; }
.login-error { min-height: 18px; color: var(--fail); font-size: 12.5px; }

/* 初始账号快捷键：按账号并排的小卡片按钮 */
.account-shortcuts { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-top: 16px; }
.account-shortcuts button {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface-2);
  text-align: left;
  transition: border-color .15s, background .15s;
}
.account-shortcuts button:hover { border-color: var(--primary-border); background: var(--primary-soft); }
.account-shortcuts span { display: block; font-size: 13px; font-weight: 700; }
.account-shortcuts small { display: block; margin-top: 2px; color: var(--text-3); font-size: 11px; }
.auth-note { margin-top: 14px; color: var(--text-3); font-size: 12px; line-height: 1.7; text-align: center; }

/* 页脚标语：固定在整屏底部居中 */
.auth-footnote { position: absolute; bottom: 22px; left: 0; right: 0; text-align: center; color: var(--text-3); font-size: 11.5px; letter-spacing: 1px; }

/* 窄屏：隐藏品牌区，登录卡居中 */
@media (max-width: 960px) {
  .auth-hero { display: none; }
  .auth-screen { gap: 0; padding: 24px; }
}
@media (max-width: 480px) {
  .auth-screen { padding: 16px 14px 52px; align-items: flex-start; padding-top: 40px; }
  .auth-card { padding: 24px 18px 20px; }
  .account-shortcuts { grid-template-columns: 1fr; }
}
</style>
