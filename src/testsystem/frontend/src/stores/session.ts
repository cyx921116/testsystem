/**
 * 会话状态：当前登录用户、会话探测、登录/退出与功能授权判断。
 * session.user 为 null 表示未登录；features 决定非管理员可见的功能页。
 */
import { reactive } from "vue";
import { api } from "../lib/api";
import type { User } from "../lib/types";

const DEFAULT_PASSWORD_KEY = "pilot.defaultPassword";

function readSessionValue(key: string): string | null {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeSessionValue(key: string, value: string | null): void {
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, value);
  } catch {
    // 存储被禁用时仅保留内存状态
  }
}

/** 登录会话：user 为当前登录用户；probed 标记启动时的会话探测已完成（路由守卫等待它）。 */
export const session = reactive({
  user: null as User | null,
  probed: false,
  /** 当前账号仍在使用初始密码：登录时由后端标记，刷新页面后从 sessionStorage 恢复 */
  defaultPassword: readSessionValue(DEFAULT_PASSWORD_KEY) === "1",
});

/** 启动时用已有 Cookie 会话恢复登录（/api/auth/me）。 */
export async function probeSession() {
  try {
    const result = await api<{ user: User }>("/api/auth/me");
    session.user = result.user;
  } catch {
    session.user = null;
  } finally {
    session.probed = true;
  }
}

export async function login(username: string, password: string) {
  const result = await api<{ user: User }>("/api/auth/login", { method: "POST", body: { username, password } });
  session.user = result.user;
  session.defaultPassword = Boolean(result.user.default_password);
  writeSessionValue(DEFAULT_PASSWORD_KEY, session.defaultPassword ? "1" : "0");
}

export async function logout() {
  try { await api("/api/auth/logout", { method: "POST" }); } catch { /* 忽略登出请求失败 */ }
  session.user = null;
  markPasswordChanged();
}

/** 改密成功后调用：去掉“仍在使用初始密码”的提醒。 */
export function markPasswordChanged() {
  session.defaultPassword = false;
  writeSessionValue(DEFAULT_PASSWORD_KEY, null);
}

/** 当前用户是否拥有某功能：管理员恒有；其余角色按管理员分配的功能列表（后端逐请求裁决，此处仅控制导航可见性）。 */
export function hasFeature(feature: string): boolean {
  if (!session.user) return false;
  if (session.user.role === "admin") return true;
  return (session.user.features ?? []).includes(feature);
}
