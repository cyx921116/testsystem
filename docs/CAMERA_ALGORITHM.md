# 摄像头图像算法判定建议与通用判据引擎

> 适用版本：v0.17.0 起。运行库为 **numpy + OpenCV（`opencv-python-headless`）+ Pillow**，均为项目核心依赖并随发布包内置（产线离线电脑解压即用，不需要自行 `pip install`）。
>
> 核心原则：**算法给出「建议正常 / 建议异常」与逐项依据，供员工在实时画面弹窗参考；原流程动作顺序、`input` 人工 是/否 判定与 `assert` 全部不变，6 张抓图照常保存到本机并上传 Hub。**

---

## 1. 在 A1S 初测 6 项里的工作方式

两个流程脚本（`Makera A1S ATC机型整机功能初测_自动装刀高亮版.json`、`Makera A1S QTC机型整机功能初测.json`）里，摄像头 6 个测试项的动作**顺序、提示语、`input` 人工判断变量与 `assert` 完全未动**，只给抓图动作加了一个可选 `inspect` 参数（profile 名）：

| 测试项 ID | 名称 | 抓图动作（原流程保留） | 挂载的默认 profile（`inspect`） | 算法建议出现的位置 |
| --- | --- | --- | --- | --- |
| `mk4_camera` | 摄像头测试（1/6 画面清晰度） | `camera_view`（员工点确认后自动抓帧保存） | `a1s_cam_1_clear` | 实时画面弹窗下方（弹窗开着时实时刷新）；确认后写一条打印 |
| `mk4_camera_stripe` | 摄像头测试（2/6 关灯条纹检查） | `camera_view`（原位置在 `light_off` 后、`light_on` 前） | `a1s_cam_2_stripe` | 同上（判的是关灯帧，不涉及重开灯后的画面） |
| `mk4_camera_table_rack` | 摄像头测试（3/6 台面与刀架视野） | `camera_view` | `a1s_cam_3_table_rack` | 同上 |
| `mk4_camera_rack_angle` | 摄像头测试（4/6 刀架与倾角） | `camera_view` | `a1s_cam_4_rack_angle` | 同上 |
| `mk4_camera_scale` | 摄像头测试（5/6 刀架前端标尺） | `camera_view`（原顺序在放图卡 `confirm` 之后） | `a1s_cam_5_scale` | 同上 |
| `mk4_camera_download` | 摄像头测试（6/6 下载图像核对） | `camera_snapshot`（原流程没有实时弹窗，后台抓图保存核对） | 在 `params` 里配 `"inspect": "a1s_cam_6_chart"` | 抓图保存后直接对这张下载图算建议，写入报告 `prints`（`算法判定依据`）与返回值 `cam_snapshot.inspection`（不改变 `cam_snapshot.ok` 与后续人工判定） |

**实时弹窗里显示的内容（`CameraLiveModal.vue`，在 `<CameraLiveView>` 实时画面下方）：**
- 建议徽标：绿色「建议正常（N/N 项达标）」或红色「建议异常（M/N 项不符合）」；
- 实时流参考帧率 FPS（用弹窗已在接收的帧计算，作为“明显卡顿”的人工参考）；
- 一句话结论 `summary` + 逐项列表（✓ / ✕ / —，中文名与实测/判据摘要）；
- 每 2 秒自动刷新一次：前端把 `CameraLiveView` **已经收到的当前 JPEG Blob** 编码成 base64 POST 给终端本地接口 `POST /api/camera-inspect-frame`，由后端离线 numpy/OpenCV 计算返回。
  - **不另开摄像头 WebSocket 连接**：摄像头 `/ws_video` 同一时刻只服务一个观众，后端如果另开连接会和弹窗拉流互抢。因此实时阶段用浏览器已拉到的帧计算；只有员工点「确认」关流后，后端才按原自动抓图逻辑抓第 6 张原图保存。

**员工点「确认」之后的时序（原流程不变，另做了防丢图加固）：**
1. 前端先关闭弹窗实时流并阻断自动重连，等设备释放约 500ms 后才 POST 确认（防止浏览器与抓帧互抢导致漏图）；
2. 后端在会话释放等待后抓一帧 JPEG 保存到 `<data_dir>/camera_images/<SN后7位>_<item>.jpg`（瞬时取流失败自动退避重抓），照片路径写进 `自动抓图` 打印的 `snapshot` 字段；
3. 若 `camera_view` 配了 `inspect`，后端对**刚保存的同一张图**再跑一次算法建议，往 `prints` 追加一条 `{"label": "算法判定依据", "value": "<建议摘要>（仅供参考）", "snapshot": ...}`（`snapshot` 指向同一路径，组包去重所以原图只上传一份）；
4. 流程照常弹出原 `input`「是 / 否」弹窗让员工判定，原 `assert` 按 `judge_cam_*` 判定。

---

## 2. 四种调用方式与怎么拿值做判据

### 2.1 实时画面弹窗展示（最常用，零脚本结构改动）

`camera_view` 动作加可选字段：

- `inspect`：`profile` 名称字符串（推荐，如 `"a1s_cam_1_clear"`）或内联 profile JSON 对象；支持 `${变量}` 模板渲染。留空/不配则不启用。
- `overrides`（可选 dict）：按检查项 `name` 覆盖 profile 中的判据/参数（支持 `${变量}`）。
- `inspect_annotate`（可选 bool，默认 `true`）：抓帧后是否在本机图片旁另存一份 `<文件名去后缀>_annotated.jpg` 标注图。**标注图只留本机、不上传 Hub、不污染 Hub 画质统计样本。**

同时 `camera_view` 会把 `inspect` 放进交互描述带给前端（`interactions[].inspect`）。旧流程不配 `inspect` 时行为与以前完全一致（包括抓图失败只记提示不影响人工判定）。

### 2.2 独立协议操作 `execute`：`camera_inspect`（供后续脚本显式调用 / 取值 / 断言）

纯电脑侧操作（挂在 `CarveraProtocol`，在 `self.connect()` 之前分发，不连串口/USB/TCP 指令通道）。

**现场抓一帧并检测保存：**
```json
{
  "type": "execute",
  "operation": "camera_inspect",
  "save_as": "cam_check",
  "params": {
    "profile": "a1s_cam_6_chart",
    "host": "${camera_host}",
    "port": 82,
    "sn": "${sn}",
    "open_file": false,
    "annotate": true,
    "timeout_ms": 8000
  }
}
```

**直接判一张已保存的图片（不重新抓摄像头）：**
```json
{
  "type": "execute",
  "operation": "camera_inspect",
  "save_as": "cam_check",
  "params": {
    "profile": "my_custom_profile",
    "image_path": "${cam_snapshot.path}",
    "overrides": {"checks": {"scale_sharp": {"conditions": [{"metric": "value", "operator": "gte", "expected": 150}]}}}
  }
}
```

`save_as` 存进变量的顶层返回字段（全部可 JSON 序列化）：

| 字段 | 类型 | 含义与用法 |
| --- | --- | --- |
| `ok` | bool | 算法/抓图流程本身是否成功返回（若失败抛 `ProtocolError`） |
| `pass` | bool | **全部非跳过检查项是否都通过**（可直接 `assert`） |
| `verdict` / `verdict_label` | str | `"PASS"`/`"FAIL"`；`"建议正常"`/`"建议异常"` |
| `judge` / `suggest` | 1 或 0 | 1 建议正常，0 建议异常（可 `set` 进 `judge_cam_*` 兼容旧流程） |
| `summary` / `message` | str | 人类可读建议结论摘要（报告/提示语可用 `${cam_check.summary}`） |
| `path` / `filename` / `bytes` / `width` / `height` | — | 图片文件与尺寸信息（现场抓帧或 `image_path` 时给出） |
| `annotated_path` | str | 本地标注图路径（未生成时为空串） |
| `profile` / `profile_hash` | str | profile 名称与实际生效内容（含 overrides）的 12 位短哈希（追溯当时用的阈值版本） |
| `passed_count` / `total_count` / `skipped_count` | int | 达标项数 / 非跳过项总数 / 跳过项数 |
| `metrics` / `checks` | dict | `checks` 以检查项 `name` 为键：`{pass, skipped, value, metrics, brief, text, expected_text, failed, box}`，可用点路径取任意子指标 |

**在流程脚本里怎么拿值、怎么断言（4 种写法）：**

1. **整项建议结论断言**（在返回带 `checks` 点路径字典的场景直接用 `checks.<name>.pass`）：
   ```json
   {"type": "assert", "actual": "cam_check.pass", "operator": "equals", "expected": true, "message": "算法检测未达标"}
   ```
   对实时画面 `camera_view` / `camera_snapshot` 的 `inspection` 建议字段，同样可引用 `${cam_snapshot.inspection.pass}` 或 `${cam_snapshot.inspection.summary}`（当前 A1S 流程不这么断言，只做打印）。
2. **引用某个具体子项或指标数值**：
   - `actual: "cam_check.checks.rack_tilt.pass"`，`operator: "equals"`，`expected: true`
   - `actual: "cam_check.checks.stripe_band.value"`，`operator: "lte"`，`expected: 30`
3. **接回原 `judge_cam_*` 变量（若想改为算法自动填建议值）**：`set` 动作 `"value": "${cam_check.judge}"` 写入变量，后面的原 `input` 若配 `optional_if_set: true` 会跳过弹窗直接用；**当前 A1S 6 项未这么做**，保持人工选择。
4. **复杂组合指标**：用现有 `calc` 动作引用 `${cam_check.checks.<name>.value}` 做加减乘除或 `min/max/abs`，再 `assert`。

### 2.3 Python 函数 API（离线批量分析、历史图片复核、集成进其它工具）

模块 `testsystem.camera_inspect`：

```python
from testsystem.camera_inspect import inspect_image, build_advice, public_result

result = inspect_image(jpg_bytes_or_path, "a1s_cam_6_chart", overrides=None, annotate=True)
clean_dict = public_result(result)          # 去掉 annotated_jpeg 二进制后的 JSON 安全字典
advice = build_advice(result)               # 紧凑建议结构（弹窗 / 打印用）
# result["annotated_jpeg"] 为标注图 JPEG 字节（annotate=True 时存在）
```

协议模块 `testsystem.protocols.run_camera_inspect(params, config=...)` 对应 `execute camera_inspect` 的完整实现，可直接传 dict 调用。

### 2.4 HTTP 接口：`POST /api/camera-inspect-frame`

供浏览器前端把已拿到的帧发给本机后端分析（不依赖也不操作摄像头设备）：
- 权限：`production`（生产测试）或 `scripts`（流程编排），需登录会话；与 `/api/test-runs` 一致。
- 请求体：`{"profile": "<名称或内联dict>", "image_base64": "<JPEG/PNG base64>", "overrides": {...可选}}`。
- 返回：`build_advice` 的紧凑结构（`checks` 为数组，`text` 已是简短 `brief`）外加 `width`、`height`。
- 错误：401/403 未登录或无权限；413 超过 10 MB；422 base64 非法、图片解码失败、profile 不存在或格式非法（前端弹窗在建议区显示原因，不影响继续看画面）。

---

## 3. 通用化：Profile 格式、查找优先级与覆盖机制

### 3.1 算法类型与输出指标（内置 8 种）

`type` 决定用哪个算法测量；判据写在 `conditions` 里引用该算法输出的 `metric` 名。**测量和判据解耦**：换阈值、换 ROI 不用改代码。

| `type` | 算法说明（OpenCV / numpy） | 主要 `metrics` 指标键（`value` 为默认主指标） |
| --- | --- | --- |
| `sharpness` | 清晰度：3×3 拉普拉斯方差或 Sobel Tenengrad；`method`: `"laplacian"`（默认）/ `"tenengrad"` | `value`（所选方法值）、`laplacian`、`tenengrad`、`contrast`（ROI 灰度标准差） |
| `exposure` | 曝光/黑屏/过曝：灰度均值与分位、暗像素与死白像素占比 | `value`/`mean`、`p5`、`p50`、`p95`、`dark_ratio`、`white_ratio`、`contrast` |
| `color_cast` | 色彩/花屏倾向：RGB 通道比与 HSV 饱和度 | `value`/`saturation`、`red_green`（R/G）、`blue_green`（B/G）、`high_sat_ratio` |
| `stripe_banding` | 条纹（Banding）：行（或列）均值去滑动均值趋势 → FFT 功率谱 → 主峰功率 / 两侧 ±3~±14 频点邻域中位数（抗白噪虚高）与去趋势峰谷幅度。`orientation`: `"horizontal"`（横纹，默认）/ `"vertical"`；`min_wavelength`（默认 3）、`max_wavelength`、`detrend_window` | `value`/`peak_ratio`、`amplitude`（峰谷灰阶差）、`std`、`wavelength_px` |
| `template_match` | 归一化互相关模板匹配 `cv2.matchTemplate(TM_CCOEFF_NORMED)`：`template`（路径/base64）、`search` 搜索窗（默认 `roi` 或整图）、`scales` 多尺度列表、`ref_center` 参考中心 `[cx, cy]`（默认搜索窗中心） | `value`/`score`、`center_x`、`center_y`、`dx`、`dy`、`margin_min`（匹配框到原图四边的最小像素余量，用于判“未裁切/完整入镜”）、`margin_left/right/top/bottom` |
| `tilt_angle` | 倾角：ROI 内 Canny 边缘 + `HoughLinesP` 线段，按长度加权角度直方图在 `reference_angle` 附近 ±`search_half_range`（默认 60°）内找主峰方向；`min_line_len`、`canny_low/high`、`max_line_gap` | `value`/`angle_diff`（与 `reference_angle` 差值绝对值，度）、`angle`（主导方向角）、`line_count`（参考线数）。找不到线段时角度指标为 `None`，判据自动判不通过 |
| `bar_contrast` | 黑白条纹/刻度对比：沿条纹法向投影 1D 亮度曲线，P90/P10 分位算 Michelson 对比度、灰阶差与去趋势自相关首峰。`orientation`: `"vertical"`（竖条，默认）/ `"horizontal"`（横条） | `value`/`contrast`（Michelson 对比度）、`delta`（P90-P10 灰阶差）、`white_level`、`black_level`、`autocorr_peak`（0~1 周期自相关强度）、`period_px` |
| `smoothness` | 连帧流畅度（卡顿）：读采集上下文里的帧间隔时间序列算最大帧间隔、帧率、间隔波动。单张静态图无连帧数据时**自动跳过**（标 `skipped`，不误把静态照片判成卡死） | `value`/`max_interval_ms`、`mean_interval_ms`、`fps`、`interval_std_ms`、`samples` |

### 3.2 Profile JSON 结构

```json
{
  "name": "my_profile",
  "version": 1,
  "unit": "ratio",
  "description": "说明文字（list_available_profiles 展示）",
  "defaults": { "params": {} },
  "checks": [
    {
      "name": "cross_center",
      "label": "中间十字",
      "type": "template_match",
      "params": {"template": "cross_center.png", "search": [0.3, 0.2, 0.4, 0.4], "search_unit": "ratio"},
      "conditions": [{"metric": "score", "operator": "gte", "expected": 0.7}]
    },
    {
      "name": "cross_sharp",
      "label": "十字局部清晰度",
      "type": "sharpness",
      "roi": {"anchor": "cross_center", "offset": [-30, -30, 60, 60]},
      "params": {"method": "laplacian"},
      "conditions": [{"metric": "value", "operator": "gte", "expected": 120}]
    }
  ]
}
```

**字段规则：**
- `checks[].name`：唯一标识，必须匹配 `^[A-Za-z_][A-Za-z0-9_]*$`（与系统点路径变量解析兼容，所以能写 `cam.checks.<name>.pass`）。`label` 为中文显示名。
- `unit`：profile 级默认坐标单位（`"pixel"` 默认 或 `"ratio"` 0~1 比例），检查项 `unit` 或 `roi.unit` 可覆盖。
- `roi` 三种形式：
  1. 省略 `roi`：整图作为测量区（`template_match` 则用 `search` 或整图作搜索窗）；
  2. 框数组 `[x, y, w, h]`：按 `unit` 解释（像素或比例）；
  3. 对象 `{"anchor": "<前置template_match的name>", "offset": [dx, dy, w, h], "unit": "pixel"}`：**左上角位于（锚点中心 x + dx，锚点中心 y + dy）**、尺寸 `w×h` 的跟随框。锚点必须是排在它前面的 `template_match` 结果（用其匹配中心 `center_x/center_y`），这样机位轻微偏差或图卡摆偏时后续清晰度/条纹 ROI 自动跟着目标走。
- `template`（`template_match` 的 `params.template`）来源：
  - 相对路径（相对 profile JSON 所在目录解析，禁止 `..` 跳出；标定工具默认存 `<profile名>/<检查名>.png`）；
  - 存在的绝对路径；
  - `data:image/png;base64,...` / `base64:<...>` / 纯长 base64 字符串（内嵌模板，方便 profile 单文件分发）。模板按路径或内容哈希缓存。
- `conditions` 判据数组：`{"metric": "指标名", "operator": "比较符", "expected": 阈值}`。
  - `operator` 支持 `equals / not_equals / gt / gte / lt / lte / between / truthy`（`between` 的 `expected` 为 `[下限, 上限]`）。所有条件同时满足（AND），该项才 `pass: true`。
  - 简写：检查项直接写 `"min": 120` / `"max": 5`（作用于 `metric` 指定或默认 `value`）也行；两者都没写则报错，不允许无判据项静默通过。
  - 指标值为 `None`（如倾角未检出直线）时判据一律判不通过，并在 `failed` 里写明实测与要求。
- `enabled: false`（或 `min` 等不适用项抛 `SkipCheck`）：该项标 `skipped: true`、`pass: true` 但不计入 `total_count`。若所有项都被跳过（`active` 为空），整组 `pass` 为 `false`，避免空配置假通过。

### 3.3 Profile 查找优先级与 `overrides` 合并

`profile` 参数为字符串名时按顺序查找（同名覆盖）：
1. 显式传入 `base_dir` 下的 `<name>.json`（仅函数调用用）；
2. **现场数据目录** `<data_dir>/camera_profiles/<name>.json`（现场标定/调阈值首选位置）；
3. **软件内置目录** `src/testsystem/camera_profiles/<name>.json`（打包后在程序 `_internal/testsystem/camera_profiles/`）。

另外 `profile` 字符串也可以直接是一个**已存在的 `.json` 文件路径**（含 `.json` 后缀且文件存在即按路径读取，模板仍相对该文件所在目录解析）。

`overrides` 按检查项 `name` 合并，**不会修改调用方原字典**，也**不会修改磁盘上的 JSON**：
```json
{
  "checks": {
    "scale_sharp": {
      "params": {"method": "tenengrad"},
      "conditions": [{"metric": "value", "operator": "gte", "expected": 500}]
    }
  }
}
```
也支持简写省略外层 `"checks"`（直接 `{ "<check_name>": {...} }`）或 `defaults.params` 深合并。由于 `execute` 的 `params` 会先递归 `render_template`，`conditions` 里的 `expected` 完全可以写成 `${阈值变量}`，让流程变量表直接调阈值。

### 3.4 如何扩展一个新算法（开发者向）

在 `src/testsystem/camera_cv.py` 添加测量函数并注册：

```python
def algo_my_metric(gray, bgr, roi, params, ctx):
    # gray / bgr 为整图数组，roi 为 (x, y, w, h) 像素框或 None
    sub = crop_roi(gray, roi) if roi is not None else gray
    score = float(sub.mean())
    return {"value": score, "score": score}, {"box": roi}  # (metrics, overlay)

CHECK_ALGORITHMS["my_metric"] = algo_my_metric
```

只要遵守这两条：
- `metrics` 键用小写蛇形命名、值为有限数值（未检出给 `None`），`value` 为主指标；
- 参数或数据错误抛 `CameraCvError`（或 `ValueError`），静态图不适用抛 `SkipCheck`。

引擎、profile 校验、`inspect_image`、`camera_view` / `camera_snapshot` `inspect`、`POST /api/camera-inspect-frame`、`camera_inspect` 操作、标定回放工具与前端建议面板**全部自动识别新 `type`，无需改一行代码**。如果某个指标适合在 Hub 做长期分布统计，也可再包一层 `image_quality.register_metric_hook` 注册到 Hub 画质表（注意 Hub 侧指标只进统计、不参与终端判定，且 `analyze_jpeg` 默认缩到宽 640，与终端原分辨率阈值不要混用）。

---

## 4. 内置 6 个默认 Profile 与现场标定/阈值验证

### 4.1 内置默认 profile（开箱可跑，零外部模板依赖）

随包 `src/testsystem/camera_profiles/` 提供 6 个 profile，全部用**比例 ROI + 无参考指标**（不依赖现场模板 PNG 就能立即出建议）：

| profile 名 | 检查项与默认参考判据（`unit: "ratio"`） |
| --- | --- |
| `a1s_cam_1_clear` | `sharpness_center`（中心 60% ROI 拉普拉斯清晰度 `≥100`）；`exposure_main`（平均亮度 30~225、P95 ≥55、过曝像素占比 ≤0.65）；`color_main`（R/G 0.65~1.45、B/G 0.6~1.45） |
| `a1s_cam_2_stripe` | `stripe_band`（横向条纹 FFT 峰值比 `peak_ratio ≤30`）；`exposure_dim`（平均亮度 ≥8，排除画面黑死） |
| `a1s_cam_3_table_rack` | 左 / 中 / 右三段视野纹理清晰度各 `≥45` + 整体曝光 `mean 30~225, p95 ≥50`（无模板版视野覆盖参考；完整入镜精确模板判据需标定后添加） |
| `a1s_cam_4_rack_angle` | `rack_tilt`（ROI 主方向相对 `reference_angle` 的偏差 `angle_diff <30`°，默认基准角 0°，标定后自动写现场基准角）+ 区域清晰度 `≥40` |
| `a1s_cam_5_scale` | `scale_sharpness`（标尺局部清晰度 `≥90` 且灰度标准差 `contrast ≥20`）+ `scale_contrast`（条纹/刻度投影灰阶差 `delta ≥30`） |
| `a1s_cam_6_chart` | 中间十字 + 下方左/中/右共 4 个十字比例 ROI 清晰度各 `≥90`，加 `stripe_14`（14 号条纹区域灰阶差 `delta ≥40` 且对比度 `≥0.25`） |

**重要说明（为什么保留比例 ROI 初值）：** 默认阈值是参考初值（清晰度等指标高度依赖图卡纹理、分辨率与镜头对焦位置），所以当前流程把它作为**实时参考建议**放在弹窗里，由员工做最终判定。要让 3/6 完整入镜、4/6 基准倾角、5/6 标尺位置、6/6 十字定位更准，在产线找一台**确认合格的标准机**跑一次下面的标定工具即可自动覆盖现场目录。

### 4.2 标定工具 `camera_calibrate`：从标准机基准图生成精确 profile

模块 `src/testsystem/camera_calibrate.py`（在部署机上用内置 Python 运行；源码环境执行 `python -m testsystem.camera_calibrate ...`）。

**方式 A：区域规格 JSON（无显示器 / 可复现推荐）**

准备一个 `regions.json`（`box` 为该基准图像素坐标 `[x, y, w, h]`）：
```json
[
  {"name": "cross_anchor", "type": "template_match", "box": [296, 144, 48, 48], "min_score": 0.7, "search_pad": 45},
  {"name": "cross_sharp", "type": "sharpness", "anchor": "cross_anchor", "offset": [-24, -24, 48, 48], "ratio": 0.6},
  {"name": "cross_bottom_1", "type": "template_match", "box": [104, 334, 48, 48], "min_score": 0.65},
  {"name": "stripe_14", "type": "bar_contrast", "box": [200, 225, 220, 80], "params": {"orientation": "vertical"}, "ratio": 0.65}
]
```

运行：
```bash
python -m testsystem.camera_calibrate build \
  --name a1s_cam_6_chart \
  --image D:/标定样本/好机6号机位基准图.jpg \
  --spec regions.json
```

自动生成并写入 `<data_dir>/camera_profiles/a1s_cam_6_chart.json` 及模板 PNG（`<data_dir>/camera_profiles/a1s_cam_6_chart/<检查名>.png`）：
- `template_match` 自动裁模板图、外扩 `search_pad`（默认 40px）作搜索窗、记录 `ref_center`，默认判据 `score >= min_score`（可加 `"margin_min": 8` 顺带判完整入镜不被裁切）。
- 其它项未写 `conditions` 时，工具先在基准图上实测该 ROI（含锚点换算后的像素框）的真实指标，再按安全系数自动生成初值阈值（如清晰度 = 基准 × `ratio`（默认 0.6），倾角自动把基准图主导角写进 `reference_angle`、判据 `angle_diff < max_diff`（默认 30°）等）。显式给了 `conditions` 则优先用你的。
- **因为写在数据目录 `<data_dir>/camera_profiles/` 下，同名自动覆盖包内默认 profile，不用改流程 JSON、不用重新发版、不用重启服务进程**（每次分析实时读文件）。注意新 terminal 在线更新只替换程序目录、不动旁边的数据目录，所以标定结果在在线升级后依然保留！

**方式 B：鼠标交互框选（有桌面的终端）**
```bash
python -m testsystem.camera_calibrate build --name a1s_cam_6_chart --image 好机6号机位.jpg --interactive --kind cam6
```
按窗口提示依次鼠标框选对应区域回车确认（`--kind` 支持 `cam1`~`cam6` 预设顺序，内置 6 项常用检查链，如 6/6 的 4 个十字模板 + 条纹框、5/6 自动算相对前一个锚点的 offset）。无显示环境会自动报错并提示改用 `--spec` 方式。

**在标定后给 3/6、4/6、6/6 加模板锚定判据的推荐做法：**
- 用 `--kind cam3` 交互框出刀架特征模板与台面特征模板生成 `a1s_cam_3_table_rack.json`（判 `score` 位置与匹配）；若想判“没被图像边缘裁切”，在生成的 JSON 对应 `template_match` 的 `conditions` 里加一条 `{"metric": "margin_min", "operator": "gte", "expected": 8}`。
- 用 `--kind cam4` 生成 `a1s_cam_4_rack_angle.json`（自动以好机倾角为 `reference_angle`）。

### 4.3 样本回放 `evaluate`：用真实好/坏图验证误判与漏判

拿一批已知合格机抓图和已知缺陷图（失焦、镜头遮挡、偏装超 30°、条纹明显、图卡放偏）跑同一套 profile：

```bash
python -m testsystem.camera_calibrate evaluate \
  --profile a1s_cam_6_chart \
  --good D:/样本/合格 \
  --bad D:/样本/失焦 D:/样本/条纹异常
```

输出 JSON 报告：
- `good_total / good_pass / good_false_fail / good_pass_rate`：好图通过情况与误拦数；
- `bad_total / bad_caught / bad_missed / bad_catch_rate`：坏图拦截情况与漏过数；
- `check_value_ranges`：每个检查项在好图和坏图里的 `value` 最小 / 中位 / 最大值（据此调整 `conditions` 阈值到两组分布之间留余量的位置）；
- `failures`：具体哪些好图被误判、哪些坏图被漏过及原因摘要。

也可直接调 Python 函数 `evaluate_samples(profile_or_path, good_paths, bad_paths)` 集成进自定义脚本。

---

## 5. 抓图不丢与 6 张图上传 Hub 的保证

1. **实时阶段不抢流**：算法分析用浏览器已收到的帧经 HTTP 发给本机后端，不再开第二条 `/ws_video`。
2. **确认后先关流再抓帧**：点确认先关闭 `CameraLiveView` 并禁止 2 秒自动重连，等待设备释放会话后再 POST 唤醒后端抓帧。
3. **抓帧退避重试**：后端连接释放等待（`snapshot_settle_ms` 默认 400ms）后抓帧；TCP 未连上（`stage=connect`，连接超时上限 3s）快速失败不空等，已连上后的握手/取流/断流失败按 `snapshot_retries`（默认重试 2 次，共最多 3 次，退避 800ms）重抓。抓图与重试耗时全部计入 `paused_ms`，不占测试项超时、不计入 `duration_ms`。
4. **同名防覆盖**：同一测试项有多个看图动作时默认文件名追加 `_v{动作序号}`。
5. **上传 Hub 链路不变**：前 5 张通过 `自动抓图` 打印的 `snapshot: {path, filename, bytes}` 被 `collect_run_images` 收集（重复的 `算法判定依据` 打印指向同一 `snapshot`，按 `(item_id, 文件路径)` 去重只上传一张）；第 6 张由 `camera_snapshot` 返回值 `actual`（含 `path`/`filename`）自动被 `collect_run_images` 识别。图片在运行收尾打包成 base64 写进发件箱，断网补传不依赖本机原图是否还在，Hub 入库后随报告弹窗展示并计算 Hub 画质分布（只传 6 张原图，不传 `*_annotated.jpg`）。

---

## 6. 离线打包内置（产线电脑不用装依赖）

- `pyproject.toml` 核心 `dependencies` 直接包含 `"numpy>=1.26,<3"` 和 `"opencv-python-headless>=4.10,<6"`（headless 不带 Qt 界面库，避免与系统 Qt 冲突和多余体积），`uv.lock` 锁定版本。
- CI 打包步骤 `uv run --extra hardware --with pyinstaller python packaging/build.py` 会把这两个核心依赖装进构建环境并由 PyInstaller 收进目录式程序的 `_internal/`（Windows 收 `cv2` `.pyd` 等二进制，Linux 收 `cv2.abi3.so` 与依赖 `.so`）。
- 三道硬校验防“打出缺算法的包”：
  1. `packaging/build.py` `check_build_env()` 的 `REQUIRED_MODULES` 增加 `numpy` 与 `cv2`：构建环境没装齐直接中止构建，不会让 PyInstaller 只打一行警告就静默产出一个缺算法的包。
  2. `packaging/testsystem.spec` 显式加 `hiddenimports = ["numpy", "cv2"]` 与 `datas` 收 `camera_profiles` JSON 目录；打包后 `verify_bundled_algorithms()` 先检查 `_internal` 下 `numpy/`、`cv2` 二进制和默认 profile JSON 都在。
  3. 同一个 `verify_bundled_algorithms()` 接着在隔离临时数据目录里**实际运行刚打出来的可执行程序 `testsystem --check`**（`check_main` 会真实 `import numpy`、`import cv2` 并加载全部 6 个默认 profile）：缺 DLL / `.so` 或漏收文件，CI 的打包 job 直接失败，发布包里绝不含不能离线运行的半成品。同时现场任何电脑解压后手工运行一次 `testsystem --check` 也能看到这几项是否通过。
