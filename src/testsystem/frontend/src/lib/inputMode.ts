/**
 * 「人工输入数值」弹窗的形式：数值输入框，还是「是 / 否」两个按钮。
 *
 * 流程动作 `input` 可用 `input_mode` 指定（"yes_no" / "number"）；不写就是自动判断——
 * 允许范围恰好 0~1、没填单位、提示文字以问号结尾的是非题显示成按钮（「是」记 1、「否」记 0，
 * 后面的断言照常判断这个变量），其余仍是数值输入框。范围同样是 0~1 的测量值（如
 * “径向跳动读数（mm）”要能填 0.37）靠“提示以问号结尾”与是非题区分开。
 * 弹窗（InteractionModal）、流程编辑器（ActionFields）与动作摘要共用这一处判断。
 */

/** 提示文字是否以问号结尾：结尾的括注（如“（1=是，0=否）”“（有=1，无=0）”）和空白不算。 */
function asksQuestion(message: unknown): boolean {
  const body = String(message ?? "").replace(/(?:（[^（）]*）|\([^()]*\)|\s)+$/, "");
  return /[?？]$/.test(body);
}

/** 判断用到的字段。参数同时接受 Record：流程里的动作对象（只有索引签名）和运行详情的交互描述
 *  （RunInteraction，没有索引签名）都能直接传进来。 */
type InputModeFields = {
  input_mode?: unknown;
  message?: unknown;
  unit?: unknown;
  min?: unknown;
  max?: unknown;
};

/** 弹窗最终显示成什么：显式配置优先（yes_no / number / text），否则按自动规则判断。 */
export function resolveInputMode(fields: InputModeFields | Record<string, unknown>): "yes_no" | "number" | "text" {
  const { input_mode, message, unit, min, max } = fields as InputModeFields;
  if (input_mode === "yes_no" || input_mode === "number" || input_mode === "text") return input_mode;
  const yesNo = min === 0 && max === 1 && !unit && asksQuestion(message);
  return yesNo ? "yes_no" : "number";
}
