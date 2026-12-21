# -*- coding: utf-8 -*-
"""给 cases_aging.jsonl 中的 FAIL 用例补充根因分析（bug 字典）。运行一次即可，重复运行幂等。"""
import json
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "results" / "cases_aging.jsonl"

BUGS = [
    {
        "match": "channels=true",
        "severity": "low",
        "bug": {
            "summary": "创建老化任务 channels 传布尔 true 被接受为 1（201），业务层的布尔拒绝守卫经 HTTP 路径永不生效",
            "root_cause": "AgingJobPayload.channels 为普通 int 字段，pydantic v2 lax 模式在请求校验阶段把 bool 强转为 int（True→1）；"
                          "到达 AgingManager.create_job 时已是 int，isinstance(channels, bool) 守卫成为死代码。"
                          "duration_minutes/max_cycles/fail_limit 等 int 字段同样接受 true→1。",
            "location": "src/testsystem/app.py:470; src/testsystem/aging.py:865",
            "reproduce": "POST /api/aging/jobs {\"name\":\"x\",\"script_id\":<有效流程>,\"channels\":true} → 201 且建 1 个通道（期望 422 拒绝布尔）",
            "severity": "low",
            "suggestion": "channels 改用 StrictInt（或加 BeforeValidator 显式拒绝 bool），使接口行为与业务层守卫一致；或在 API 文档明确布尔/整值浮点会被接受。",
        },
    },
    {
        "match": "PASS 轮次详情接口可用",
        "severity": "low",
        "bug": {
            "summary": "PASS 轮次详情接口返回 steps=null，与 docs/API.md“通过 / 失败 / 停止的轮次都带明细”的描述不符（文档缺陷）",
            "root_cause": "轮次落库时仅对非 PASS 轮写 steps_json（有意的存储优化：PASS 轮只存监控数值，防止几十万行明细撑大数据库）。"
                          "README:93 与 USER_MANUAL:375 均写明“失败轮次可看明细/通过轮只存数值”，与代码一致；仅 docs/API.md:287 描述过时。",
            "location": "src/testsystem/aging.py:499; docs/API.md:287",
            "reproduce": "跑一个 PASS 轮 → GET /api/aging/jobs/{id}/cycles/{cycle_id} → steps: null（API.md 声称带明细）",
            "severity": "low",
            "suggestion": "修订 docs/API.md:287 为“失败/停止的轮次带测试项明细；PASS 轮次仅含监控变量数值（steps 为 null）”，与实现和其余文档对齐。",
        },
    },
    {
        "match": "export 任务不存在",
        "severity": "medium",
        "bug": {
            "summary": "GET /api/aging/jobs/{job_id}/export 对不存在的任务返回 200+空 body，而非文档承诺的 404",
            "root_cause": "路由直接返回 StreamingResponse(aging_manager.iter_csv(...))；iter_csv 是生成器，任务存在性校验 _job_row（抛 AgingError 404）"
                          "延迟到首次迭代才执行，此时 Starlette 已发出 200 响应头。@_aging_errors 装饰器只能捕获路由函数执行期的异常，"
                          "捕不到流式迭代期的异常：客户端收到 200+空内容，服务端日志留下未处理的 AgingError 堆栈。"
                          "任何在生成器内才触发的校验错误都会退化为 200 空响应。",
            "location": "src/testsystem/app.py:3269-3273; src/testsystem/aging.py:1381",
            "reproduce": "GET /api/aging/jobs/aging-nope/export → HTTP 200、body 为空（期望 404“老化任务不存在”）；服务端日志可见 AgingError 堆栈",
            "severity": "medium",
            "suggestion": "在返回 StreamingResponse 之前同步完成任务存在性校验（如路由里先调 aging_manager._job_row(job_id)，或把 iter_csv 拆成“先校验、后生成器”两段），"
                          "确保 404/422 在响应头发出前返回。",
        },
    },
]


def main():
    rows = [json.loads(line) for line in PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    annotated = 0
    for row in rows:
        if row["status"] != "FAIL":
            continue
        for item in BUGS:
            if item["match"] in row["title"]:
                row["bug"] = item["bug"]
                row["severity"] = item["severity"]
                annotated += 1
                break
    with open(PATH, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    fails = [r for r in rows if r["status"] == "FAIL"]
    print(f"共 {len(rows)} 条用例，FAIL {len(fails)} 条，已标注根因 {annotated} 条")
    for r in fails:
        print(r["id"], r["title"], "| bug:", "有" if r.get("bug") else "无")


if __name__ == "__main__":
    main()