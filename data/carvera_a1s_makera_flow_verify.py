# -*- coding: utf-8 -*-
"""端到端验证「Makera A1S 功能测试（功能测试区）」与「Makera A1S 疲劳与加工测试（疲劳测试区）」。

- 独立数据目录 data\\verify_a1s_makera\\ 的全新数据库（不碰用户 8000 实例的库），carvera
  通讯项用内置仿真（transport=simulator），两条流程全流程对仿真机执行；
- 调试运行（debug=1）：不生成报告、不计复测次数，跑完打印逐项结果；
- 人工交互（confirm/input 弹窗）由后台线程自动应答：input 按「变量→默认实测值」表回填
  （判定项回 1、数值项回判定区间内的合格值），confirm 直接确认；
- 所有 sleep 按 SPEED_DIVISOR 加速（疲劳 2h 压缩到约 4 分钟），验证真实动作序列但不等真实时长；
- 仿真机 play 后会在第 20 次状态查询时自动“加工完成”回 Idle，而疲劳流程要轮询 132 次，
  末步 abort 会撞上“Not currently playing”拒绝应答——验证脚本里把这两类拒绝（含换文件时
  “Currently printing”）按普通文本放行，只影响验证，不影响真机行为。

两条流程全部测试项 PASS 退出码 0，否则 1。
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from copy import deepcopy

#: 系统 python 没装项目依赖（fastapi 等）：不是仓库 venv 解释器时，改用 venv 重新执行本脚本
VENV_PYTHON = r"D:\PythonPro\PythonPro-test\.venv\Scripts\python.exe"
if sys.executable.lower() != VENV_PYTHON.lower() and os.path.exists(VENV_PYTHON):
    result = subprocess.run([VENV_PYTHON, "-I", os.path.abspath(__file__), *sys.argv[1:]])
    sys.exit(result.returncode)

sys.path.insert(0, r"D:\PythonPro\PythonPro-test\src")
sys.path.insert(0, r"D:\PythonPro\PythonPro-test\data")

from carvera_a1s_makera_flow import FATIGUE_FLOW, FUNCTIONAL_FLOW, inject  # noqa: E402
from testsystem.protocols import CarveraProtocol  # noqa: E402
from testsystem.database import Database  # noqa: E402
from testsystem.executor import TestExecutor  # noqa: E402
from testsystem.utils import json_dumps, new_id, utc_now  # noqa: E402

VERIFY_DIR = r"D:\PythonPro\PythonPro-test\data\verify_a1s_makera"
DB_PATH = os.path.join(VERIFY_DIR, "testsystem.db")
SN = "A1SVERIFY2026M001"
SPEED_DIVISOR = 40  # sleep 加速倍数

#: 加工测试文件在产线 SD 卡上已预置（流程只 play 不上传）；验证用的仿真机里按同样路径种入
#: 等价文件，内容无关紧要（仿真进度按状态查询推进，不看行数）
SIM_NC_FILES = {
    "/sd/gcodes/fatigue-test-a1s.nc": "G21\nG90\nM3 S10000\nG0 X30 Y30\n" + "G1 X280 F4000\nG1 X30\n" * 200 + "M5\n",
    "/sd/gcodes/pcb-test-air.nc": (
        "G21\nG90\nM3 S8000\nG0 X10 Y10\nM6 T2\n" + "G1 X90 F1500\nG1 X10\n" * 20
        + "M6 T3\n" + "G1 X90 F800\nG1 X10\n" * 20 + "M5\nG0 X0 Y0\n"
    ),
    "/sd/gcodes/laser-test-air.nc": "G21\nG90\nM321\nM325 S80\nM3 S60\nG0 X20 Y20\nG1 X120 F1200\nG0 Y22\nG1 X20\nM5\nM324\nG0 X0 Y0\n",
    "/sd/gcodes/4th-test-air.nc": "G21\nG90\nM3 S8000\nG91\n" + "G1 A360 F2000\n" * 30 + "M5\nG90\nG0 A0\n",
    "/sd/config.txt": "stop_on_cover_open true\n",
}


def tolerate_refusals() -> None:
    """验证专用：仿真机 20 次轮询后自动结束加工，流程末步 abort 会收到“Not currently playing”，
    PCB/激光等结束模式换文件 play 可能撞上“Currently printing”——只在本验证进程里把这两类
    设备拒绝当普通应答放行，让「真机不会发生」的仿真时序差异不阻塞验证。"""
    original = CarveraProtocol._refusal

    def _refusal(self, result):  # noqa: ANN001, ANN202
        if isinstance(result, str) and result in {
            "Not currently playing",
            "Currently printing, abort print first",
        }:
            return None
        return original(self, result)

    CarveraProtocol._refusal = _refusal


def seed_sim_files(db: Database) -> None:
    """把加工测试文件种入验证库 carvera 内置通讯项的仿真配置（不碰生产库）。"""
    row = db.one("SELECT config_json FROM protocol_configs WHERE name = 'carvera'")
    assert row is not None, "carvera 内置通讯项不存在"
    config = json.loads(row["config_json"])
    config.setdefault("files", {}).update(SIM_NC_FILES)
    with db.transaction() as connection:
        connection.execute(
            "UPDATE protocol_configs SET config_json = ? WHERE name = ?",
            (json.dumps(config, ensure_ascii=False), "carvera"),
        )


#: input 弹窗的自动应答默认值（变量名 → 数值）：judge_* 为人工判定项（1=合格，走兜底），
#: meas_* / wp_* / machine_* 为人工测量/记录项，回填判定区间内的合格值
INPUT_DEFAULTS = {
    "wp_code": 1085, "wp_id": 1085, "machine_code6": 123456,
    "meas_power_temp": 40, "meas_led_faults": 1, "meas_wp_voltage": 3.9,
    "meas_24k_time": 90, "meas_spindle_temp": 45,
    "meas_runout": 0.01, "meas_sq_x": 0.05, "meas_sq_y": 0.05,
    "meas_hx1": 0.0, "meas_hx2": 0.005, "meas_hdx": 0.005,
    "meas_hy1": 0.0, "meas_hy2": 0.005, "meas_hdy": 0.005,
    "meas_hz1": 0.0, "meas_hz2": 0.005, "meas_hdz": 0.005,
    "meas_calib_range": 0.005,
    "meas_mv_xn": 0.005, "meas_mv_xp": 0.005, "meas_mv_yn": 0.005,
    "meas_mv_yp": 0.005, "meas_mv_zn": 0.005, "meas_mv_zp": 0.005,
    "meas_par_x": 0.1, "meas_par_y": 0.1,
    "meas_anchor_x": 120, "meas_anchor_y": 90, "meas_probe5_range": 0.01,
    "meas_m376_dev": 0.02, "meas_x_recheck": 0.02, "meas_flat_dev": 0.2,
    "meas_focus": 38,
    "meas_wobble": 0.01, "meas_rssi": -55,
    "meas_block_len": 20.05, "meas_block_width": 12.05, "meas_block_depth": 1.03,
    "meas_laser_y": 0.3, "meas_laser_x": 0.3,
    "meas_wp_v_now": 4.05, "meas_cutoff_v": 4.1,
}


def default_answer(variable: str) -> float:
    """按变量名取自动应答值：测量/记录项按上表，判定项（judge_*）与缺省兜底回 1（合格）。"""
    if variable in INPUT_DEFAULTS:
        return INPUT_DEFAULTS[variable]
    return 1.0


def sped_up_flow(flow: dict) -> dict:
    """深拷贝流程并把所有 sleep 除以 SPEED_DIVISOR：验证真实动作序列但不等真实时长。"""
    flow = deepcopy(flow)
    for step in flow["steps"]:
        for action in step["actions"]:
            if action.get("type") == "sleep":
                action["duration_ms"] = max(500, round(int(action["duration_ms"]) / SPEED_DIVISOR))
    return flow


def build_message_map(flows: list[dict]) -> list[tuple[str, str]]:
    """从流程定义提取「弹窗静态前缀 → 变量名」表：运行时消息按最长前缀匹配。"""
    pairs = []
    for flow in flows:
        for step in flow["steps"]:
            for action in step["actions"]:
                if action.get("type") == "input":
                    prefix = str(action.get("message", "")).split("${")[0]
                    pairs.append((prefix, str(action["variable"])))
    return sorted(pairs, key=lambda item: -len(item[0]))


def answer_loop(executor: TestExecutor, run_id: str, message_map: list[tuple[str, str]], stop: threading.Event) -> None:
    """后台自动应答线程：轮询待处理弹窗并按映射表回填。"""
    answered: set[str] = set()
    while not stop.is_set():
        try:
            pending = executor.interaction_states(run_id)
        except Exception:
            pending = []
        for item in pending:
            if item["id"] in answered:
                continue
            answered.add(item["id"])
            message = str(item.get("message", ""))
            kind = item.get("kind")
            if kind == "confirm":
                executor.interaction_response(run_id, item["id"], "confirm", None)
                print(f"[弹窗] 确认：{message[:60]}")
                continue
            if kind == "camera_view":
                # 摄像头画面弹窗：仿真通讯项没有真实摄像头，直接确认（真机上操作员看完画面再点）
                executor.interaction_response(run_id, item["id"], "camera_view", None)
                print(f"[弹窗] 摄像头画面确认：{message[:60]}")
                continue
            variable = next((name for prefix, name in message_map if message.startswith(prefix)), "")
            value = default_answer(variable) if variable else 1.0
            result, detail = executor.interaction_response(run_id, item["id"], "input", value)
            print(f"[弹窗] 输入 {variable or '?'}={value}（{result} {detail}）：{message[:50]}")
        time.sleep(0.3)


def run_flow(db: Database, executor: TestExecutor, flow: dict, message_map: list[tuple[str, str]]) -> tuple[int, str]:
    """以调试运行执行一条流程，返回（未通过项数, 运行状态）。"""
    row = db.one("SELECT * FROM scripts WHERE name = ?", (flow["name"],))
    assert row is not None, f"流程未写入：{flow['name']}"
    definition = json_dumps(sped_up_flow(flow))

    run_id = new_id("run")
    with db.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO products(sn, product_model, first_seen_at) VALUES (?, ?, ?)",
            (SN, flow["product_model"], utc_now()),
        )
        connection.execute(
            "INSERT INTO test_runs(id, sn, product_model, script_id, script_version, script_snapshot_json, "
            "station, operator, status, debug, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', 1, ?)",
            (run_id, SN, flow["product_model"], row["id"], row["version"], definition, "STATION-01", "admin", utc_now()),
        )
        for sequence, step in enumerate(flow["steps"]):
            connection.execute(
                "INSERT INTO test_items(run_id, item_id, node_id, path, item_name, sequence, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'PENDING')",
                (run_id, step["id"], step["id"], step["id"], step["name"], sequence),
            )

    print(f"\n{'=' * 30} 执行：{flow['name']}（{len(flow['steps'])} 个测试项）{'=' * 30}")
    stop = threading.Event()
    worker = threading.Thread(target=answer_loop, args=(executor, run_id, message_map, stop), daemon=True)
    worker.start()
    started = time.monotonic()
    executor._run_safely(run_id)
    stop.set()
    worker.join(timeout=2)
    print(f"耗时 {time.monotonic() - started:.0f}s（sleep 加速 {SPEED_DIVISOR} 倍）")

    run = db.one("SELECT status, error FROM test_runs WHERE id = ?", (run_id,))
    failed = 0
    for item in db.all(
        "SELECT item_name, status, message, attempts, duration_ms FROM test_items "
        "WHERE run_id = ? ORDER BY sequence", (run_id,),
    ):
        if item["status"] != "PASS":
            failed += 1
        print(f"  [{item['status']}] {item['item_name']}  attempts={item['attempts']}  "
              f"{item['duration_ms']}ms  {item['message'] or ''}")
    print(f"运行状态: {run['status']}  error={run['error']}")
    # 清理：调试验证运行与 SN 登记不留档
    with db.transaction() as connection:
        connection.execute("DELETE FROM test_items WHERE run_id = ?", (run_id,))
        connection.execute("DELETE FROM control_events WHERE run_id = ?", (run_id,))
        connection.execute("DELETE FROM test_runs WHERE id = ?", (run_id,))
    return failed, str(run["status"])


def main() -> int:
    # 独立数据目录：先清掉上次的验证库
    shutil.rmtree(VERIFY_DIR, ignore_errors=True)
    os.makedirs(VERIFY_DIR, exist_ok=True)
    functional_id, fatigue_id = inject(DB_PATH)
    print(f"流程已注入验证库：功能测试区 id={functional_id}，疲劳与加工区 id={fatigue_id}")

    db = Database(DB_PATH)
    db.initialize()
    seed_sim_files(db)
    tolerate_refusals()
    executor = TestExecutor(db)
    message_map = build_message_map([FUNCTIONAL_FLOW, FATIGUE_FLOW])

    failed_fn, status_fn = run_flow(db, executor, FUNCTIONAL_FLOW, message_map)
    failed_ft, status_ft = run_flow(db, executor, FATIGUE_FLOW, message_map)

    ok = failed_fn == 0 and failed_ft == 0 and status_fn == "PASS" and status_ft == "PASS"
    print(f"\n{'全部通过' if ok else f'未通过：功能区 {failed_fn} 项 / 疲劳区 {failed_ft} 项'}，验证库：{DB_PATH}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
