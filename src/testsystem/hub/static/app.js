/* Pilot 主数据服务端 / 云端汇总服务管理页：无框架、无构建步骤，所有动态内容用 textContent 写入。
   同一个页面按 /api/health 返回的 role 切换两种形态：
   hub   —— 厂内主数据服务端：设备、报告、主数据、云端上报；
   cloud —— 云端汇总服务：按站点查看（可跨站点）、站点接入账号管理。 */
"use strict";

const state = {
  user: null,
  role: "hub",
  tab: "overview",
  site: "",
  sites: [],
  devices: [],
  reports: { offset: 0, limit: 50, total: 0, filters: {} },
  uplinkTimer: null,
  uplinkFormLoaded: false,
};

const CLOUD_TABS = new Set(["overview", "sites", "reports", "master"]);
const HUB_TABS = new Set(["overview", "devices", "reports", "master", "uplink"]);

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const init = {
    credentials: "same-origin",
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  };
  const response = await fetch(path, init);
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }
  if (response.status === 401) {
    // 登录接口自己的 401 是“用户名或密码错误”，不要当成会话失效再弹登录页
    const detail = data && data.detail ? data.detail : "登录已失效，请重新登录";
    if (path !== "/api/auth/login") showLogin();
    throw new Error(typeof detail === "string" ? detail : "登录已失效，请重新登录");
  }
  if (!response.ok) {
    const detail = data && data.detail ? data.detail : response.statusText;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "onclick") node.addEventListener("click", value);
    else if (key === "hidden") node.hidden = Boolean(value);
    else node.setAttribute(key, value);
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function fmtTime(value) {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString("zh-CN", { hour12: false });
}

function badge(text, kind) {
  return el("span", { class: `badge badge-${kind}`, text });
}

function showError(target, message) {
  const node = typeof target === "string" ? $(target) : target;
  node.textContent = message || "";
  node.hidden = !message;
}

function isAdmin() {
  return Boolean(state.user) && state.user.role === "admin";
}

/* ---------- 登录 ---------- */

function showLogin() {
  state.user = null;
  state.uplinkFormLoaded = false;
  $("app-view").hidden = true;
  $("login-view").hidden = false;
  loadLoginHint();
}

async function loadLoginHint() {
  try {
    const data = await api("/api/auth/login-hints");
    const accounts = (data && data.accounts) || [];
    $("login-hint").textContent = accounts.length
      ? "初始账号：" + accounts.map((item) => `${item.username} / ${item.password}`).join("，")
      : "";
  } catch {
    $("login-hint").textContent = "";
  }
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("login-error", "");
  const body = JSON.stringify({
    username: $("login-username").value.trim(),
    password: $("login-password").value,
  });
  try {
    await api("/api/auth/login", { method: "POST", body });
    await boot();
  } catch (error) {
    showError("login-error", error.message);
  }
});

$("logout").addEventListener("click", async () => {
  try {
    await api("/api/auth/logout", { method: "POST" });
  } catch {
    /* 忽略：退出失败也回到登录页 */
  }
  stopUplinkPolling();
  showLogin();
});

/* ---------- 角色与导航 ---------- */

function applyRole(role) {
  state.role = role === "cloud" ? "cloud" : "hub";
  const cloud = state.role === "cloud";
  const title = cloud ? "Pilot 云端汇总服务" : "Pilot 主数据服务端";
  document.title = title;
  $("brand").textContent = title;
  $("login-title").textContent = title;
  $("login-subtitle").textContent = cloud ? "多厂测试数据汇总 · 异地只读查看" : "测试数据汇聚 · 流程/工站/产品分发";
  document.querySelectorAll("#tabs button[data-role]").forEach((button) => {
    button.hidden = button.dataset.role !== state.role;
  });
  $("site-select").hidden = !cloud;
  // 云端对公网开放却用纯 HTTP：账号密码明文传输，给管理员一个醒目提醒
  $("insecure-notice").hidden = !(cloud && window.location.protocol === "http:");
}

document.querySelectorAll("#tabs button").forEach((button) => {
  button.addEventListener("click", () => switchTab(button.dataset.tab));
});

function switchTab(name) {
  const allowed = state.role === "cloud" ? CLOUD_TABS : HUB_TABS;
  if (!allowed.has(name)) name = "overview";
  state.tab = name;
  document.querySelectorAll("#tabs button").forEach((button) => {
    button.classList.toggle("active", button.dataset.tab === name);
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.hidden = panel.id !== `tab-${name}`;
  });
  stopUplinkPolling();
  if (name === "uplink") startUplinkPolling();
  loadTab(name);
}

function loadTab(name) {
  if (!state.user) return;
  if (name === "overview") loadOverview();
  if (name === "devices") loadDevices();
  if (name === "sites") loadSites();
  if (name === "reports") loadReports();
  if (name === "master") loadMaster();
  if (name === "uplink") loadUplink();
}

/* ---------- 站点选择（云端） ---------- */

$("site-select").addEventListener("change", () => {
  state.site = $("site-select").value;
  state.reports.offset = 0;
  updateSiteChip();
  loadTab(state.tab);
});

function withSite(path) {
  // 云端选了具体站点才带参数；不带你就是“全部站点”
  if (state.role !== "cloud" || !state.site) return path;
  return path + (path.includes("?") ? "&" : "?") + "site=" + encodeURIComponent(state.site);
}

async function loadSiteOptions() {
  try {
    state.sites = await api("/api/hub/sites");
  } catch {
    state.sites = [];
  }
  const select = $("site-select");
  const previous = state.site;
  select.replaceChildren(
    new Option("全部站点", ""),
    ...state.sites.map((item) => new Option(`${item.name || item.code}（${item.code}）`, item.code))
  );
  state.site = state.sites.some((item) => item.code === previous) ? previous : "";
  select.value = state.site;
}

function updateSiteChip(version, siteLabel) {
  const scope = state.role === "cloud" ? (state.site || "全部站点") : (siteLabel || "default");
  $("site-chip").textContent = `${scope} · v${version || ""}`;
}

/* ---------- 总览 ---------- */

function metricCard(label, value, sub) {
  // value 可以是文本，也可以是一个节点（比如状态徽标）
  const content = value instanceof Node ? value : el("span", { class: "value", text: String(value) });
  return el("div", { class: "card" }, [
    el("div", { class: "card-body metric" }, [
      content,
      el("span", { class: "label", text: label }),
      sub ? el("span", { class: "sub", text: sub }) : null,
    ]),
  ]);
}

async function loadOverview() {
  try {
    const data = await api(withSite("/api/hub/overview"));
    updateSiteChip(data.hub_version, data.site_code);
    if (data.role === "cloud") renderCloudOverview(data);
    else renderHubOverview(data);
    const batches = await api(withSite("/api/hub/batches?limit=20"));
    renderBatches(batches);
  } catch (error) {
    $("overview-cards").replaceChildren(el("div", { class: "notice", text: error.message }));
  }
}

function renderHubOverview(data) {
  const cards = [
    ["在线设备", data.devices.online, `共 ${data.devices.total} 台`],
    ["产品 / 工站", `${data.master.products} / ${data.master.stations}`, `主数据 revision ${data.master.latest_revision}`],
    ["流程", data.master.flows, "已发布流程"],
    ["报告", data.reports.count, `近 24 小时 ${data.reports.recent} 份 · 制品 ${formatBytes(data.reports.bytes)}`],
    ["测试运行", data.runs, ""],
    ["烧录记录", data.flash_records, ""],
    ["老化轮次", data.aging_cycles, ""],
    ["审计日志", data.audit_logs, ""],
  ];
  $("overview-cards").replaceChildren(...cards.map(([label, value, sub]) => metricCard(label, value, sub)));
}

function renderCloudOverview(data) {
  const totals = data.totals || {};
  const bySite = data.by_site || {};
  const cards = [
    metricCard("在线站点", `${totals.online || 0} / ${totals.sites || 0}`, "在线 / 全部"),
    metricCard("报告", totals.reports || 0, `近 24 小时 ${totals.reports_recent || 0} 份，合格 ${totals.reports_recent_pass || 0}`),
    metricCard("测试运行", totals.runs || 0, `报告制品 ${formatBytes(totals.reports_bytes || 0)}`),
    metricCard("老化轮次", totals.aging_cycles || 0, `烧录记录 ${totals.flash_records || 0}`),
  ];
  const siteCards = (data.sites || []).map((item) => {
    const metrics = bySite[item.code];
    if (!metrics) return null;
    return el("div", { class: "card site-card" }, [
      el("div", { class: "card-header" }, [
        item.name || item.code,
        el("span", { class: "muted small", text: ` ${item.code}` }),
        el("span", { class: "spacer" }),
        item.online ? badge("在线", "on") : badge("离线", "off"),
      ]),
      el("div", { class: "card-body" }, [
        el("div", { class: "metric" }, [
          el("span", { class: "value", text: String(metrics.reports.count) }),
          el("span", { class: "label", text: "报告" }),
        ]),
        el("div", { class: "kv" }, [
          `近 24 小时：${metrics.reports.recent} 份（合格 ${metrics.reports.recent_pass}）`,
          `测试运行 ${metrics.runs} · 流程 ${metrics.master.flows} · 老化轮次 ${metrics.aging_cycles}`,
          `最近上报：${fmtTime(item.last_seen_at)}`,
        ]),
      ]),
    ]);
  });
  if (!siteCards.length) {
    cards.push(el("div", { class: "card" }, [
      el("div", { class: "card-body empty", text: isAdmin() ? "还没有站点：到「站点」页新增一个工厂" : "还没有站点" }),
    ]));
  }
  $("overview-cards").replaceChildren(...cards, ...siteCards);
}

function formatBytes(value) {
  const bytes = Number(value || 0);
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function renderBatches(rows) {
  const container = $("batches");
  if (!rows || !rows.length) {
    container.replaceChildren(el("div", { class: "empty", text: "还没有上行批次" }));
    return;
  }
  const allSites = state.role === "cloud" && !state.site;
  // 运行包的批次号是「run-<报告号>」：截得太短看不出是哪份报告，放长一些，完整的放在悬停提示里
  const batchText = (value) => {
    const text = String(value || "");
    return text.length > 28 ? `${text.slice(0, 27)}…` : text;
  };
  container.replaceChildren(
    buildTable(
      ["时间", ...(allSites ? ["站点"] : []), "工站", "类型", "条数", "批次号"],
      rows.map((row) => [
        fmtTime(row.received_at),
        ...(allSites ? [row.site] : []),
        row.station_code,
        row.kind,
        String(row.event_count),
        el("span", { class: "muted small", text: batchText(row.batch_id), title: String(row.batch_id || "") }),
      ])
    )
  );
}

/* ---------- 设备（厂内 Hub） ---------- */

async function loadDevices() {
  try {
    state.devices = await api("/api/hub/devices");
    const rows = state.devices.map((device) => [
      device.station_code,
      device.name || "-",
      device.device_id ? el("span", { class: "muted small", text: device.device_id.slice(0, 12) }) : el("span", { class: "muted", text: "未绑定" }),
      device.app_version || "-",
      fmtTime(device.last_seen_at),
      device.enabled ? badge("启用", "on") : badge("停用", "off"),
      isAdmin()
        ? el("span", {}, [
            el("button", { class: "link", text: "重置 token", onclick: () => rotateToken(device.station_code) }),
            el("button", {
              class: "link",
              text: device.enabled ? "停用" : "启用",
              onclick: () => toggleDevice(device.station_code, !device.enabled),
            }),
          ])
        : "",
    ]);
    $("devices-table").replaceChildren(
      rows.length ? buildTable(["工站", "名称", "设备 ID", "版本", "最近握手", "状态", "操作"], rows) : el("div", { class: "empty", text: "还没有注册设备" })
    );
  } catch (error) {
    $("devices-table").replaceChildren(el("div", { class: "notice", text: error.message }));
  }
}

$("device-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("device-error", "");
  const body = JSON.stringify({
    station_code: $("device-station").value.trim(),
    name: $("device-name").value.trim(),
  });
  try {
    const data = await api("/api/hub/devices", { method: "POST", body });
    showToken("device-token", "device-token-value", data.token);
    $("device-form").reset();
    await loadDevices();
  } catch (error) {
    showError("device-error", error.message);
  }
});

function showToken(boxId, valueId, token) {
  $(boxId).hidden = false;
  $(valueId).textContent = token;
}

async function copyText(valueId, button) {
  const value = $(valueId).textContent;
  try {
    await navigator.clipboard.writeText(value);
    button.textContent = "已复制";
  } catch {
    // 非安全上下文（http://）下剪贴板 API 不可用：退回选中文字，让用户自己复制
    const range = document.createRange();
    range.selectNodeContents($(valueId));
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    button.textContent = "已选中，请手动复制";
  }
}

$("copy-token").addEventListener("click", (event) => copyText("device-token-value", event.currentTarget));
$("copy-site-token").addEventListener("click", (event) => copyText("site-token-value", event.currentTarget));

async function rotateToken(stationCode) {
  if (!window.confirm(`重置 ${stationCode} 的 token？旧 token 会立即失效。`)) return;
  try {
    const data = await api(`/api/hub/devices/${encodeURIComponent(stationCode)}/token`, { method: "POST" });
    showToken("device-token", "device-token-value", data.token);
    await loadDevices();
  } catch (error) {
    showError("device-error", error.message);
  }
}

async function toggleDevice(stationCode, enabled) {
  try {
    await api(`/api/hub/devices/${encodeURIComponent(stationCode)}/enabled`, {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    });
    await loadDevices();
  } catch (error) {
    showError("device-error", error.message);
  }
}

/* ---------- 站点（云端） ---------- */

async function loadSites() {
  try {
    await loadSiteOptions();
    const rows = state.sites.map((item) => [
      item.code,
      item.name || "-",
      item.device_id ? el("span", { class: "muted small", text: item.device_id.slice(0, 16) }) : el("span", { class: "muted", text: "该厂 Hub 尚未连接" }),
      item.app_version || "-",
      fmtTime(item.last_seen_at),
      !item.enabled ? badge("已停用", "off") : item.online ? badge("在线", "on") : badge("离线", "warn"),
      isAdmin()
        ? el("span", {}, [
            el("button", { class: "link", text: "重置 token", onclick: () => rotateSiteToken(item.code) }),
            el("button", {
              class: "link",
              text: item.enabled ? "停用接入" : "启用接入",
              onclick: () => toggleSite(item.code, !item.enabled),
            }),
          ])
        : "",
    ]);
    $("sites-table").replaceChildren(
      rows.length
        ? buildTable(["站点", "名称", "厂内 Hub 设备 ID", "版本", "最近握手", "状态", "操作"], rows)
        : el("div", { class: "empty", text: "还没有站点" })
    );
  } catch (error) {
    $("sites-table").replaceChildren(el("div", { class: "notice", text: error.message }));
  }
}

$("site-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("site-error", "");
  const body = JSON.stringify({ code: $("site-code").value.trim(), name: $("site-name").value.trim() });
  try {
    const data = await api("/api/hub/sites", { method: "POST", body });
    showToken("site-token", "site-token-value", data.token);
    $("site-form").reset();
    await loadSites();
  } catch (error) {
    showError("site-error", error.message);
  }
});

async function rotateSiteToken(code) {
  if (!window.confirm(`重置站点 ${code} 的接入 token？旧 token 立即失效，需要重新填到该厂的 Hub 上。`)) return;
  try {
    const data = await api(`/api/hub/sites/${encodeURIComponent(code)}/token`, { method: "POST" });
    showToken("site-token", "site-token-value", data.token);
    await loadSites();
  } catch (error) {
    showError("site-error", error.message);
  }
}

async function toggleSite(code, enabled) {
  try {
    await api(`/api/hub/sites/${encodeURIComponent(code)}/enabled`, {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    });
    await loadSites();
  } catch (error) {
    showError("site-error", error.message);
  }
}

/* ---------- 报告 ---------- */

$("report-filter").addEventListener("submit", (event) => {
  event.preventDefault();
  state.reports.offset = 0;
  state.reports.filters = {
    sn: $("filter-sn").value.trim(),
    station: $("filter-station").value.trim(),
    status: $("filter-status").value,
  };
  loadReports();
});

$("reports-prev").addEventListener("click", () => {
  state.reports.offset = Math.max(0, state.reports.offset - state.reports.limit);
  loadReports();
});

$("reports-next").addEventListener("click", () => {
  if (state.reports.offset + state.reports.limit < state.reports.total) {
    state.reports.offset += state.reports.limit;
    loadReports();
  }
});

async function loadReports() {
  const params = new URLSearchParams({
    limit: String(state.reports.limit),
    offset: String(state.reports.offset),
  });
  for (const [key, value] of Object.entries(state.reports.filters)) {
    if (value) params.set(key, value);
  }
  try {
    const data = await api(withSite(`/api/hub/reports?${params}`));
    state.reports.total = data.total;
    const allSites = state.role === "cloud" && !state.site;
    const download = (item) =>
      `/api/hub/reports/${encodeURIComponent(item.report_no)}/download${item.site ? `?site=${encodeURIComponent(item.site)}` : ""}`;
    const rows = data.items.map((item) => [
      ...(allSites ? [item.site] : []),
      el("a", { href: download(item), text: item.report_no }),
      item.sn,
      item.station,
      item.product_model,
      item.status === "PASS" ? badge("PASS", "pass") : badge("FAIL", "fail"),
      fmtTime(item.finished_at),
      formatBytes(item.bytes),
    ]);
    $("reports-table").replaceChildren(
      rows.length
        ? buildTable([...(allSites ? ["站点"] : []), "报告号", "SN", "工站", "产品", "结果", "结束时间", "大小"], rows)
        : el("div", { class: "empty", text: "没有符合条件的报告" })
    );
    const from = data.total ? state.reports.offset + 1 : 0;
    const to = Math.min(state.reports.offset + state.reports.limit, data.total);
    $("reports-page").textContent = `${from}-${to} / 共 ${data.total}`;
  } catch (error) {
    $("reports-table").replaceChildren(el("div", { class: "notice", text: error.message }));
  }
}

/* ---------- 主数据 ---------- */

async function loadMaster() {
  try {
    const data = await api(withSite("/api/hub/master"));
    const allSites = state.role === "cloud" && !state.site;
    const first = allSites ? ["site", "站点"] : null;
    renderMaster("master-products", data.products, ["code", "name", "spec", "revision"], ["产品编码", "名称", "规格", "版本"], first);
    renderMaster("master-stations", data.stations, ["code", "name", "line", "station_type", "product_model", "revision"], ["工站", "名称", "产线", "类型", "产品", "版本"], first);
    renderMaster("master-flows", data.flows, ["name", "product_model", "station_code", "version", "revision", "updated_at"], ["流程", "产品", "工站", "内容版本", "同步版本", "更新时间"], first);
  } catch (error) {
    $("master-flows").replaceChildren(el("div", { class: "notice", text: error.message }));
  }
}

function renderMaster(target, rows, keys, headers, firstColumn) {
  const container = $(target);
  if (!rows || !rows.length) {
    container.replaceChildren(el("div", { class: "empty", text: "暂无数据" }));
    return;
  }
  if (firstColumn) {
    keys = [firstColumn[0], ...keys];
    headers = [firstColumn[1], ...headers];
  }
  container.replaceChildren(
    buildTable(
      headers,
      rows.map((row) => keys.map((key) => (key === "updated_at" ? fmtTime(row[key]) : String(row[key] ?? ""))))
    )
  );
}

/* ---------- 云端上报（厂内 Hub） ---------- */

$("uplink-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  await saveUplinkConfig();
});

async function saveUplinkConfig() {
  showError("uplink-error", "");
  const body = JSON.stringify({
    enabled: $("uplink-enabled").checked,
    url: $("uplink-url").value.trim(),
    // 留空表示保留原来的 token（token 只写不读，页面拿不到明文）
    token: $("uplink-token").value.trim() || null,
    interval_seconds: Number($("uplink-interval").value) || 15,
    verify_tls: $("uplink-verify").checked,
  });
  try {
    await api("/api/hub/uplink/config", { method: "PUT", body });
    $("uplink-token").value = "";
    $("uplink-message").textContent = "配置已保存。";
    await loadUplinkStatus();
    return true;
  } catch (error) {
    showError("uplink-error", error.message);
    return false;
  }
}

$("uplink-test").addEventListener("click", async () => {
  // 测试连接用的是已保存的配置：先把页面上填的内容存下来再测
  $("uplink-test").disabled = true;
  try {
    if (!(await saveUplinkConfig())) return;
    const info = await api("/api/hub/uplink/test", { method: "POST" });
    $("uplink-message").textContent = `连接成功：云端 v${info.hub_version}，本 Hub 属于站点 ${info.site_code}`;
    await loadUplinkStatus();
  } catch (error) {
    showError("uplink-error", error.message);
  } finally {
    $("uplink-test").disabled = false;
  }
});

$("uplink-sync").addEventListener("click", async () => {
  try {
    await api("/api/hub/uplink/sync", { method: "POST" });
    $("uplink-message").textContent = "已通知上报线程立即上报，状态会在几秒内刷新。";
    setTimeout(loadUplink, 1500);
  } catch (error) {
    showError("uplink-error", error.message);
  }
});

$("uplink-backfill").addEventListener("click", async () => {
  if (!window.confirm("把还没有上报到云端的历史报告加入上报队列？可以重复执行，已经在云端的不会重发。")) return;
  try {
    const result = await api("/api/hub/uplink/backfill", { method: "POST", body: "{}" });
    const parts = [`已加入队列 ${result.queued} 份`];
    if (result.skipped) parts.push(`已在队列 ${result.skipped} 份`);
    if (result.failed) parts.push(`无法补传 ${result.failed} 份`);
    $("uplink-message").textContent = parts.join("，") + (result.more ? "；还有更多，请再点一次" : "。");
    setTimeout(loadUplink, 1500);
  } catch (error) {
    showError("uplink-error", error.message);
  }
});

$("uplink-refresh").addEventListener("click", () => loadUplink());

function startUplinkPolling() {
  // 上报状态每 10 秒刷新一次（只在这个页签打开时轮询）
  stopUplinkPolling();
  state.uplinkTimer = setInterval(() => {
    if (state.tab === "uplink" && state.user) loadUplinkStatus();
  }, 10000);
}

function stopUplinkPolling() {
  if (state.uplinkTimer) clearInterval(state.uplinkTimer);
  state.uplinkTimer = null;
}

async function loadUplink() {
  await loadUplinkStatus();
  if (!isAdmin()) {
    $("uplink-errors").replaceChildren();
    return;
  }
  try {
    const rows = await api("/api/hub/uplink/errors?limit=50");
    $("uplink-errors").replaceChildren(
      rows.length
        ? buildTable(
            ["时间", "类型", "对象", "原因", "操作"],
            rows.map((row) => [
              fmtTime(row.created_at),
              row.entity,
              el("span", { class: "muted small", text: row.entity_key }),
              el("span", { class: "wrap-text", text: row.message }),
              el("button", { class: "link", text: "忽略", onclick: () => dismissError(row.id) }),
            ])
          )
        : el("div", { class: "empty", text: "没有上报失败记录" })
    );
  } catch (error) {
    $("uplink-errors").replaceChildren(el("div", { class: "notice", text: error.message }));
  }
}

async function loadUplinkStatus() {
  try {
    const data = await api("/api/hub/uplink");
    const config = data.config;
    if (!state.uplinkFormLoaded) {
      // 表单只填一次：之后每 10 秒刷新的是状态卡片，不能把正在编辑的输入框冲掉
      state.uplinkFormLoaded = true;
      $("uplink-url").value = config.url || "";
      $("uplink-interval").value = config.interval_seconds;
      $("uplink-verify").checked = config.verify_tls;
      $("uplink-enabled").checked = config.enabled;
      $("uplink-token").placeholder = config.has_token ? "已设置（留空保持不变，粘贴新 token 即替换）" : "粘贴云端「站点」页生成的 token";
    }
    const connection = !config.enabled
      ? badge("未启用", "off")
      : data.last_error
        ? badge("等待重试", "fail")
        : data.last_success_at
          ? badge("已连接", "on")
          : badge("连接中", "warn");
    const cards = [
      metricCard("连接状态", connection, config.url || "尚未填写云端地址"),
      metricCard("云端", data.site_code ? `站点 ${data.site_code}` : "握手后显示", data.cloud_version ? `云端 v${data.cloud_version}` : ""),
      metricCard("主数据版本", `${data.master_cursor} / ${data.master_latest}`, "已上报 / 本机最新"),
      metricCard("待上报", data.pending_total, data.oldest_pending ? `最早一条 ${fmtTime(data.oldest_pending)}` : "队列已清空"),
      metricCard("未到云端的报告", data.reports_unsynced, "可用「上传历史报告」补传"),
      metricCard("最近成功", data.last_success_at ? fmtTime(data.last_success_at) : "-", data.last_error ? "" : "运行正常"),
    ];
    $("uplink-cards").replaceChildren(...cards);
    if (data.last_error) {
      $("uplink-cards").append(
        el("div", { class: "card" }, [
          el("div", { class: "card-body notice danger", text: `最近一次错误（${fmtTime(data.last_error_at)}）：${data.last_error}` }),
        ])
      );
    }
    const kinds = Object.entries(data.pending || {});
    $("uplink-pending").replaceChildren(
      kinds.length
        ? buildTable(["类型", "待上报"], kinds.map(([kind, count]) => [kind, String(count)]))
        : el("div", { class: "empty", text: "没有等待上报的数据" })
    );
  } catch (error) {
    $("uplink-cards").replaceChildren(el("div", { class: "notice", text: error.message }));
  }
}

async function dismissError(id) {
  try {
    await api(`/api/hub/uplink/errors/${id}`, { method: "DELETE" });
    await loadUplink();
  } catch (error) {
    showError("uplink-error", error.message);
  }
}

/* ---------- 通用表格 ---------- */

function buildTable(headers, rows) {
  const head = el("tr", {}, headers.map((text) => el("th", { text })));
  const body = rows.map((cells) =>
    el("tr", {}, cells.map((cell) => el("td", {}, [cell])))
  );
  return el("table", {}, [el("thead", {}, [head]), el("tbody", {}, body)]);
}

/* ---------- 启动 ---------- */

async function boot() {
  try {
    const health = await api("/api/health");
    applyRole((health && health.role) || "hub");
    const data = await api("/api/auth/me");
    state.user = data.user;
    $("user-name").textContent = `${state.user.display_name || state.user.username}（${state.user.role}）`;
    document.querySelectorAll(".admin-only").forEach((node) => {
      node.hidden = !isAdmin();
    });
    $("login-view").hidden = true;
    $("app-view").hidden = false;
    if (state.role === "cloud") await loadSiteOptions();
    updateSiteChip(health.version, "");
    switchTab(state.tab);
  } catch {
    showLogin();
  }
}

boot();
