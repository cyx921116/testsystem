<script setup lang="ts">
/** 导航/界面图标：name → SVG path（描边风格，stroke=currentColor）。 */
const props = defineProps<{ name: string }>();
const icons: Record<string, string> = {
  production: "M4 5h16v11H4zM8 20h8M12 16v4M8 9h2m2 0h4M8 12h8",
  scripts: "M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01",
  protocols: "M8 12h8M12 8v8M5 3H3v4m16-4h2v4M5 21H3v-4m16 4h2v-4M7 7h10v10H7z",
  manual: "M12 2v4m0 12v4M2 12h4m12 0h4M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z",
  firmware: "M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3M7 5h10v14H7zM10 9h4v6h-4z",
  mes: "M12 3v12m0 0 4-4m-4 4-4-4M5 15v5h14v-5",
  reports: "M6 3h9l4 4v14H6zM15 3v5h4M9 12h6M9 16h6",
  users: "M16 20v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 10a4 4 0 1 0 0-8 4 4 0 0 0 0 8M19 8v6M16 11h6",
  scan: "M3 7V3h4m10 0h4v4M3 17v4h4m10 0h4v-4M7 8v8m3-8v8m4-8v8m3-8v8",
  /* 指标卡图标：今日（闪电）/ 通过率（对勾圆）/ 累计（层叠）/ 失败（警示） */
  bolt: "M13 2 4 14h6l-1 8 9-12h-6l1-8z",
  "check-circle": "M9 12l2 2 4-4M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z",
  layers: "M12 3 2 8l10 5 10-5-10-5zM2 13l10 5 10-5",
  alert: "M12 9v4m0 4h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
};
void props;
</script>

<template>
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path :d="icons[name] || icons.production" />
  </svg>
</template>
