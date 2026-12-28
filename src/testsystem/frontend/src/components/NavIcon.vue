<script setup lang="ts">
/** 导航/界面图标：name → SVG path（描边风格，stroke=currentColor）。 */
const props = defineProps<{ name: string }>();
const icons: Record<string, string> = {
  production: "M4 5h16v11H4zM8 20h8M12 16v4M8 9h2m2 0h4M8 12h8",
  scripts: "M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01",
  protocols: "M8 12h8M12 8v8M5 3H3v4m16-4h2v4M5 21H3v-4m16 4h2v-4M7 7h10v10H7z",
  manual: "M12 2v4m0 12v4M2 12h4m12 0h4M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z",
  /* 设备诊断：心电脉冲 */
  diagnostics: "M3 12h4l2-6 4 12 2-6h6",
  firmware: "M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3M7 5h10v14H7zM10 9h4v6h-4z",
  mes: "M12 3v12m0 0 4-4m-4 4-4-4M5 15v5h14v-5",
  /* 主数据同步：两端箭头表示终端 ↔ 主服务端 */
  sync: "M4 9a8 8 0 0 1 14-3M20 4v4h-4M20 15a8 8 0 0 1-14 3M4 20v-4h4",
  reports: "M6 3h9l4 4v14H6zM15 3v5h4M9 12h6M9 16h6",
  users: "M16 20v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 10a4 4 0 1 0 0-8 4 4 0 0 0 0 8M19 8v6M16 11h6",
  scan: "M3 7V3h4m10 0h4v4M3 17v4h4m10 0h4v-4M7 8v8m3-8v8m4-8v8m3-8v8",
  /* 老化测试：时钟回转（长时间循环） */
  aging: "M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8M3 3v5h5M12 7v5l4 2",
  /* 指标卡图标：今日（闪电）/ 通过率（对勾圆）/ 累计（层叠）/ 失败（警示） */
  bolt: "M13 2 4 14h6l-1 8 9-12h-6l1-8z",
  "check-circle": "M9 12l2 2 4-4M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z",
  layers: "M12 3 2 8l10 5 10-5-10-5zM2 13l10 5 10-5",
  alert: "M12 9v4m0 4h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
  /* 系统设置：三条滑杆 */
  settings: "M4 7h10M18 7h2M4 12h3M11 12h9M4 17h10M18 17h2M14 4.5v5M7 9.5v5M14 14.5v5",
  /* 侧边栏收起/展开 */
  sidebar: "M4 4h16v16H4zM9 4v16",
  /* 声音开关 */
  "sound-on": "M4 9v6h4l5 4V5L8 9H4zM16.5 8.5a5 5 0 0 1 0 7M19 6a8.5 8.5 0 0 1 0 12",
  "sound-off": "M4 9v6h4l5 4V5L8 9H4zM16 9.5l5 5M21 9.5l-5 5",
  /* 通用操作 */
  refresh: "M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7",
  download: "M12 3v11m0 0 4-4m-4 4-4-4M4 17v3h16v-3",
  upload: "M12 15V4m0 0 4 4m-4-4-4 4M4 17v3h16v-3",
  trash: "M4 6h16M9 6V4h6v2M6 6l1 14h10l1-14M10 10v7M14 10v7",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM16 16l5 5",
  plus: "M12 5v14M5 12h14",
  check: "M5 12l5 5 9-10",
  /* 折线统计图：丝杆补偿前后误差对比入口 */
  chart: "M4 4v16h16M8 15l3-4 3 2 4-6",
};
void props;
</script>

<template>
  <svg class="ui-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path :d="icons[name] || icons.production" />
  </svg>
</template>
