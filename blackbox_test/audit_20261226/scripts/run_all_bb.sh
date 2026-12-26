#!/usr/bin/env bash
# 后台重跑全部黑盒模块（分批并行），结果落在 audit_20261226/results 与 logs。
# 关闭终端自动发现，避免测试终端向本机 8100 上的真实 Hub 广播探测。
set -u
REPO="/d/PythonPro/PythonPro-test"
AUDIT="$REPO/blackbox_test/audit_20261226"
PY="$REPO/.venv/Scripts/python.exe"
export PYTHONIOENCODING=utf-8 PYTHONUTF8=1 TESTSYSTEM_HUB_DISCOVERY=false TESTSYSTEM_NO_BROWSER=1
mkdir -p "$AUDIT/logs"

run_group() {
  local pids=()
  for name in "$@"; do
    ( "$PY" "$AUDIT/scripts/test_${name}.py" > "$AUDIT/logs/${name}.log" 2>&1
      echo "exit=$?" >> "$AUDIT/logs/${name}.log" ) &
    pids+=($!)
  done
  for pid in "${pids[@]}"; do wait "$pid"; done
  echo "[group done] $* $(date +%H:%M:%S)"
}

echo "start $(date +%H:%M:%S)"
run_group auth_sys flows_comm runs_reports aging
run_group flash_fw hub_console hub_edge terminal_deep
run_group multi_conflict hub_aggregation sync_master regression
run_group sync_chain sync_data
echo "all done $(date +%H:%M:%S)"
