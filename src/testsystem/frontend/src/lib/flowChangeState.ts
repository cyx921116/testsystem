/** 流程 JSON 编辑缓冲、字段默认值与异步草稿回写守卫（纯 TS，供组件与 Node 测试共用）。 */

export function stringifyJsonField(value: unknown): string {
  return JSON.stringify(value === undefined ? {} : value, null, 2);
}

/** JsonField 外部 value 变化时的 watch 决策：无论是否命中 lastEmitted 都要消费掉 lastEmittedJson。 */
export function jsonFieldWatchUpdate(value: unknown, lastEmittedJson: string | null): {
  applyExternal: boolean;
  nextLastEmittedJson: string | null;
} {
  const nextJson = JSON.stringify(value === undefined ? {} : value);
  return { applyExternal: nextJson !== lastEmittedJson, nextLastEmittedJson: null };
}

export interface FlowParseOptions {
  fragment?: boolean;
  variables?: boolean;
}

export type FlowParseResult =
  | { ok: true; value: any }
  | { ok: false; message: string; line: number | null };

function lineOfError(message: string, text: string): number | null {
  const match = message.match(/position (\d+)/);
  if (!match) return null;
  return text.slice(0, Number(match[1])).split("\n").length;
}

// 只遍历编辑器会展开的结构，不限制变量、指令参数中的任意 JSON。
function checkNode(node: any, path: string): void {
  if (!node || typeof node !== "object" || Array.isArray(node)) throw new Error(`${path} 必须是对象`);
  for (const key of ["steps", "then", "else", "branches", "actions", "finish_actions"]) {
    if (!(key in node)) continue;
    const list = node[key];
    if (!Array.isArray(list)) throw new Error(`${path}.${key} 必须是数组`);
    list.forEach((child, i) => {
      const childPath = `${path}.${key}[${i}]`;
      if (key === "actions" || key === "finish_actions") {
        if (!child || typeof child !== "object" || Array.isArray(child)) throw new Error(`${childPath} 必须是对象`);
      } else checkNode(child, childPath);
    });
  }
}

export function parseFlowDocument(text: string, options: FlowParseOptions = {}): FlowParseResult {
  try {
    const parsed = JSON.parse(text);
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("流程根节点必须是 JSON 对象");
    }
    if (!options.fragment && !Array.isArray(parsed.steps)) throw new Error("流程的 steps 必须是数组");
    if (!options.fragment && parsed.subflows !== undefined
      && (parsed.subflows === null || typeof parsed.subflows !== "object" || Array.isArray(parsed.subflows))) {
      throw new Error("流程的 subflows 必须是对象");
    }
    if (!options.variables) checkNode(parsed, options.fragment ? "当前块" : "流程");
    if (!options.fragment) {
      for (const [name, sub] of Object.entries(parsed.subflows ?? {})) checkNode(sub, `subflows.${name}`);
    }
    return { ok: true, value: parsed };
  } catch (error) {
    const message = (error as Error).message;
    return { ok: false, message, line: lineOfError(message, text) };
  }
}

export interface JsonApplyHooks {
  parseOptions: () => FlowParseOptions;
  isReadonly?: () => boolean;
  onChange: (value: any) => void;
  onDirty: (dirty: boolean) => void;
  onError: (error: { message: string; line: number | null } | null) => void;
}

export interface JsonTimerApi {
  setTimer: (fn: () => void, ms: number) => unknown;
  clearTimer: (id: unknown) => void;
}

export type ExternalSyncAction =
  | { type: "ignore" }
  | { type: "settled" }
  | { type: "defer-local" }
  | { type: "replace"; text: string };

/** CodeMirror JSON 文档的防抖、脏标记与外部同步状态机。 */
export class JsonFlowBuffer {
  localEdits = false;
  lastEmitted: unknown = null;
  editVersion = 0;
  private timer: unknown = null;
  private readonly delay: number;
  private readonly timers: JsonTimerApi;

  constructor(
    delay = 300,
    timers: JsonTimerApi = {
      setTimer: (fn, ms) => setTimeout(fn, ms),
      clearTimer: (id) => clearTimeout(id as ReturnType<typeof setTimeout>),
    },
  ) {
    this.delay = delay;
    this.timers = timers;
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      this.timers.clearTimer(this.timer);
      this.timer = null;
    }
  }

  dispose(): void {
    this.clearTimer();
    this.lastEmitted = null;
  }

  isPending(): boolean {
    return this.localEdits || this.timer !== null;
  }

  onInput(text: string, hooks: JsonApplyHooks): void {
    this.localEdits = true;
    this.editVersion += 1;
    hooks.onDirty(true);
    this.clearTimer();
    this.timer = this.timers.setTimer(() => {
      this.timer = null;
      this.applyDoc(text, hooks);
    }, this.delay);
  }

  /** 立即结算防抖窗口内的输入：清理 timer 并同步 applyDoc；返回 false 表示 JSON 无法解析。 */
  flushNow(text: string | null | undefined, hooks: JsonApplyHooks): boolean {
    this.clearTimer();
    if (text === null || text === undefined) return false;
    return this.applyDoc(text, hooks);
  }

  applyDoc(text: string, hooks: JsonApplyHooks): boolean {
    const result = parseFlowDocument(text, hooks.parseOptions());
    if (!result.ok) {
      hooks.onError({ message: result.message, line: result.line });
      this.localEdits = true;
      hooks.onDirty(true);
      return false;
    }
    hooks.onError(null);
    this.lastEmitted = result.value;
    if (!hooks.isReadonly?.()) hooks.onChange(result.value);
    this.localEdits = false;
    hooks.onDirty(false);
    return true;
  }

  syncExternal(next: unknown, currentText: string, hasFocus: boolean, rawNext: unknown): ExternalSyncAction {
    if (this.lastEmitted !== null && rawNext === this.lastEmitted) {
      this.lastEmitted = null;
      this.localEdits = false;
      this.clearTimer();
      return { type: "ignore" };
    }
    const text = JSON.stringify(next ?? null, null, 2);
    let sameContent = currentText === text;
    if (!sameContent) {
      try {
        sameContent = JSON.stringify(JSON.parse(currentText)) === JSON.stringify(next);
      } catch {
        sameContent = false;
      }
    }
    if (sameContent) {
      this.localEdits = false;
      this.clearTimer();
      return { type: "settled" };
    }
    if (this.localEdits && hasFocus) {
      // 外部草稿已变而本地还在输入：作废旧防抖（避免把外部草稿顶掉），保留本地未保存文本
      this.lastEmitted = null;
      this.clearTimer();
      return { type: "defer-local" };
    }
    this.localEdits = false;
    this.lastEmitted = null;
    this.clearTimer();
    return { type: "replace", text };
  }
}

export interface AsyncDraftContext {
  disposed: boolean;
  draftId: number | null;
  draftKey: number;
  draftRevision: number;
  isDirty: boolean;
}

/** 异步拉取详情后能否写回当前草稿：draftId、编辑器代次与 revision 都必须没变。 */
export function canApplyAsyncDraft(
  current: AsyncDraftContext,
  expected: { targetId: number | null; draftKey: number; draftRevision: number; allowDirty?: boolean },
): boolean {
  if (current.disposed || current.draftId !== expected.targetId || current.draftKey !== expected.draftKey) return false;
  if (current.draftRevision !== expected.draftRevision) return false;
  if (!expected.allowDirty && current.isDirty) return false;
  return true;
}

export interface SaveRoundtripState {
  disposed: boolean;
  startDraftId: number | null;
  currentDraftId: number | null;
  startKey: number;
  currentKey: number;
  startRevision: number;
  currentRevision: number;
  jsonDirty: boolean;
  editorPending: boolean;
  startEditorVersion: number;
  currentEditorVersion: number;
  contentChanged: boolean;
}

/** 保存请求往返结束后如何回写：draft-switched=不打扰新草稿；keep-new-input=保留新输入与脏标记；apply-server=服务端规范化覆盖。 */
export function decideSaveWriteback(state: SaveRoundtripState): "apply-server" | "keep-new-input" | "draft-switched" {
  if (state.disposed || state.currentDraftId !== state.startDraftId || state.currentKey !== state.startKey) return "draft-switched";
  if (
    state.currentRevision !== state.startRevision
    || state.contentChanged
    || state.jsonDirty
    || state.editorPending
    || state.currentEditorVersion !== state.startEditorVersion
  ) return "keep-new-input";
  return "apply-server";
}

export function draftStampOf(script: { draft?: { saved_at?: string } | null; draft_saved_at?: string } | null | undefined): string {
  return script?.draft?.saved_at ?? script?.draft_saved_at ?? "";
}

export interface OverwriteState {
  id: number;
  draftDefinition: unknown;
  draftAtToken: string;
  rebased: boolean;
  name?: string;
}

export interface OverwriteIO {
  put: (url: string, body: unknown, note: string) => Promise<{ name?: string; draft?: { saved_at?: string } | null }>;
  publish: (url: string, note: string, targetName: string) => Promise<{ message: string }>;
  onToken?: (token: string) => void;
}

/**
 * 冲突覆盖：PUT rebase 成功后立刻回写新的草稿时间戳 token（后续重试跳过已成功的 PUT），
 * 再用同一 note 发布。publish 失败时 state.rebased 保持 true、state.draftAtToken 为新基线，重试不会拿旧 token 死循环 409。
 */
export async function overwriteWithRebase(state: OverwriteState, note: string, io: OverwriteIO): Promise<{ message: string }> {
  if (!state.rebased) {
    const saved = await io.put(`/api/scripts/${state.id}`, {
      definition: state.draftDefinition,
      rebase: true,
      expected_draft_at: state.draftAtToken || undefined,
    }, note);
    state.name = saved.name || state.name || "";
    const token = saved.draft?.saved_at || state.draftAtToken;
    state.draftAtToken = token;
    state.rebased = true;
    io.onToken?.(token);
  }
  const token = state.draftAtToken;
  return io.publish(`/api/scripts/${state.id}/publish?expected_draft_at=${encodeURIComponent(token)}`, note, state.name || "");
}

export function draftTokenFromError(error: unknown): string {
  const detail = (error as { detail?: unknown } | null)?.detail;
  if (!detail || typeof detail !== "object") return "";
  const draft = (detail as { draft?: { saved_at?: unknown } }).draft;
  return typeof draft?.saved_at === "string" ? draft.saved_at : "";
}

/** PUT 已成功但 publish 失败时给出准确提示，避免用户误以为整次覆盖都没发生。 */
export function overwriteFailureMessage(baselineUpdated: boolean, failure: unknown): string {
  const reason = (failure as { message?: unknown } | null)?.message;
  const text = typeof reason === "string" && reason ? reason : String(failure ?? "未知原因");
  return baselineUpdated ? `草稿基线已更新，发布未完成（${text}）` : text;
}
