/** 弹窗提示彩色高亮的安全分段解析：只产出纯文本片段 + 固定色板样式，渲染用 {{ }} 插值不走 v-html，杜绝脚本导入注入。 */

export interface PromptSegment {
  text: string;
  style?: Record<string, string>;
}

const COLOR_PALETTE: Record<string, string> = {
  red: "#ff6b6b",
  orange: "#ffa94d",
  yellow: "#ffd43b",
  green: "#51cf66",
  cyan: "#3bc9db",
  blue: "#74c0fc",
};

const HIGHLIGHT_STYLE: Record<string, string> = {
  color: "#ffd43b",
  fontWeight: "700",
  backgroundColor: "rgba(255, 212, 59, 0.18)",
  borderRadius: "4px",
  padding: "0 3px",
};

/** 支持 **[彩色高亮]** 或 **[强调文字]**（暖黄底纹加粗）以及 [red]/[orange]/[yellow]/[green]/[cyan]/[blue]...[/颜色]（闭合可简写 [/]）。 */
const TOKEN_RE = /\[(red|orange|yellow|green|cyan|blue)\]([\s\S]*?)\[\/(?:\1)?\]|\*\*([\s\S]*?)\*\*/gi;

export function formatPromptSegments(text: string | null | undefined): PromptSegment[] {
  const src = String(text ?? "");
  const out: PromptSegment[] = [];
  let last = 0;
  for (const m of src.matchAll(TOKEN_RE)) {
    const idx = m.index ?? 0;
    if (idx > last) out.push({ text: src.slice(last, idx) });
    if (m[1]) {
      const color = COLOR_PALETTE[m[1].toLowerCase()];
      out.push({ text: m[2], style: { color, fontWeight: "700" } });
    } else {
      out.push({ text: m[3], style: { ...HIGHLIGHT_STYLE } });
    }
    last = idx + m[0].length;
  }
  if (last < src.length) out.push({ text: src.slice(last) });
  return out.length ? out : [{ text: "" }];
}
