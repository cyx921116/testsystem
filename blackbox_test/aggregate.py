"""汇总黑盒测试结果：接口覆盖率、用例统计、缺陷清单。输出 summary.json 供报告使用。"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

BB = Path(__file__).resolve().parent
RESULTS = BB / "results"


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def main() -> None:
    main_routes = {(r["methods"] + " " + r["path"]) for r in json.loads((BB / "routes_main.json").read_text(encoding="utf-8"))}
    hub_routes = {(r["methods"] + " " + r["path"]) for r in json.loads((BB / "routes_hub.json").read_text(encoding="utf-8"))}
    # 路由表里 methods 可能是 "GET,POST" 组合，展开成单方法操作
    def expand(routes: set[str]) -> set[str]:
        out = set()
        for item in routes:
            methods, path = item.split(" ", 1)
            for m in methods.split(","):
                out.add(f"{m} {path}")
        return out
    main_ops, hub_ops = expand(main_routes), expand(hub_routes)
    cloud_file = BB / "routes_cloud.json"
    cloud_ops = expand({(r["methods"] + " " + r["path"]) for r in json.loads(cloud_file.read_text(encoding="utf-8"))}) if cloud_file.exists() else set()

    hit_main: set[str] = set()
    hit_hub: set[str] = set()
    hit_cloud: set[str] = set()
    ambiguous: set[str] = set()
    modules = defaultdict(lambda: {"cases": 0, "pass": 0, "fail": 0, "skip": 0, "boundary": 0, "bugs": []})
    all_cases: list[dict] = []

    for hits_file in sorted(RESULTS.glob("hits_*.jsonl")):
        module = hits_file.stem[len("hits_"):]
        for rec in load_jsonl(hits_file):
            hit = rec.get("hit")
            if not hit:
                continue
            table = rec.get("table")
            if table == "main":
                hit_main.add(hit)
            elif table == "hub":
                hit_hub.add(hit)
            elif table == "cloud":
                hit_cloud.add(hit)
            else:
                in_main, in_hub = hit in main_ops, hit in hub_ops
                if hit in cloud_ops:
                    hit_cloud.add(hit)
                if in_main and in_hub:
                    ambiguous.add(hit)
                    hit_main.add(hit)
                    hit_hub.add(hit)
                elif in_main:
                    hit_main.add(hit)
                elif in_hub:
                    hit_hub.add(hit)

    for cases_file in sorted(RESULTS.glob("cases_*.jsonl")):
        module = cases_file.stem[len("cases_"):]
        seen: dict[str, dict] = {}
        for rec in load_jsonl(cases_file):
            seen[rec["id"]] = rec
        for rec in seen.values():
            all_cases.append(rec)
            m = modules[module]
            m["cases"] += 1
            m["pass"] += rec["status"] == "PASS"
            m["skip"] += rec["status"] == "SKIP"
            m["fail"] += rec["status"] == "FAIL"
            m["boundary"] += bool(rec.get("boundary"))
            if rec.get("bug"):
                m["bugs"].append({"case": rec["id"], "title": rec["title"], **rec["bug"]})

    summary = {
        "coverage": {
            "main": {"total": len(main_ops), "hit": len(hit_main & main_ops),
                     "missing": sorted(main_ops - hit_main)},
            "hub": {"total": len(hub_ops), "hit": len(hit_hub & hub_ops),
                    "missing": sorted(hub_ops - hit_hub)},
            "cloud": {"total": len(cloud_ops), "hit": len(hit_cloud & cloud_ops),
                      "missing": sorted(cloud_ops - hit_cloud)},
            "ambiguous_no_table": sorted(ambiguous),
        },
        "modules": dict(modules),
        "totals": {
            "cases": len(all_cases),
            "pass": sum(c["status"] == "PASS" for c in all_cases),
            "fail": sum(c["status"] == "FAIL" for c in all_cases),
            "skip": sum(c["status"] == "SKIP" for c in all_cases),
            "boundary": sum(bool(c.get("boundary")) for c in all_cases),
            "bugs": sum(len(m["bugs"]) for m in modules.values()),
        },
        "cases": all_cases,
    }
    (BB / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    cov = summary["coverage"]
    print(f"main: {cov['main']['hit']}/{cov['main']['total']}  hub: {cov['hub']['hit']}/{cov['hub']['total']}  cloud: {cov['cloud']['hit']}/{cov['cloud']['total']}")
    print(f"cases: {summary['totals']}")
    for name, m in modules.items():
        print(f"  {name}: {m['cases']} cases, {m['fail']} fail, {m['skip']} skip, {m['boundary']} boundary, {len(m['bugs'])} bugs")
    skipped = [f"{c['id']} {c['title']}（{c['actual']}）" for c in all_cases if c["status"] == "SKIP"]
    if skipped:
        print("skipped:", *skipped, sep="\n  ")
    if cov["main"]["missing"]:
        print("main missing:", *cov["main"]["missing"], sep="\n  ")
    if cov["hub"]["missing"]:
        print("hub missing:", *cov["hub"]["missing"], sep="\n  ")


if __name__ == "__main__":
    main()