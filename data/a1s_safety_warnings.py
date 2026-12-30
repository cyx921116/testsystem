# -*- coding: utf-8 -*-
"""Makera A1S 两个工站流程的员工人身安全红色警示与安全防护增强（纯函数、幂等、不改步骤 ID/顺序/数量）。

红色警示实现方式：复用前端 `promptFormat.ts` 已有的 `[red]…[/red]` 标签（渲染为亮红加粗 `#ff6b6b`、字重 700），
生成 `confirm` 安全警示弹窗（按钮「确认继续」，底部始终有「终止测试」），首行 `[red]【XX警示】…[/red]`、
第二行给出明确防护动作，全部满足：原始 message ≤65 字符、去标签可见文字 ≤60 字符、无 `**`、detail 纯文本非空。
因此不依赖前端重新发版即可在现有终端上弹出红色警示，并兼容既有 JSON 构建器的提示长度规则。

除红色警示弹窗外，还补齐两处新能力/安全缺口：
- 脚本 23 摄像头 5/6（刀架前端标尺）：G53 到位后用项目新加的 `manual_jog` 手动控制页面让员工小幅微调取景，
  下一项下载图像保持当前机位不动，不破坏 G53 固定机位检查链；主轴高速档、风扇与集尘输出步骤补齐异常自动关闭 `cleanup_actions`。
- 脚本 22 的 13 个 `manual_jog` 手动控制弹窗主提示首行直接加红色点动防夹/防超程警示。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Callable

TOKEN_RE = re.compile(r"\[(red|orange|yellow|green|cyan|blue)\]([\s\S]*?)\[\/(?:\1)?\]|\*\*([\s\S]*?)\*\*", re.I)
INTERACTIVE_TYPES = frozenset({"confirm", "input", "camera_view", "manual_jog", "foreach"})


def visible_text(text: str) -> str:
    segs: list[str] = []
    last = 0
    for m in TOKEN_RE.finditer(text):
        segs.append(text[last:m.start()])
        segs.append(m.group(2) if m.group(1) is not None else m.group(3))
        last = m.end()
    segs.append(text[last:])
    return "".join(segs)


def check_red_warning_message(message: str, max_raw: int = 65) -> None:
    assert message.startswith("[red]") and "[/red]" in message, message
    first_line = message.splitlines()[0]
    assert "警示】" in first_line and "【" in first_line, message
    assert "**" not in message, message
    assert len(message) <= max_raw, (len(message), message)
    vis = visible_text(message)
    assert "**" not in vis and not re.search(r"\[/?[a-z]+\]", vis, re.I), message
    assert 0 < len(vis.strip()) <= 60, (len(vis), message)


def _w(message: str, detail: str) -> dict[str, Any]:
    check_red_warning_message(message)
    assert detail.strip() and len(detail) <= 2000
    return {"type": "confirm", "message": message, "detail": detail}


def _before_first_confirm(a: dict) -> bool:
    return a.get("type") == "confirm"


def _before_first_input(a: dict) -> bool:
    return a.get("type") == "input"


def _before_var(var: str) -> Callable[[dict], bool]:
    return lambda a: a.get("variable") == var


def _before_op(op: str) -> Callable[[dict], bool]:
    return lambda a: a.get("type") == "execute" and a.get("operation") == op


def _before_raw(prefix: str) -> Callable[[dict], bool]:
    return lambda a: (
        a.get("type") == "execute" and a.get("operation") == "raw"
        and str(a.get("params", {}).get("command", "")).strip().startswith(prefix)
    )


def _before_move(axis: str, distance: float) -> Callable[[dict], bool]:
    return lambda a: (
        a.get("type") == "execute" and a.get("operation") == "move"
        and a.get("params", {}).get("axis") == axis and a.get("params", {}).get("distance") == distance
    )


def _before_send(a: dict) -> bool:
    return a.get("type") == "send"


def _walk_tests(nodes: list[dict]):
    for n in nodes:
        if n.get("type") == "test":
            yield n
        elif n.get("type") == "condition":
            yield from _walk_tests(n.get("then") or [])
            yield from _walk_tests(n.get("else") or [])


def _by_id(flow: dict) -> dict[str, dict]:
    return {str(t["id"]): t for t in _walk_tests(flow.get("steps") or [])}


def _insert_confirm(step: dict, warn: dict, pred: Callable[[dict], bool]) -> None:
    actions = step["actions"]
    if any(a.get("type") == "confirm" and a.get("message") == warn["message"] for a in actions):
        return
    idx = next((i for i, a in enumerate(actions) if pred(a)), None)
    if idx is None:
        raise ValueError(f"步骤 {step.get('id')} 找不到红色警示插入锚点：{warn['message'][:24]}")
    actions.insert(idx, warn)


def _insert_input_gate(step: dict, variable: str, message: str, detail: str,
                       pred: Callable[[dict], bool]) -> None:
    actions = step["actions"]
    if any(a.get("variable") == variable for a in actions):
        return
    assert message.endswith("？") and len(message) <= 65 and "**" not in message, message
    assert len(visible_text(message)) <= 60
    idx = next((i for i, a in enumerate(actions) if pred(a)), None)
    if idx is None:
        raise ValueError(f"步骤 {step.get('id')} 找不到警示门禁插入锚点：{variable}")
    ins = {"type": "input", "variable": variable, "message": message,
           "input_mode": "yes_no", "min": 0, "max": 1, "detail": detail}
    ass = {"type": "assert", "actual": variable, "operator": "equals", "expected": 1,
           "message": "安全警示确认未选择「是」，人员未授权继续该项风险操作"}
    actions[idx:idx] = [ins, ass]


def _merge_cleanup(step: dict, items: list[dict]) -> None:
    for it in items:
        assert it.get("type") == "execute", f"cleanup 禁止交互动作：{it}"
    existing = list(step.get("cleanup_actions") or [])
    for it in existing:
        assert it.get("type") not in INTERACTIVE_TYPES, (step.get("id"), it)

    def sig(a: dict) -> tuple:
        p = a.get("params") or {}
        return (a.get("type"), a.get("operation"), p.get("command"), a.get("data"))

    keys = {sig(a) for a in existing}
    for it in items:
        if sig(it) not in keys:
            existing.append(it)
            keys.add(sig(it))
    if not existing:
        return
    assert len(existing) <= 20, f"{step.get('id')} cleanup 超过 20 上限"
    step["cleanup_actions"] = existing


def _prepend_mj_red(step: dict, red_line: str) -> None:
    red_full = f"[red]{red_line}[/red]"
    for a in step["actions"]:
        if a.get("type") != "manual_jog":
            continue
        msg = str(a["message"])
        if msg.startswith("[red]"):
            continue
        new_msg = f"{red_full}\n{msg}"
        vis = visible_text(new_msg)
        assert len(vis.strip()) <= 60 and "**" not in vis, (step["id"], vis)


# ---------- 脚本 23：Makera A1S ATC机型整机功能初测 ----------


def apply_safety_to_atc(flow: dict[str, Any]) -> dict[str, Any]:
    """在脚本 23 当前定义上做幂等安全增强（不跑 patch_atc_flow 重写页面已调提示；不改步骤数/ID/名称/禁用状态）。"""
    out = copy.deepcopy(flow)
    by = _by_id(out)

    # 1. 主轴高速旋转：补异常/中止自动停主轴 cleanup；首档与最高档前加红色警示；异响接头项禁手拉电源线
    for sid in ("mk2_spindle_5k", "mk2_spindle_10k", "mk2_spindle_20k", "mk2_spindle_24k", "mk2_spindle_sound"):
        if sid in by:
            _merge_cleanup(by[sid], [{"type": "execute", "operation": "spindle_off", "params": {"timeout_ms": 10000}}])

    _insert_confirm(by["mk2_spindle_5k"], _w(
        "[red]【高速旋转警示】主轴即将升速高速运转[/red]\n长发衣袖收拢扎好，手严禁伸入机内碰刀具",
        "本流程后续连续进行 5000/10000/20000/24000 转转速测试。开主轴前确认：① 钨钢棒 T1 已拉刀夹紧且刀号非空刀/非激光；"
        "② 台面无松动工装与杂物；③ 长发扎起、不穿宽松袖口/戴手套靠近主轴；④ 主轴运转中严禁用手触碰主轴、刀具或表架。",
    ), _before_op("spindle_speed"))

    _insert_confirm(by["mk2_spindle_24k"], _w(
        "[red]【24000 转超速警示】高转速离心力与振动大[/red]\n确认上盖防护闭合，人员勿贴近主轴正面",
        "24000 rpm 属本机最高转速档，刀具/套环如未插到底或有微小裂纹存在飞出风险。升速前确认刀具插到底并拉紧、主轴周围无易卷入物；"
        "升速观察期间站在侧面安全位置，出现异常振动异响立即点终止测试或按急停。",
    ), _before_op("spindle_speed"))

    snd = by.get("mk2_spindle_sound")
    if snd is not None:
        run_c = next((a for a in snd["actions"] if a.get("type") == "confirm" and "主轴正以 10000 转运行" in str(a.get("message", ""))), None)
        sound_red_msg = "[red]【高速警示】主轴 10000 转禁手拉电源线[/red]\n只准目视接头与听异响，看完点【继续】停主轴"
        if run_c is not None and run_c["message"] != sound_red_msg:
            run_c["message"] = sound_red_msg
            prev_detail = str(run_c.get("detail") or "").strip()
            run_c["detail"] = (
                "【人身安全重申】主轴正以 10000 转高速旋转，严禁在旋转中用手来回拉扯主轴电源线、触碰主轴或刀头（防卷入、触电与夹伤）；"
                "本项只做远距离目视接头外观和耳听异响，如需检查接头插拔必须在主轴完全停转后进行。"
            ) + ("\n\n" + prev_detail if prev_detail else "")

    # 2. 自动松/拉刀 M490 防夹防坠（含条件分支内子步骤）
    tool_atc_confirms = {
        "sp_tool_empty_clamp": (
            "[red]【夹伤警示】空刀将直接拉刀夹紧 T1[/red]\n托稳棒下端外侧，手指严禁伸入夹头孔",
            "点确认前脚本不会夹刀，但确认后自动发 M490.1 拉刀（夹头瞬间闭合并向内拉紧）。钨钢棒带套环需插到底，单手托住棒体下端外侧防掉落，"
            "另一只手完全离开夹头孔与压帽边缘，切勿用手指去勾夹头内孔对中。",
            _before_first_confirm,
        ),
        "sp_tool_switch_clamp": (
            "[red]【换刀夹伤警示】将先松旧刀再夹新刀 T1[/red]\n扶稳旧刀外侧防掉，手指严禁入夹头孔",
            "主轴当前带非 T1 刀/模块，脚本先自动发 M490.2 松刀（松脱瞬间刀具可能下坠）再发 M490.1 夹紧。松刀前必须扶稳旧刀下段金属外圆、"
            "勿捏套环松边；换新 T1 时托住棒体插到底再授权夹紧。",
            _before_first_confirm,
        ),
        "mk2_tool_loose": (
            "[red]【松刀掉落警示】即将自动松刀释放钨钢棒[/red]\n托住 T1 棒下端外侧，手勿触夹头缝隙",
            "自动松刀（M490.2）松开瞬间夹头对刀具的保持力释放，若手未托稳会掉落砸手或磕碰台面；托刀手放在夹头下方外侧，严禁伸到压帽正下方夹缝。",
            _before_first_confirm,
        ),
        "mk1_probe_install": (
            "[red]【装探针防夹防断警示】即将自动夹紧探针[/red]\n托探针金属主体勿捏针尖，手远离夹头",
            "有线探针针尖细长易弯断。装入探针时手指拿金属外壳中下部，切勿捏着探针针尖或把手指伸进主轴夹头孔内对中；"
            "确认插到底并托稳后再点【继续】自动 M490.1 拉刀夹紧。",
            _before_first_confirm,
        ),
        "mk4_laser_tool": (
            "[red]【换激光模块防夹警示】自动松探针夹激光头[/red]\n先扶稳探针防坠，手指严禁伸入夹头孔",
            "先 M490.2 松卸有线探针 T0 再 M490.1 夹紧激光模块（T8888）。松探针前扶稳探针杆防掉落折断；装激光模块时托住外壳侧壁、避开镜头与出线口，"
            "手不得放在夹头与模块法兰之间。",
            _before_first_confirm,
        ),
        "mk2_led_tool": (
            "[red]【拆激光装刀警示】松激光头再夹钨钢棒[/red]\n激光头冷却后再拿，扶稳刀具手勿入夹头",
            "刚结束激光测试的激光模块头部温度可能偏高，若烫手请先戴手套或稍等散热；松卸与装夹均为自动打刀动作，托稳模块/刀具下段，手指严禁伸入夹头孔。",
            _before_first_confirm,
        ),
        "mk4_finish_install": (
            "[red]【收尾松刀断电警示】自动松刀与拆驱动[/red]\n托稳钨钢棒防掉落，拔驱动装背板先断电",
            "收尾先自动 M490.2 松刀释放主轴上的钨钢棒 T1，托稳后再取刀。后续拆 5 轴 8825 驱动、装背板钣金属于硬件拆装：必须整机断电并确认电容/主轴停稳后操作，"
            "防触电、防钣金锐边割手、防扳手打滑磕伤。",
            _before_first_confirm,
        ),
    }
    for sid, (msg, detail, pred) in tool_atc_confirms.items():
        if sid in by and not by[sid].get("disabled"):
            _insert_confirm(by[sid], _w(msg, detail), pred)

    # 3. 风扇与集尘器：卷夹/负压红色警示 + 异常自动关闭 cleanup
    fan_specs = {
        "mk1_spindle_fan": (
            "[red]【风扇卷夹警示】风扇高速转，手指勿入护网[/red]\n长发袖口远离进风口，只在外围感受风力",
            "主轴风扇 50%/100% 档位吹出的风压与转速较高，绝不可为了「感受最大风力」把手伸进护网或对着叶片吹气，袖口、工牌挂绳与长发远离旋转风扇。",
            _before_first_confirm,
            "spindle_fan_off",
        ),
        "mk1_power_fan": (
            "[red]【风机负压警示】电源/集尘风机吸力很强[/red]\n手与衣物远离风口网罩，勿堵住出风口",
            "电源风扇（流程按 M801/M802 测试）与集尘气流通道产生较强负压，切勿用手或纸张贴近/封堵进风口测试吸力，防负压夹吸手指或纸片卷入。",
            _before_first_confirm,
            "vacuum_off",
        ),
        "mk1_cabin_fan": (
            "[red]【机箱风扇警示】扇叶转动中勿伸手入风口[/red]\n站在外部出风口旁感受风力变化",
            "机舱风扇测试时会依次输出 50% 与 100% 风力，只需站在机箱出风口外侧用手心感受气流变化，严禁打开护网或把手伸到风扇叶片平面上方。",
            _before_first_confirm,
            "machine_fan_off",
        ),
        "mk2_ext_out": (
            "[red]【集尘负压警示】集尘器通电将自动启停[/red]\n手衣物远离吸口软管，线缆理顺防绊倒",
            "集尘器接上扩展输出后测试 50%/100% 吸力并切换 Auto 联动，设备可能随时自行启动。确认集尘器放在平稳处、软管吸口不对向人，"
            "电源线与信号线不横跨走道防绊倒。",
            _before_first_confirm,
            "ext_out_off",
        ),
    }
    for sid, (msg, detail, pred, cleanup_op) in fan_specs.items():
        if sid in by and not by[sid].get("disabled"):
            _insert_confirm(by[sid], _w(msg, detail), pred)
            _merge_cleanup(by[sid], [{"type": "execute", "operation": cleanup_op, "params": {"timeout_ms": 10000}}])

    # 4. 信号/按钮/急停/探针激光（插在原 confirm 之前，保留 signal_check 紧邻原操作确认框）
    signal_warns = {
        "mk1_signal_probe": (
            "[red]【探针针尖警示】针尖尖锐防刺伤防压弯[/red]\n指腹沿轴向轻压测头，勿斜推猛戳针尖",
            "按压有线探针测试信号时，请用指腹正对测头活动部位沿轴向轻压；严禁拿镊子/工具硬刺针尖，也不要侧向扳动针尖，防针尖折断或刺伤手指。",
        ),
        "mk1_signal_calib": (
            "[red]【对刀器防夹警示】手指勿伸入压头缝隙[/red]\n指腹垂直轻压触头中心，触发后松开",
            "自动对刀器为弹性顶杆结构，按压时只用指腹放在顶面中心向下压，手指不要抠在顶面与底座之间的环形缝隙里，防松手回弹夹手。",
        ),
        "mk1_signal_estop": (
            "[red]【急停断动力警示】按下立即切动力报警[/red]\n确认主轴无负载外力，测完旋开复位",
            "按下急停会使驱动器立即断动力、主轴断电停转并触发声光报警；若主轴或三轴此时正承受外力（如压着工装/探针），突然卸力可能弹开。确认无受力后再按下并保持约 1 秒，随后顺时针旋开复位。",
        ),
        "mk2_wp_wireless_signal": (
            "[red]【无线探针针尖警示】按压防刺伤压弯[/red]\n手持外壳沿轴向轻按，勿用硬物顶刺",
            "无线探针同样为精密测头，手持金属外壳中部，用另一只手指腹轻压测头触发端，勿将针尖顶在硬桌面或金属板上用力按压。",
        ),
        "mk2_ext_in": (
            "[red]【拆滤芯粉尘警示】拆滤芯有粉尘外逸[/red]\n戴口罩手套轻拆，防金属边缘割伤",
            "人为拿掉集尘器滤芯触发扩展输入告警时，滤芯表面积聚木屑/金属粉尘，拆卸易扬尘并被金属滤网边缘割手；请佩戴口罩和手套，在通风处轻拿轻放。",
        ),
        "mk4_air_echo": (
            "[red]【高压气喷警示】气流吹起碎屑会伤眼[/red]\n戴护目镜，出气嘴严禁对人勿对人吹",
            "压缩空气喷出高速气流会吹起台面铝屑/粉尘入眼，且出气嘴或接头松脱会像鞭子甩动。测试前戴护目镜，手握稳出气嘴使其朝向安全空地，严禁对人吹气或嬉戏。",
        ),
        "mk4_air_visual": (
            "[red]【高压气甩管警示】气管未插紧会甩脱[/red]\n接头确认锁紧再开气，出气嘴朝安全处",
            "接气路时先确认供气压力稳定、快插接头插到底并轻拉不掉；观察漏气时手勿去拧带压气管螺纹或硬按漏气点，发现严重漏气先关气阀再处理。",
        ),
        "mk4_camera_scale": (
            "[red]【刀架近距移位警示】主轴移到刀架近旁[/red]\n合上盖防碰，机床停稳后再放图卡",
            "G53 G0 X-2 Y-145 Z-2 机位靠近刀架前端，自动移动前确认台面上无超高杂物、量具未架在刀架附近；必须等脚本走完 wait_motion 弹出后续对位窗口（机床 Idle 停稳）再靠近放图卡。",
        ),
        "mk4_camera_calib": (
            "[red]【自动标定防夹警示】标定自动移位两次[/red]\n取出图卡杂物、合上上盖后再运行",
            "VCalStart 启动后机器自动移动两次位置进行拍照标定，行程中途不等人。开跑前确认：① 测试图卡已撤走；② 标定板用销钉插牢固定且平整；"
            "③ 上盖完全合上（脚本会强制断言 cover=1）；④ 台面密度板无散落螺钉/工具。标定中听到异响立即按急停，勿开盖扑上去。",
        ),
        "mk4_finish_home": (
            "[red]【收尾自动归零警示】确认人已退机外[/red]\n钣金断电装好，回零时严禁开盖伸手",
            "收尾项会自动执行 HOME 归零并回间隙位。归零前确认主轴刀具已取下、5 轴驱动拆卸与背板安装已在断电下完成且螺钉无遗漏在机内，人员退到机外安全位置。",
        ),
    }
    for sid, (msg, detail) in signal_warns.items():
        if sid in by and not by[sid].get("disabled"):
            _insert_confirm(by[sid], _w(msg, detail), _before_first_confirm)

    _insert_confirm(by["mk4_camera_table_rack"], _w(
        "[red]【自动回零移位警示】主轴将自动回零移位[/red]\n须合上上盖，运动中严禁开盖伸手",
        "摄像头视野检查会自动 HOME 并执行 G53 移动到指定机位。运动全程机盖闭合保护（脚本会断言 cover=1），如需进机内调整请等测试项结束且机器完全停稳。",
    ), _before_op("home"))

    # 激光探头目视：插在开激光动作（tool_sensor_power_on / M494.0）之前
    _insert_confirm(by["mk1_probe_laser_visual"], _w(
        "[red]【探针激光护目警示】即将点亮探针激光[/red]\n激光严禁射向人眼，侧方观察看完即关",
        "有线探针内置激光指示光为可见激光束，切勿手持探针把激光口对准自己或旁人眼睛（含反光镜片/亮面金属反射）。请把探针激光口朝下或朝安全暗色面固定好再点亮。",
    ), _before_op("tool_sensor_power_on"))
    _insert_confirm(by["mk2_wp_laser"], _w(
        "[red]【无线激光护目警示】将点亮探针激光[/red]\n激光口朝下安全方向，严禁直视激光束",
        "手持无线探针点亮激光（M494.0）时，先用腕带/手法固定激光口朝向（朝下或朝非镜面安全靶面），人员眼睛不要位于激光出射轴线上；"
        "观察弹窗看完点继续后脚本先停补发，但探针自身超时熄灭有几秒延迟，期间仍勿把激光口对人。",
    ), _before_raw("M494.0"))

    # 5. 激光模块激光测试模式：开启激光模式前强制护目/反射光警示
    _insert_confirm(by["mk4_laser_mode"], _w(
        "[red]【激光伤眼高危警示】即将进入激光模式[/red]\n必戴激光护目镜！防铝台面反光入眼",
        "进入激光模式（M321.2/M323）后激光模块处于出光测试态。即使测试功率不高，铝合金台面或金属刀架的镜面/漫反射光也可能造成视网膜灼伤。"
        "必须确认：① 佩戴与激光波长匹配的激光护目镜；② 激光头下方无酒精、纸张、美纹纸、塑料膜等易燃物；③ 周围人员知晓并已退开；"
        "④ 身体任何部位不进入激光出射下方光路。",
    ), _before_op("laser_enter"))
    _insert_confirm(by["mk4_laser_visual"], _w(
        "[red]【激光目视伤眼警示】弱光激光也伤眼[/red]\n戴护目镜侧视散射光，严禁正对光点看",
        "弱光目视用于检查激光点清晰度与位置，不是让人凑近直视光源。请佩戴激光护目镜，站在侧后方通过漫反射/散射光斑判断光点状态；"
        "若看不清禁止俯身到主轴正下方凑近看，先点继续关闭激光再排查角度。",
    ), _before_op("laser_enter"))

    # 6. 刷机/重启回零/断电重上电自动回零/疲劳连续运动
    _insert_confirm(by["mk1_fw_upgrade"], _w(
        "[red]【固件刷写警示】升级过程禁断电拔 USB[/red]\n刷写重启时勿伸手入机，确认机内无杂物",
        "本项自动核验固件版本，版本不符时在线刷写目标固件（刷写过程设备会 OTA 重启并短时断线自动重连）。刷写与重启阶段严禁断电或拔 USB 线（会导致固件变砖）；"
        "等待重连期间由软件自动轮询恢复，人员勿进机内触碰主轴与运动部件。",
    ), _before_op("firmware_upgrade"))
    _insert_confirm(by["mk1_sd_reload"], _w(
        "[red]【重载重启回零警示】重启后三轴自动归零[/red]\n确认工作区无人手与工具再复位启动",
        "本项下发 reset 重启 MCU 使新上传的 TF 卡配置生效，重启完成后自动 HOME 归零。回零时三轴会快速移动寻找零点开关，请在点继续前确认机内无人手伸入、"
        "主轴下方无垫块/工具未取走。",
    ), _before_op("reset"))
    _insert_confirm(by["mk1_home"], _w(
        "[red]【上电归零警示】三轴高速找限位开关[/red]\n严禁手扶主轴箱或伸进机内看限位",
        "上电归零时三轴按回零方向快速移动并碰限位开关再回撤，限速与惯性下仍有夹碰力。员工只需站在侧面看状态与指示灯由黄变蓝，"
        "严禁用手伸到轴端帮忙碰限位或扶住主轴箱感觉位置。",
    ), _before_op("home"))

    _insert_input_gate(
        by["mk4_machine_name"], "saf_atc_reboot_pwr",
        "[red]【断电上电警示】重上电机器会自动回零[/red]\n先确认主轴停稳再断电，手离开机内再送电？",
        "本项要求整机断电 5 秒再重新上电以生效蓝牙广播名。断电前先确认主轴已停止旋转，拔插电源线手握插头本体勿拽电线防触电/拉断线；"
        "重新上电后固件初始化完成可能自动回零，送电前务必确认手、工具和零散线缆已全部离开工作区。确认已理解并准备好选【是】（未准备好选【否】）。",
        _before_first_confirm,
    )

    _insert_confirm(by["mk2_led_fatigue"], _w(
        "[red]【2 分钟连续运行警示】带刀自动跑轨迹[/red]\n主轴带 T1 全程运动，合好护盖严禁伸手",
        "LED 灯条疲劳观测 2 分钟内主轴夹着刀具连续沿 NC 轨迹高速移动，且亮红灯自检。开跑前确认：① T1 钨钢棒已夹牢；② 台面无遗留工具/探针；"
        "③ 防护上盖已合上（脚本强制断言 cover=1）；④ 观察期间如需离岗保持上盖关闭，任何人不得打开上盖或伸手入机内取物；"
        "若出现异常撞击/火花/剧烈异响立即拍急停，或在电脑上点「终止测试」。",
    ), _before_op("play"))

    # 7. 新功能 manual_jog：摄像头 5/6 标尺取景在 G53 到位后给员工小幅微调取景机会（下一项抓图不动机位）
    scale = by["mk4_camera_scale"]
    if not any(a.get("type") == "manual_jog" for a in scale["actions"]):
        w_idx = next((i for i, a in enumerate(scale["actions"])
                      if a.get("type") == "confirm" and "测试图卡反向放置" in str(a.get("message", ""))), None)
        if w_idx is None:
            raise ValueError("mk4_camera_scale 缺少放图卡 confirm 锚点，无法插入取景 manual_jog")
        scale["actions"].insert(w_idx, {
            "type": "manual_jog",
            "message": "[green]取景微调（可选）[/green] **如需微调标尺取景可小幅点动**，调好点【完成调整，继续测试】",
            "detail": "机床已自动走到 G53 G0 X-2 Y-145 Z-2 规定机位并停稳。一般情况下请保持规定坐标不动，直接点【完成调整，继续测试】进入放图卡步骤；"
                      "仅当实时画面里刀架前端标尺略偏出画面时，才在下方手动控制页面以 0.5mm 小步距小幅微调 X/Y/Z 让标尺居中清晰（弹窗内可看 MPos/WPos）。\n\n"
                      "安全提醒：主轴与刀架就在近旁，点动前双手离开主轴/刀架活动部位，严禁大幅点动撞向刀架；手动调位时先别急着把图卡贴上去。"
                      "关窗后机床保持当前坐标不再移动，随后按原提示反向放置测试图卡并贴紧刀架，下一项下载图像将继续沿用此机位。",
            "axes": ["X", "Y", "Z"], "step": 0.5, "feed": 300,
        })

    return out


# ---------- 脚本 22：Makera A1S 校准标定（副本） ----------


def apply_safety_to_cal(flow: dict[str, Any]) -> dict[str, Any]:
    """校准标定流程的员工安全红色警示增强（幂等，配合脚本 22 现有 manual_jog 与条件夹松刀逻辑）。"""
    out = copy.deepcopy(flow)
    by = _by_id(out)

    # 1. 自动松/拉刀红色防夹防坠警示（不影响 0 弹窗 already_* 分支；插入在原 yes_no 确认之前保持变量紧邻 assert）
    for tag, label in (("t1_start", "默认钨钢棒 T1"), ("t3_mid", "加长钨钢棒 T3"), ("t0_probe", "有线探针 T0")):
        heavy = tag == "t3_mid"
        extra = "加长棒较长较重，务必双手竖直扶稳插到底防坠落砸手/砸台面；" if heavy else ""
        if tag == "t0_probe":
            extra = "装探针时捏金属主体勿碰针尖；"
        empty_step = by.get(f"{tag}_empty_clamp_t{label_tool_no(tag)}")
        if empty_step is not None:
            _insert_confirm(empty_step, _w(
                "[red]【自动夹刀警示】空刀将直接拉刀夹紧[/red]\n托稳刀具下端外侧，手严禁伸入夹头孔",
                f"目标刀：{label}。{extra}脚本判定当前为空刀，跳过 M490.2 松刀，在你点【是】后立即发 M490.1 拉刀（夹头瞬间闭合内拉）。"
                "先托稳刀具插到底，另一只手完全离开压帽与夹头孔，再选【是】授权夹刀。",
            ), _before_var(f"{tag}_empty_in"))
        sw_step = by.get(f"{tag}_switch_clamp_t{label_tool_no(tag)}")
        if sw_step is not None:
            _insert_confirm(sw_step, _w(
                "[red]【先松后夹警示】将自动松旧刀再夹新刀[/red]\n扶稳旧刀防掉，手指严禁入夹头孔",
                f"目标刀：{label}。{extra}主轴已移动到间隙位停稳。下方确认扶稳后会先自动发 M490.2 松刀（旧刀松脱可能下坠）、"
                "取下后提示装新刀再发 M490.1 夹紧。松刀与夹刀全过程手指都不要伸进夹头孔或去摸压帽内沿。",
            ), _before_var(f"{tag}_sw_hold_old"))
    loose_step = by.get("empty_after_t3_do_loose")
    if loose_step is not None:
        _insert_confirm(loose_step, _w(
            "[red]【卸棒松刀警示】自动松刀卸加长钨钢棒[/red]\n双手托稳长棒下端，手远离夹头缝隙",
            "卸下加长钨钢棒 T3 转空刀，长棒重心离夹头远、自重较大，M490.2 松刀瞬间必须用双手竖直托住棒体外圆防斜坠打手或磕台面。"
            "取棒后把棒放到专用托架/保护套内，勿随手搁在台面边缘滚落。",
        ), _before_var("empty_after_t3_do_loose_hold"))

    # 2. 主轴径向跳动（手动盘动）：手捏棒体盘动前红警
    _insert_confirm(by["mk2_spindle_runout"], _w(
        "[red]【手动盘动防夹警示】手捏棒体外圆缓慢盘[/red]\n手指勿入夹头夹缝，勿碰百分表针架",
        "主轴径向跳动改为手动盘动主轴测量（主轴全程保持停转、不自动启动）：请用手握住钨钢棒外圆或夹头外侧平稳转动主轴，"
        "不要把手伸向百分表针尖或磁座支架附近，也不要把手指塞进夹头夹爪/套环缝隙里借力转动，防夹伤和表针打弯。",
    ), _before_var("meas_runout"))

    # 3. 自动对刀 Calibrate（M491）下压接触安全
    _insert_confirm(by["mk3_calib_repeat"], _w(
        "[red]【自动对刀警示】带长棒自动下压对刀器[/red]\n确认表架手物退出路径，防顶弯压伤",
        "Calibrate 会自动移动主轴让加长钨钢棒 T3 下压接触自动对刀器。虽然前面已提示移开垂直度百分表，再次确认对刀器顶面无铁屑杂物、"
        "无任何量具/标定板伸入对刀区，且双手已离开机内再执行。",
    ), _before_op("calibrate_tool"))
    _insert_confirm(by["mk4_probe_repeat"], _w(
        "[red]【探针对刀防损警示】探针自动下压对刀[/red]\n确认 T0 夹紧针尖端正，双手远离对刀区",
        "有线探针 T0 将进行 1 次基准 Calibrate 与后续连续 5 次精度 Calibrate。若探针刀号未标对（非 T0）或探针针尖偏摆/未夹紧，自动下压会压断针尖；"
        "对刀接触期间主轴会自动运动，切勿用手帮忙扶探针或伸到对刀器旁看接触瞬间。",
    ), _before_op("calibrate_tool"))

    # 4. 平行度 F1000 滑表：起点读数录完后、快速移动前做最后红色确认
    for sid, axis, dist_mm in (("mk3_x_parallel", "X", 250), ("mk3_y_parallel", "Y", 180)):
        pred = _before_move(axis, -dist_mm)
        _insert_confirm(by[sid], _w(
            f"[red]【滑表快移警示】{axis} 带表快速移 {dist_mm}mm[/red]\n磁座吸牢滑座，表针不出台沿不刮台阶",
            f"接下来百分表磁座/表架随 {axis} 滑座以 F1000 速度移动 {dist_mm}mm（随后自动退回原位）。移动前最后检查：磁座吸附面清洁且吸牢、"
            "表杆锁紧螺母拧紧、表针沿直线压在台面基准面上且全程有行程余量（不会在端头触底折弯）；确认人离机后再点【确认继续】。",
        ), pred)

    # 5. 旋转轴缠绕夹伤警示
    _insert_confirm(by["mk2_rotary_360"], _w(
        "[red]【旋转缠绕警示】卡盘正反各转 360°[/red]\n理顺 4 轴线缆防缠，手与衣袖离卡盘",
        "4 轴工装卡盘即将正反各转一整圈（360°）。若 4 轴电源/信号线悬挂在卡盘旋转半径内，转圈会把线缆绞紧拉断甚至带动卡盘甩脱；"
        "必须把线缆固定在工作区外圈不随卡盘甩动的位置，卡爪扳手绝不能插在卡盘上未取下。",
    ), _before_move("A", 360))
    _insert_confirm(by["mk2_rotary_rehome"], _w(
        "[red]【复位回零警示】设 A=0 后重启回零[/red]\n标记贴牢线理顺，复位前手离旋转轴",
        "脚本先转 A=45° 并设工作坐标 A=0，随后下发 reset 整机重启并自动 HOME 回零、回 Work Origin。重启自动回零期间卡盘与三轴都会动，"
        "确认线缆不缠卡盘、手已离开后再复位。",
    ), _before_op("reset"))
    _insert_confirm(by["mk2_5th_axis"], _w(
        "[red]【5 轴自动转动警示】check_5th 自动旋转[/red]\n确认线缆不缠，手离开卡盘与开关区",
        "check_5th 由固件自动驱动第 5 轴正转、触发零点开关后反转回位，中途无确认暂停。开始前确认 5 轴驱动接线稳固、旋转区无人手与工具干涉。",
    ), _before_raw("check_5th"))

    # 6. 电机人为阻挡（最高危机械冲击）：发阻挡运动指令前紧贴红色授权确认
    for sid in ("mk4_motor_block_x", "mk4_motor_block_y", "mk4_motor_block_z"):
        _insert_confirm(by[sid], _w(
            "[red]【强行阻挡高危警示】电机将硬顶至堵转[/red]\n伴剧烈冲击异响，双手面部远离严禁近看",
            "本项故意让运动轴低速顶住阻挡工装直到触发堵转/硬限位保护报警（H=21/22/23/24）。堵转瞬间机械冲击、振动和噪声都很大，"
            "工装或碎片可能崩脱。确认：① 主轴为空刀无探针/刀具；② 阻挡工装固定牢靠不夹在活动缝里；③ 双手已抽离且按原提示选【是】；"
            "④ 人员面部离开机床侧壁开孔与缝隙，站在机侧安全距离外。点【确认继续】后立即自动触发阻挡。",
        ), _before_send)
    _insert_confirm(by["mk4_axis_loose"], _w(
        "[red]【上电手检夹伤警示】轻晃三轴只推外框[/red]\n手指严禁伸导轨滑块、丝杆缝隙内",
        "阻挡测试完机器已重新 HOME 并处于上电 Idle。用手前后左右上下轻推主轴箱/滑座外框感受是否有异常间隙时，切勿为了「看得清」把手指伸进"
        "线轨滑块接缝、滚珠丝杆螺母或联轴器之间——即使主轴未转，推拉滑座也会带动丝杆转动夹手。",
    ), _before_first_input)

    # 7. 手动对刀器强磁 / 锚点重启 / M376 / X 复检 / AutoLevel
    _insert_confirm(by["mk4_manual_calib"], _w(
        "[red]【强磁吸附夹手警示】磁座会猛吸夹头[/red]\n捏磁座外缘勿垫吸附面，确认吸牢再动",
        "手动对刀器底部强磁靠近主轴夹头时会在几厘米内突然加速吸合，若手指夹在磁座底面与夹头金属之间会造成重度夹伤/夹紫。"
        "请手捏磁座两侧外壳把磁座引到夹头上方侧面慢慢靠近，吸附后轻拉确认不掉再点动三轴。",
    ), lambda a: a.get("type") == "manual_jog")
    _insert_confirm(by["mk4_anchor_calib"], _w(
        "[red]【标定断电重启警示】重启后自动回零[/red]\n断电后插拔电源线，送电前手全部离机",
        "锚点 1 标定写配置后需 Apply 并整机断电重启生效。断电前确认主轴停稳、对刀器线缆从地面/运动件上理开；重新上电后机器初始化可能自动归零，"
        "未确认机内无人手前不要上电。",
    ), _before_first_input)
    _insert_confirm(by["mk4_x_straightness"], _w(
        "[red]【M376 自动探测警示】探针自动下压扫描[/red]\n探针尖未顶死大理石面，双手全部离机",
        "关窗确认点位后直接下发 M376 由固件自动完成全程直线度探测（含多次移动与探针下压）。若前一步手动点动把探针压死在尺面上或偏到大理石尺外，"
        "自动探测会撞针。请最后确认探针尖在尺面正上方留有空隙且 T0 信号线余量够全行程拉动，再点继续。",
    ), _before_raw("M376"))
    _insert_confirm(by["mk4_x_recheck"], _w(
        "[red]【复检带表快移警示】X 往返移动 240mm[/red]\n表针不出尺边不触底，手与线离滑座",
        "复检将驱动 X 滑座以 F1000 快速往返 240mm 后停下录表值。移动前确认百分表磁座牢固、表针在尺面全程有效长度内滑动且预压余量足够；"
        "运行途中表针若掉到尺边外或顶住表座底，读数无效需重测，但严禁在移动中伸手去扶表架。",
    ), _before_move("X", -240))
    _insert_confirm(by["mk4_flatness"], _w(
        "[red]【AutoLevel 自动探平警示】自动下压 25 次[/red]\n密度板固定不滑移，全程严禁手入台面",
        "5×5 AutoLevel（M495）会在密度板上网格自动下压探测 25 次并生成台面补偿。探测期间台面随时可能有探针落下，"
        "任何人不得为了擦灰或扶板把手伸进探测区；启动前确认密度板四角垫平无翘边。",
    ), _before_raw("M495"))

    # 8. 13 个 manual_jog 手动控制弹窗首行直接加红色点动警示（减少多一次弹窗，手在点动按钮旁就看到红字）
    mj_prefix_default = "【点动防夹防碰】小步距靠近，手离夹点表针勿超程"
    mj_red_lines = {
        "mk3_home_repeat_x": "【点动防夹】已锁被测 X 轴，点 Y/Z 勿碰表针超程",
        "mk3_home_repeat_y": "【点动防夹】已锁被测 Y 轴，点 X/Z 勿碰表针超程",
        "mk3_home_repeat_z": "【点动防夹】已锁被测 Z 轴，点 X/Y 勿碰表针超程",
        "mk4_manual_calib": "【点动与强磁防夹】手离夹头夹点，磁座吸牢再动轴",
        "mk4_x_straightness": "【探针防刺防撞】0.5mm 小步距下探，针尖勿顶大理石",
        "mk4_x_recheck": "【点动防夹】表针预压勿超量程，手离滑座夹缝",
    }
    for sid, st in by.items():
        if any(a.get("type") == "manual_jog" for a in st["actions"]):
            line = mj_red_lines.get(sid, mj_prefix_default)
            for a in st["actions"]:
                if a.get("type") == "manual_jog" and not str(a["message"]).startswith("[red]"):
                    a["message"] = f"[red]{line}[/red]\n{a['message']}"
                    vis = visible_text(a["message"])
                    assert len(vis.strip()) <= 60, (sid, vis)

    return out


def label_tool_no(tag: str) -> int:
    return {"t1_start": 1, "t3_mid": 3, "t0_probe": 0}[tag]
