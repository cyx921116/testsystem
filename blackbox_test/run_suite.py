"""Windows 全业务 HTTP 回归。每轮建独立目录，按组复用固定的本机端口。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
GROUPS = (
    ("auth_sys", "flows_comm", "runs_reports", "aging"),
    ("flash_fw", "hub_console", "hub_edge", "terminal_deep"),
    ("multi_conflict", "hub_aggregation", "sync_master", "regression"),
    ("sync_chain", "sync_data"),
)


def main() -> int:
    names = {name for group in GROUPS for name in group}
    scripts = {p.stem.removeprefix("test_"): p for p in (HERE / "scripts").glob("test_*.py")}
    if names != scripts.keys():
        raise RuntimeError(f"请核对测试分组，差异 {names.symmetric_difference(scripts)}")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modules", nargs="+", choices=sorted(names), help="仅重跑指定模块，保留独立结果")
    args = parser.parse_args()
    if args.modules:
        names = set(args.modules)
    results = HERE / "results"
    results.mkdir(exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix="suite-", dir=results))
    print(f"本轮目录 {dest}", flush=True)
    for part in ("scripts", "envs", "results", "tmp"):
        (dest / part).mkdir()
    # 脚本根据 __file__ 定位和清理自己的 envs、results，绝不复用历史目录。
    for script in scripts.values():
        shutil.copy2(script, dest / "scripts")
    for helper in ("bb_common.py", "aggregate.py", "export_routes.py"):
        shutil.copy2(HERE / helper, dest)
    config = dest / "testsystem.conf"
    config.touch()
    env = {key: value for key, value in os.environ.items() if not key.startswith("TESTSYSTEM_")}
    env.update(TESTSYSTEM_CONFIG=str(config), TESTSYSTEM_HUB_DISCOVERY="false",
               TESTSYSTEM_DATA_DIR=str(dest / "envs" / "default"),
               TMP=str(dest / "tmp"), TEMP=str(dest / "tmp"), PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    subprocess.run([sys.executable, dest / "export_routes.py"], env=env, check=True)

    def run(name: str) -> int:
        with (dest / f"{name}.log").open("w", encoding="utf-8") as log:
            result = subprocess.run([sys.executable, dest / "scripts" / scripts[name].name],
                                    env=env, stdout=log, stderr=subprocess.STDOUT)
        print(f"{name} 退出码 {result.returncode}", flush=True)
        return result.returncode

    codes = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for group in GROUPS:
            codes.extend(pool.map(run, [name for name in group if name in names]))
    subprocess.run([sys.executable, dest / "aggregate.py"], env=env, check=True)
    summary = json.loads((dest / "summary.json").read_text("utf-8"))
    totals = summary["totals"]
    if any(codes) or names != summary["modules"].keys() or totals["pass"] + totals["skip"] != totals["cases"]:
        print(f"有模块未完成或断言失败，请核对 {dest}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
