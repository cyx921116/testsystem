"""本轮黑盒结果 vs 历史结果（blackbox_test/results 的最新记录）对照，输出回归项与全部 FAIL 清单。"""
from __future__ import annotations

import json
import pathlib
import sys

AUDIT = pathlib.Path(__file__).resolve().parent.parent
HIST = AUDIT.parent / "results"
OUT = AUDIT / "out"


def load(path: pathlib.Path) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    if not path.exists():
        return latest
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            latest[rec["id"]] = rec
    return latest


lines = []
regress, still, fixed, new = [], [], [], []
total = {"pass": 0, "fail": 0}
for path in sorted((AUDIT / "results").glob("cases_*.jsonl")):
    module = path.stem[len("cases_"):]
    cur = load(path)
    old = load(HIST / path.name)
    fails = [r for r in cur.values() if r["status"] != "PASS"]
    npass = sum(r["status"] == "PASS" for r in cur.values())
    total["pass"] += npass
    total["fail"] += len(fails)
    old_fail = {k for k, v in old.items() if v["status"] != "PASS"}
    lines.append(f"\n## {module}: {npass} PASS / {len(fails)} FAIL（历史 {len(old)} 例，历史 FAIL {len(old_fail)}）")
    for r in sorted(fails, key=lambda x: x["id"]):
        was = old.get(r["id"])
        tag = "NEW" if was is None else ("回归" if was["status"] == "PASS" else "历史也失败")
        (regress if tag == "回归" else new if tag == "NEW" else still).append((module, r["id"]))
        lines.append(f"- [{tag}] {r['id']} {r['title']}\n    期望: {r.get('expected', '')[:300]}\n    实际: {r.get('actual', '')[:400]}")
    for k in sorted(old_fail - {r['id'] for r in fails}):
        if k in cur:
            fixed.append((module, k))
            lines.append(f"- [历史失败→本轮通过] {k} {cur[k]['title']}")
lines.insert(0, f"# 黑盒回归对照：本轮 {total['pass']} PASS / {total['fail']} FAIL；回归 {len(regress)}，新增 {len(new)}，历史也失败 {len(still)}，历史失败本轮通过 {len(fixed)}")
(OUT / "bb_compare.md").write_text("\n".join(lines), encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
print("\n".join(lines))
