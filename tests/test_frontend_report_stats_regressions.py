"""前端报告与统计回归：Node 26 直接 import `.ts` 实测纯逻辑与组件接线，不依赖浏览器或构建产物。"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src" / "testsystem" / "frontend" / "src"


def _run_node(script: str, env_extra: dict[str, str] | None = None) -> None:
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, f"Node 回归脚本失败：\n{proc.stdout}\n{proc.stderr}"


def _url(*parts: str) -> str:
    return (SRC_DIR.joinpath(*parts)).resolve().as_uri()


def test_extract_item_charts_filters_malformed_entries() -> None:
    url = _url("lib", "itemCharts.ts")
    script = f"""
import {{ extractItemCharts, isResolvedChart }} from {json.dumps(url)};
const assert = (cond, msg) => {{ if (!cond) {{ console.error('ASSERT FAILED:', msg); process.exit(1); }} }};

const goodChart = {{
  title: 'X 误差曲线', y_unit: 'mm', x_labels: ['0', '10', '20'], auto_open: true,
  series: [
    {{ name: '补偿前', color: '#f00', points: [0.1, null, -0.2] }},
    {{ name: '补偿后', points: [0.01, 0.02] }},
    'broken-series', null, 42,
    {{ name: 123, points: [1] }},
    {{ name: '非数组', points: 'not-array' }},
    {{ name: '含字符串点', points: [1, 'oops', 2, null] }},
  ],
  ref_lines: [
    {{ value: 0.05, label: '上限', color: '#0f0' }},
    {{ value: '0.05', label: '字符串阈值' }},
    {{ value: -0.05 }},
    {{ value: Infinity, label: '无穷' }},
    'bad-ref', null,
  ],
}};
const malformedRefOnly = JSON.stringify({{
  title: '参考线非数组', x_labels: [], series: [{{ name: 'a', points: [1] }}], ref_lines: 'bad',
}});
const overflowRawJson = '{{"title":"溢出点","x_labels":["0","1"],"series":[{{"name":"s","points":[1,1e999,2]}}]}}';
const cases = [
  JSON.stringify(goodChart),
  overflowRawJson,
  malformedRefOnly,
  JSON.stringify({{ title: 'series为空', x_labels: [], series: [] }}),
  JSON.stringify({{ title: 'series全是坏项', x_labels: [], series: ['x', null, {{ name: 1, points: [1] }}] }}),
  JSON.stringify({{ title: 123, x_labels: [], series: [{{ name: 'a', points: [1] }}] }}),
  JSON.stringify({{ x_labels: [], series: [{{ name: 'a', points: [1] }}] }}),
  JSON.stringify({{ title: 'x_labels非数组', x_labels: '0,1', series: [{{ name: 'a', points: [1] }}] }}),
  JSON.stringify('字符串不是曲线'),
  '{{bad json',
];
const prints = cases.map((value) => ({{ label: '__item_chart__', value }}));
prints.push({{ label: '普通打印', value: '忽略' }});
prints.push(null);
const charts = extractItemCharts({{ prints }});
assert(Array.isArray(charts), 'extractItemCharts returns array');
assert(extractItemCharts(null).length === 0 && extractItemCharts({{}}).length === 0, 'null/empty item safe');

const byTitle = new Map(charts.map((c) => [c.title, c]));
assert(byTitle.size === 3, 'only valid charts survive, got: ' + [...byTitle.keys()].join(','));
assert(!byTitle.has('series为空') && !byTitle.has('series全是坏项') && !byTitle.has('x_labels非数组'), 'invalid charts dropped');

const overflowChart = byTitle.get('溢出点');
assert(overflowChart.series[0].points.join(',') === '1,2', '1e999 -> Infinity filtered out of parsed points: ' + overflowChart.series[0].points);

const x = byTitle.get('X 误差曲线');
assert(isResolvedChart(x), 'normalized chart passes strict isResolvedChart');
assert(x.series.length === 3, 'invalid series dropped, remaining names: ' + x.series.map((s) => s.name).join(','));
assert(x.series.every((s) => typeof s.name === 'string' && Array.isArray(s.points)), 'every series well-formed');
assert(x.series[1].points.length === 2 && !x.series[1].points.some((p) => p !== null && !Number.isFinite(p)), 'finite points kept');
assert(x.series[2].points.join(',') === '1,2,', 'string points filtered and null kept: ' + JSON.stringify(x.series[2].points));
assert(x.ref_lines.length === 1 && x.ref_lines[0].value === 0.05 && x.ref_lines[0].label === '上限', 'invalid ref_lines filtered');
assert(x.series[1].color && x.ref_lines[0].color, 'missing colors normalized');

const onlyBad = {{ title: 'only-bad', x_labels: [0], series: [{{ name: 'a', points: [1, 'bad'] }}] }};
const onlyBadOut = extractItemCharts({{ prints: [{{ label: '__item_chart__', value: JSON.stringify(onlyBad) }}] }});
assert(onlyBadOut.length === 1 && onlyBadOut[0].series[0].points.every((p) => p === null || Number.isFinite(p)), 'bad points normalized out');
console.log(JSON.stringify({{ ok: true, charts: charts.length }}));
"""
    _run_node(script)


def test_chart_domain_200k_points_and_sampling_no_range_error() -> None:
    url = _url("lib", "itemCharts.ts")
    comp_path = (SRC_DIR / "components" / "GenericLineChart.vue").read_text(encoding="utf-8")
    assert "chartDomain(" in comp_path and "sampleIndices(" in comp_path
    script = f"""
import {{ chartDomain, sampleIndices }} from {json.dumps(url)};
const assert = (cond, msg) => {{ if (!cond) {{ console.error('ASSERT FAILED:', msg); process.exit(1); }} }};

const N = 200000;
const bigPoints = new Array(N);
for (let i = 0; i < N; i += 1) bigPoints[i] = Math.sin(i / 100) * 50;
bigPoints[12345] = -80.5;
bigPoints[67890] = 123.25;
bigPoints[5] = null;
bigPoints[6] = Infinity;
const domain = chartDomain([{{ points: bigPoints }}], [{{ value: -90 }}, {{ value: Infinity }}, {{ value: 'bad' }}]);
assert(Number.isFinite(domain.min) && Number.isFinite(domain.max), 'domain finite');
assert(domain.min < -90 && domain.max > 123.25, 'domain covers extrema and ref lines: ' + JSON.stringify(domain));
assert(Math.abs(domain.min - (-90 - (123.25 + 90) * 0.12)) < 1e-9, 'domain pad formula preserved');

const allZero = chartDomain([{{ points: [0, 0] }}]);
assert(allZero.min === -1 && allZero.max === 1, 'zero-only domain falls back to [-1, 1]');
const emptyDomain = chartDomain([]);
assert(emptyDomain.min === -1 && emptyDomain.max === 1, 'empty domain falls back');

const idx = sampleIndices(bigPoints, 1200);
assert(idx.length <= 1205 && idx.length > 1000, 'sampled size bounded: ' + idx.length);
assert(idx[0] === 0 && idx[idx.length - 1] === N - 1, 'first and last indices kept');
assert(idx.includes(12345) && idx.includes(67890), 'min and max extrema indices kept');
for (let i = 1; i < idx.length; i += 1) assert(idx[i] > idx[i - 1], 'indices strictly increasing');
console.log(JSON.stringify({{ ok: true, domain, sampled: idx.length }}));
"""
    _run_node(script)


def test_report_item_view_mixed_range_and_1e999() -> None:
    url = _url("lib", "reportItemView.ts")
    script = f"""
import {{ groupItemAssertions, isNumericValue }} from {json.dumps(url)};
const assert = (cond, msg) => {{ if (!cond) {{ console.error('ASSERT FAILED:', msg); process.exit(1); }} }};

assert(isNumericValue('1e999') === false, '"1e999" is Infinity and must not be numeric');
assert(isNumericValue(' -1e-3 ') === true && isNumericValue(2.5) === true && isNumericValue(Infinity) === false, 'finite numbers ok');
assert(isNumericValue('abc') === false && isNumericValue('') === false && isNumericValue('') === false, 'non numeric rejected');

const assertions = [
  {{ label: '混合', operator: 'lte', expected: 5, actual: 1, passed: true }},
  {{ label: '混合', operator: 'lte', expected: 5, actual: 3, passed: false }},
  {{ label: '混合', operator: 'lte', expected: 5, actual: 'OK文本', passed: true }},
  {{ label: '混合', operator: 'lte', expected: 5, actual: '重测', passed: true }},
  {{ label: '纯非数值', operator: 'equals', expected: 'A', actual: 'A', passed: true }},
  {{ label: '纯非数值', operator: 'equals', expected: 'A', actual: 'B', passed: false }},
  {{ label: '溢出', operator: 'lte', expected: 5, actual: '1e999', passed: false }},
];
const rows = groupItemAssertions(assertions);
const mixed = rows.find((r) => r.label === '混合');
assert(mixed.actualRange === '1 ~ 3（另含非数值：OK文本 / 重测）', 'mixed actualRange exact format: ' + mixed.actualRange);
const pureOther = rows.find((r) => r.label === '纯非数值');
assert(pureOther.actualRange === 'A / B', 'pure non-numeric join preserved: ' + pureOther.actualRange);
const overflow = rows.find((r) => r.label === '溢出');
assert(!overflow.actualRange.includes('Infinity'), '1e999 must not render Infinity: ' + overflow.actualRange);

const big = [];
for (let i = 0; i < 50000; i += 1) big.push({{ label: '大组', operator: 'lte', expected: 1, actual: i - 25000, passed: true }});
const bigRows = groupItemAssertions(big);
assert(bigRows[0].actualRange === '-25000 ~ 24999', 'large nums min/max loop correct: ' + bigRows[0].actualRange);
console.log(JSON.stringify({{ ok: true }}));
"""
    _run_node(script)


def test_aging_limits_explicit_operators_and_component_wiring() -> None:
    page_src = (SRC_DIR / "hub" / "pages" / "AgingStatsPage.vue").read_text(encoding="utf-8")
    assert 'from "../../lib/agingLimits"' in page_src and "limitsOf(" in page_src
    url = _url("lib", "agingLimits.ts")
    script = f"""
import {{ limitsOf }} from {json.dumps(url)};
const assert = (cond, msg) => {{ if (!cond) {{ console.error('ASSERT FAILED:', msg); process.exit(1); }} }};
const metric = {{
  limits: [
    {{ operator: 'lte', value: 10 }},
    {{ operator: 'lt', value: 9 }},
    {{ operator: '<=', value: 8 }},
    {{ operator: '<', value: 7 }},
    {{ operator: 'gte', value: 1 }},
    {{ operator: 'gt', value: 2 }},
    {{ operator: '>=', value: 3 }},
    {{ operator: '>', value: 4 }},
    {{ operator: '<>', value: 999 }},
    {{ operator: '==', value: 999 }},
    {{ operator: 'between', value: 0 }},
    {{ operator: '', value: 0 }},
    {{ operator: 'lte', value: Infinity }},
  ],
}};
const got = limitsOf(metric);
assert(got.usl === 7 && got.lsl === 4, 'explicit operators min usl / max lsl, unknown ignored: ' + JSON.stringify(got));
assert(JSON.stringify(limitsOf({{ limits: [] }})) === '{{"lsl":null,"usl":null}}', 'empty limits null pair');
assert(limitsOf({{ limits: [{{ operator: '<=', value: -3 }}, {{ operator: '<', value: 5 }}] }}).usl === -3, 'negative min usl');
console.log(JSON.stringify({{ ok: true }}));
"""
    _run_node(script)


def test_download_blob_delayed_revoke_and_local_file_timestamp() -> None:
    url = _url("lib", "format.ts")
    script = """
import { downloadBlob, fileTimestamp } from "FORMAT_URL";
const assert = (cond, msg) => { if (!cond) { console.error('ASSERT FAILED:', msg); process.exit(1); } };

const created = [];
const revoked = [];
const timers = [];
const clicks = [];
const appended = [];
const removed = [];

globalThis.document = {
  createElement(tag) {
    assert(tag === 'a', 'creates anchor');
    return {
      href: '', download: '', style: {},
      click() { clicks.push(this.href); },
      remove() { removed.push(this.href); },
    };
  },
  body: {
    appendChild(el) { appended.push(el); assert(el.style.display === 'none', 'anchor hidden'); },
  },
};
globalThis.URL = {
  createObjectURL(blob) { const u = 'blob:mock-' + created.length; created.push({ u, blob }); return u; },
  revokeObjectURL(u) { revoked.push(u); },
};
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
try {
  const blob = new Blob(['hello']);
  downloadBlob('demo.xlsx', blob);
  assert(created.length === 1 && created[0].u === 'blob:mock-0', 'object url created once');
  assert(appended.length === 1 && appended[0].download === 'demo.xlsx', 'link appended with filename');
  assert(clicks.length === 1 && clicks[0] === 'blob:mock-0', 'link clicked');
  assert(removed.length === 1, 'link removed from DOM');
  assert(revoked.length === 0, 'URL not revoked synchronously after click');
  assert(timers.length === 1 && timers[0].ms === 10000, 'revoke scheduled with 10s delay');
  timers[0].fn();
  assert(revoked.length === 1 && revoked[0] === 'blob:mock-0', 'URL revoked by delayed timer callback');
} finally {
  globalThis.setTimeout = realSetTimeout;
}

const RealDate = globalThis.Date;
const fixedMs = RealDate.UTC(2026, 11, 31, 16, 30, 45); // 2027-01-01 00:30:45 at UTC+8
globalThis.Date = class extends RealDate {
  constructor(...args) { if (args.length === 0) super(fixedMs); else super(...args); }
  static UTC(...args) { return RealDate.UTC(...args); }
};
try {
  const ts = fileTimestamp();
  assert(ts === '2027-01-01-00-30-45', 'local timezone timestamp across UTC midnight: ' + ts);
} finally {
  globalThis.Date = RealDate;
}
console.log(JSON.stringify({ ok: true }));
""".replace("FORMAT_URL", url)
    _run_node(script, env_extra={"TZ": "Asia/Shanghai"})


def test_redirect_guard_rejects_open_redirects_and_wired_in_router() -> None:
    router_src = (SRC_DIR / "hub" / "router.ts").read_text(encoding="utf-8")
    assert "resolveSafeLanding(" in router_src
    assert 'return { path: "/login", query: { redirect: to.fullPath } }' in router_src
    url = _url("lib", "redirectGuard.ts")
    script = f"""
import {{ resolveSafeLanding }} from {json.dumps(url)};
const assert = (cond, msg) => {{ if (!cond) {{ console.error('ASSERT FAILED:', msg); process.exit(1); }} }};

const allowed = new Set(['/', '/reports', '/trace', '/stats/items']);
const fakeResolve = (target) => ({{ path: new URL(target, 'http://hub.local').pathname }});
const check = (from, fallback = '/') => resolveSafeLanding(from, {{
  resolve: fakeResolve,
  isAllowedPath: (p) => allowed.has(p),
  fallback,
}});

assert(check('/reports?sn=SN123&product_model=A1') === '/reports?sn=SN123&product_model=A1', 'valid internal path with query kept');
assert(check('https://evil.com/phish', '/dashboard') === '/dashboard', 'absolute external URL rejected');
assert(check('//evil.com/phish', '/dashboard') === '/dashboard', 'protocol-relative URL rejected');
assert(check('/\\\\evil.com', '/dashboard') === '/dashboard', 'backslash URL rejected');
assert(check('javascript:alert(1)', '/dashboard') === '/dashboard', 'javascript scheme rejected');
assert(check('/login', '/dashboard') === '/dashboard', 'login page not in nav whitelist falls back');
assert(check('/unknown-page', '/dashboard') === '/dashboard', 'unknown route falls back');
assert(check('', '/dashboard') === '/dashboard', 'empty redirect falls back');
assert(check('/reports/1/sub', '/dashboard') === '/dashboard', 'non-whitelisted subpath falls back');
console.log(JSON.stringify({{ ok: true }}));
"""
    _run_node(script)
