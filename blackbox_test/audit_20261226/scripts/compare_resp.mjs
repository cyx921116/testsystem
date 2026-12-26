// 真实响应（captures.json）× 前端期望（fe_scan.json 的响应类型 + usage 里的实际读取）。
// 输出：前端读取了、类型里声明了，但后端真实响应里从不出现的字段。
// 用法：node blackbox_test/audit_20261226/scripts/compare_resp.mjs
import fs from 'node:fs';

const OUT = 'D:/PythonPro/PythonPro-test/blackbox_test/audit_20261226/out';
const scan = JSON.parse(fs.readFileSync(OUT + '/fe_scan.json', 'utf8'));
const contract = JSON.parse(fs.readFileSync(OUT + '/contract.json', 'utf8'));
const cap = JSON.parse(fs.readFileSync(OUT + '/captures.json', 'utf8'));
const methods = new Set(['GET', 'POST', 'PUT', 'PATCH', 'DELETE']);

const normalize = (p) => p.replace(/\[\]$/, '');
function matchCalls(role, opKey) {
  // 该角色下、命中该操作的调用（沿用 contract_check 的归属：hub/ 目录 → hub+cloud；共享 → 三者）
  const [method, path] = opKey.split(' ');
  const segs = path.split('/').slice(1);
  const out = [];
  for (const c of scan.calls) {
    if (c.method !== method) continue;
    if (c.file.startsWith('hub/') && role === 'terminal') continue;
    const csegs = c.base.split('/').slice(1);
    if (csegs.length !== segs.length) continue;
    let ok = true;
    for (let i = 0; i < segs.length; i++) {
      const b = segs[i], f = csegs[i];
      if (b.startsWith('{') || f.startsWith(':p')) continue;
      if (decodeURIComponent(f) !== decodeURIComponent(b)) { ok = false; break; }
    }
    if (ok) out.push(c);
  }
  return out;
}

const findings = [];
const checked = [];
for (const role of ['terminal', 'hub', 'cloud']) {
  const ops = contract.expectResp[role] || {};
  for (const [opKey, exp] of Object.entries(ops)) {
    const rows = (cap[role][opKey] || []).filter((r) => r.status === 200 && r.paths);
    if (!rows.length) continue;
    const best = rows.reduce((a, b) => (b.size > a.size ? b : a));
    // 所有实例的响应路径取并集：某个实例数据为空不代表字段不存在
    const paths = new Set();
    for (const r of rows) for (const p of r.paths) paths.add(normalize(p));
    const present = (n) => paths.has(n) || [...paths].some((x) => x.startsWith(n + '.'));
    const calls = matchCalls(role, opKey);
    // 汇总这些调用的响应字段（含 of / optional）
    const props = new Map();
    for (const c of calls) for (const p of c.resp.props) props.set(p.name, p);
    const missing = [];
    for (const [name, p] of props) {
      const n = normalize(name);
      if (present(n)) continue;
      const last = n.split('.').pop();
      const owner = p.of || exp.typeName;
      const accessed = owner && scan.usage[owner] && scan.usage[owner].props[last];
      const maybeUndefined = p.optional || /\| undefined|\| null|undefined/.test(String(p.type));
      // 父级集合在所有实例里都是空集合时，无法判断其元素字段
      const arrPrefix = n.split('.').slice(0, -1).join('.');
      const collectionEmpty = Boolean(arrPrefix) && paths.has(arrPrefix) && ![...paths].some((x) => x.startsWith(arrPrefix + '.'));
      missing.push({ prop: n, optional: p.optional, maybeUndefined, accessed: Boolean(accessed), of: p.of, collectionEmpty, sample: p.type });
    }
    const hard = missing.filter((m) => m.accessed && !m.maybeUndefined && !m.collectionEmpty);
    const soft = missing.filter((m) => !m.accessed && !m.maybeUndefined && !m.collectionEmpty);
    const maybe = missing.filter((m) => m.accessed && m.maybeUndefined && !m.collectionEmpty);
    checked.push({ role, opKey, size: best.size, instance: best.instance, props: props.size, missing: missing.length, hard: hard.length, soft: soft.length, maybe: maybe.length });
    if (hard.length || soft.length) findings.push({ role, opKey, instance: best.instance, size: best.size, typeName: exp.typeName, files: exp.files, hard, soft, maybe });
  }
}
fs.writeFileSync(OUT + '/resp_compare.json', JSON.stringify({ checked, findings }, null, 1));
console.log('ops compared', checked.length, '| ops with findings', findings.length);
for (const f of findings) {
  console.log(`\n[${f.role}] ${f.opKey}  (${f.instance}, ${f.size} bytes, 类型 ${f.typeName || '内联'})  ← ${f.files.slice(0, 3).join(', ')}`);
  for (const m of f.hard) console.log(`   ★必填+读取了但没返回: ${m.prop}  (${m.sample})${m.of ? ' of ' + m.of : ''}`);
  for (const m of f.soft.slice(0, 6)) console.log(`   ·必填但没返回(未读取): ${m.prop}  (${m.sample})${m.of ? ' of ' + m.of : ''}`);
  for (const m of f.maybe.slice(0, 8)) console.log(`   ○可选+读取了,样本里没出现: ${m.prop}  (${m.sample})`);
}
