# 项目约定与长期记忆

## 流程脚本输出目录（用户明确要求长期遵守）

- 以后生成/重新编写的流程脚本 JSON 统一放到：`D:\PythonPro\PythonPro-test\dist\最新流程脚本_20261231_按内容命名`（相对路径 `dist/最新流程脚本_20261231_按内容命名`）。
- 命名遵循该目录“按内容命名”规则：**文件名与 JSON 内部 `name` 字段完全一致、互不重复**，括号内用 `·` 分隔内容特征（例如 `Makera A1S X轴丝杆误差补偿（原表公式1位小数·只记录不判合格·普通版）.json`），便于在软件里直接导入区分。
- 未经用户明确要求，不要改写 `src/data/testsystem.db` 或覆盖目录内与本任务无关的已有流程文件。

## 丝杆补偿脚本机型差异与免写阈值（用户确认）

- 免写阈值规则（ATC(A1S) 与 QTC 通用）：校准前第 1、2 轮全测点误差 `err = pos - gp`，分别计算 `me1 = round(max(abs(b{ax}e1)), 4)`、`me2 = round(max(abs(b{ax}e2)), 4)`，取两轮较大值 `me_max = max(me1, me2)` 作为判断量；**`me_max < 0.03`（X）或 `< 0.02`（Y）时跳过补偿脉冲写参与本次 `reset` 重启回零**，`>=` 阈值才写 `ppm_new = round(b_ppm - (L/T - 1)/(1/b_ppm), 1)` 并重启回零（写前保留 [600,680] 安全范围防呆）。**Z 不启用跳过**，始终写参并重启。用顶层 `condition` 节点实现（X/Y 的 `reset` 只出现在写参分支）。
- QTC 的 X、Y、Z 丝杆误差补偿脚本：三个轴全流程都不写 `atc.operating_mode` 等任何刀架/ATC 屏蔽参数，流程任何位置（含 cleanup_actions 与分支内部）都不得出现字符串 `operating_mode`。顶层节点仅为 `pre1`、`pre2`、（X/Y 的 condition 分支节点、Z 的直接写参节点）、`verify`。全程唯一写参脉冲是本轴 `alpha/beta/gamma_steps_per_mm`（仅在写参分支/写参节点中）。
- A1S（ATC 版）：X、Z 不写 ATC 屏蔽参数；Y 保留前置 `build_atc_off_step("Y")`（写 `atc.operating_mode=0` 并重启回零）、后置 `build_atc_restore_step("Y")`（恢复 1 并确认），以及 verify 的 `cleanup_actions` 末尾恢复 `atc.operating_mode=1`。Y 的免写跳过只跳过补偿脉冲那次写参与其后的 reset，前置 ATC 屏蔽保留。
- 校准后 `verify` 只记录数据与 Excel/图表，不做 `max_err <= 0.02` 等循环后合格判断；图表不带 `ref_lines`，Excel 不含 `公差(mm)` 栏。PPM 公式中的 `L` 取两轮全部正式测点（排除理论行程 `pos=0` 的末点）中 `|err|` 最大点（并列取先出现者：先第 1 轮后第 2 轮、同轮按下标升序）对应的光栅实测行程 `gp`，`T` 取该点对应的目标理论行程 `pos`（不再固定取正向满行程点两轮均值）。
- 生成器文件：`data/build_a1s_leadscrew_excel_formula_flows.py`（A1S 原表公式版）与 `data/build_a1s_qtc_leadscrew_excel_formula_flows.py`（QTC 版），两者默认 `DEFAULT_OUT_DIR` 均为上述输出目录。
