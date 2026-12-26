// 前后端契约核对：前端调用（fe_scan.json）× 后端 OpenAPI（openapi_{terminal,hub,cloud}.json）。
// 输出 out/contract.json + 控制台摘要。字段级：请求体字段被忽略/被拒、类型不匹配、查询参数被忽略、
// 后端有接口但前端无调用、每个操作前端期望的响应字段（给动态抓取阶段比对）。
// 用法：node blackbox_test/audit_20261226/scripts/contract_check.mjs
import fs from 'node:fs';

const REPO = 'D:/PythonPro/PythonPro-test';
const SRC = REPO + '/src/testsystem/frontend/src';
const OUT = REPO + '/blackbox_test/audit_20261226/out';
const scan = JSON.parse(fs.readFileSync(OUT + '/fe_scan.json', 'utf8'));
const specs = Object.fromEntries(['terminal', 'hub', 'cloud'].map((r) => [r, JSON.parse(fs.readFileSync(`${OUT}/openapi_${r}.json`, 'utf8'))]));
const METHODS = new Set(['get', 'post', 'put', 'patch', 'delete']);

// ---------- 后端 schema 展开 ----------
function resolveSchema(spec, schema, depth = 0, seen = new Set()) {
  if (!schema || depth > 6) return { kind: 'any', types: [], props: {}, additional: null };
  if (schema.$ref) {
    const name = schema.$ref.split('/').pop();
    if (seen.has(name)) return { kind: 'any', types: [name], props: {}, additional: null, recursive: name };
    return resolveSchema(spec, spec.components.schemas[name], depth + 1, new Set([...seen, name]));
  }
  const union = schema.anyOf || schema.oneOf;
  if (union) {
    const parts = union.map((s) => resolveSchema(spec, s, depth + 1, seen));
    const objects = parts.filter((p) => p.kind === 'object');
    if (objects.length && objects.length === parts.length) {
      // 全是对象：合并属性；只在所有分支都必填才算必填
      const names = new Set(objects.flatMap((o) => Object.keys(o.props)));
      const props = {};
      for (const n of names) {
        const variants = objects.filter((o) => o.props[n]);
        props[n] = { ...variants[0].props[n], required: variants.length === objects.length && variants.every((v) => v.props[n].required) };
      }
      return { kind: 'object', types: parts.flatMap((p) => p.types), props, additional: objects.some((o) => o.additional === false) };
    }
    return { kind: 'union', types: parts.flatMap((p) => p.typeOf || p.types), parts, props: {}, additional: null };
  }
  if (schema.allOf) {
    const parts = schema.allOf.map((s) => resolveSchema(spec, s, depth + 1, seen));
    const props = {};
    for (const p of parts) Object.assign(props, p.props);
    return { kind: 'object', types: parts.flatMap((p) => p.types), props, additional: parts.some((p) => p.additional === false) };
  }
  const required = new Set(schema.required || []);
  if (schema.type === 'object' || schema.properties) {
    const props = {};
    for (const [n, s] of Object.entries(schema.properties || {})) {
      const r = resolveSchema(spec, s, depth + 1, seen);
      props[n] = { type: r.typeOf || r.types.join('|') || 'any', kind: r.kind, required: required.has(n), default: s.default };
    }
    const hasAdditional = schema.additionalProperties && schema.additionalProperties !== true;
    if (hasAdditional && !Object.keys(props).length) {
      const r = resolveSchema(spec, schema.additionalProperties, depth + 1, seen);
      return { kind: 'dict', typeOf: `dict<${r.typeOf || r.types.join('|') || 'any'}>`, types: [], props: {}, additional: null, valueType: r };
    }
    return { kind: Object.keys(props).length ? 'object' : 'dict', typeOf: schema.title || 'object', types: [], props, additional: schema.additionalProperties === false, dictOf: hasAdditional ? resolveSchema(spec, schema.additionalProperties, depth + 1, seen) : null };
  }
  if (schema.type === 'array') {
    const item = resolveSchema(spec, schema.items || {}, depth + 1, seen);
    return { kind: 'array', typeOf: `array<${item.typeOf || item.types.join('|') || 'any'}>`, types: [], props: {}, additional: null, item };
  }
  if (schema.enum) return { kind: 'enum', typeOf: schema.type || 'string', types: [], props: {}, additional: null, enum: schema.enum };
  if (schema.const !== undefined) return { kind: 'const', typeOf: typeof schema.const, types: [], props: {}, additional: null, enum: [schema.const] };
  if (schema.type) {
    const t = Array.isArray(schema.type) ? schema.type.join('|') : schema.type;
    return { kind: t, typeOf: t, types: [], props: {}, additional: null };
  }
  return { kind: 'any', types: [], props: {}, additional: null };
}

const ops = {}; // role -> [{method, path, segs, op, body, params}]
for (const [role, spec] of Object.entries(specs)) {
  ops[role] = [];
  for (const [p, item] of Object.entries(spec.paths)) {
    for (const [m, op] of Object.entries(item)) {
      if (!METHODS.has(m)) continue;
      const bodySchema = op.requestBody?.content?.['application/json']?.schema;
      ops[role].push({
        role, method: m.toUpperCase(), path: p, segs: p.split('/').slice(1), op,
        body: bodySchema ? resolveSchema(spec, bodySchema) : null,
        bodyRaw: bodySchema, hasForm: Boolean(op.requestBody?.content?.['multipart/form-data']),
        params: (op.parameters || []).filter((x) => x.in === 'query').map((x) => ({ name: x.name, required: Boolean(x.required), type: (x.schema?.type || 'any') + (x.schema?.enum ? ` enum[${x.schema.enum.join(',')}]` : '') })),
        security: op.security,
      });
    }
  }
}
function matchOp(role, method, base) {
  const segs = base.split('/').slice(1);
  const out = [];
  for (const o of ops[role]) {
    if (o.method !== method || o.segs.length !== segs.length) continue;
    let ok = true;
    for (let i = 0; i < segs.length; i++) {
      const f = segs[i], b = o.segs[i];
      if (f.startsWith(':p')) continue;
      if (b.startsWith('{') && b.endsWith('}')) continue;
      if (decodeURIComponent(f) !== decodeURIComponent(b)) { ok = false; break; }
    }
    if (ok) out.push(o);
  }
  return out;
}

// ---------- 共享页面在 hub/cloud 下是否可达（import 图） ----------
const importRe = /(?:from\s+|import\s*\(\s*|import\s+)["']([^"']+)["']/g;
const fileSet = new Set([...scan.calls.map((c) => c.file), ...Object.values(scan.types).map((t) => t.file)]);
const allSrc = [];
(function walk(d) {
  for (const e of fs.readdirSync(d, { withFileTypes: true })) {
    const full = d + '/' + e.name;
    if (e.isDirectory()) walk(full);
    else if (/\.(ts|vue)$/.test(e.name)) allSrc.push(full.slice(SRC.length + 1));
  }
})(SRC);
const graph = new Map();
for (const f of allSrc) {
  const raw = fs.readFileSync(SRC + '/' + f, 'utf8');
  const deps = [];
  for (const m of raw.matchAll(importRe)) {
    let t = m[1];
    if (!t.startsWith('.')) continue;
    let abs = (f.includes('/') ? f.slice(0, f.lastIndexOf('/') + 1) : '') + t;
    const parts = [];
    for (const seg of abs.split('/')) { if (seg === '..') parts.pop(); else if (seg !== '.') parts.push(seg); }
    abs = parts.join('/');
    for (const cand of [abs, abs + '.ts', abs + '.vue', abs + '/index.ts']) if (allSrc.includes(cand)) { deps.push(cand); break; }
  }
  graph.set(f, deps);
}
const reach = (roots) => {
  const seen = new Set(), stack = [...roots];
  while (stack.length) { const f = stack.pop(); if (seen.has(f)) continue; seen.add(f); for (const d of graph.get(f) || []) stack.push(d); }
  return seen;
};
const hubReach = reach(allSrc.filter((f) => f.startsWith('hub/')));
const termReach = reach(allSrc.filter((f) => !f.startsWith('hub/')));

// ---------- 类型归一 ----------
const family = (t) => {
  if (!t) return ['any'];
  const s = t.trim();
  if (/^(any|unknown)$/.test(s)) return ['any'];
  return s.split('|').map((x) => x.trim()).filter((x) => x !== 'undefined').map((x) => {
    if (/^(string|""|`)/.test(x) || /^['"]/.test(x)) return 'string';
    if (/^(number|bigint)/.test(x)) return 'number';
    if (/^boolean/.test(x)) return 'boolean';
    if (/\[\]$|^Array<|^ReadonlyArray</.test(x)) return 'array';
    if (/^[{(:]/.test(x) || /^(Record|object|Date|File|Blob|FormData|Map|Set)</.test(x)) return 'object';
    if (x === 'null') return 'null';
    return 'object'; // 命名类型当对象
  });
};
const beFamily = (t) => {
  const s = String(t || 'any');
  if (/^(any|object|dict)/.test(s)) return ['any'];
  const set = new Set();
  for (const part of s.split('|')) {
    const p = part.trim();
    if (/^array</.test(p)) set.add('array');
    else if (p === 'string' || /enum/.test(p) || p === 'date' || p === 'date-time') set.add('string');
    else if (p === 'integer' || p === 'number') set.add('number');
    else if (p === 'boolean') set.add('boolean');
    else if (p === 'null') set.add('null');
    else set.add('object');
  }
  return [...set];
};
const compatible = (feType, beType) => {
  const f = family(feType), b = beFamily(beType);
  if (f.includes('any') || b.includes('any')) return true;
  return f.some((x) => b.includes(x));
};

// ---------- 逐调用核对 ----------
const findings = { route: [], bodyExtra: [], bodyType: [], queryExtra: [], callSummary: [] };
const calledByRole = { terminal: new Map(), hub: new Map(), cloud: new Map() };
const expectResp = { terminal: {}, hub: {}, cloud: {} };
const perOpFeKeys = { terminal: {}, hub: {}, cloud: {} };

for (const c of scan.calls) {
  const inHubFile = c.file.startsWith('hub/');
  const roles = [];
  if (!inHubFile && termReach.has(c.file)) roles.push('terminal');
  if ((inHubFile || hubReach.has(c.file))) roles.push('hub', 'cloud');
  if (!roles.length) roles.push(inHubFile ? 'hub' : 'terminal');
  const method = c.method === 'GET' && c.fn === 'apiBlob' && c.body.kind !== 'none' ? 'POST' : c.method;
  const hits = roles.map((r) => ({ role: r, ops: matchOp(r, method, c.base) }));
  if (hits.some((h) => !h.ops.length)) {
    // 在该角色下匹配不到：看看是不是整个方法不对，或路径就不存在
    findings.route.push({ file: c.file, line: c.line, method, base: c.base, missingIn: hits.filter((h) => !h.ops.length).map((h) => h.role), alt: hits.flatMap((h) => h.role).filter((r) => matchOp(r, 'GET', c.base).length || matchOp(r, 'POST', c.base).length) });
  }
  for (const { role, ops: matched } of hits) {
    for (const o of matched) {
      const key = `${o.method} ${o.path}`;
      const feKeysAll = [...(c.body.keys || []).map((k) => k.split('=')[0]), ...(c.body.props || []).filter((p) => !p.name.includes('.')).map((p) => p.name)];
      const prev = calledByRole[role].get(key) || [];
      prev.push({ file: c.file, line: c.line });
      calledByRole[role].set(key, prev);
      (perOpFeKeys[role][key] ||= new Set());
      for (const k of feKeysAll) perOpFeKeys[role][key].add(k);
      if (c.resp.typeName || c.resp.props.length) {
        const e = (expectResp[role][key] ||= { typeName: c.resp.typeName, props: new Set(), files: new Set() });
        if (!e.typeName && c.resp.typeName) e.typeName = c.resp.typeName;
        for (const p of c.resp.props) e.props.add(p.name);
        e.files.add(c.file + ':' + c.line);
      }
      if (!o.body && c.body.kind === 'none') continue;
      if (c.body.kind === 'none' && !o.body) continue;
      if (!o.body) {
        if (c.body.kind !== 'none' && c.body.kind !== 'expression') findings.bodyExtra.push({ role, file: c.file, line: c.line, op: key, feKeys: feKeysAll, note: '后端该接口没有 JSON 请求体' });
        continue;
      }
      const beProps = o.body.props || {};
      const feTyped = (c.body.props || []).filter((p) => !p.name.includes('.'));
      const literalKeys = (c.body.keys || []).map((k) => k.split('=')[0]);
      // 字面量对象：按 key 比；变量：按类型字段比
      const checkKeys = c.body.kind === 'object' ? literalKeys : feTyped.map((p) => p.name);
      const extra = checkKeys.filter((k) => !(k in beProps) && !/^undefined$/.test(k) && !['size', 'type', 'arrayBuffer', 'bytes', 'slice', 'stream', 'text', 'lastModified', 'name', 'webkitRelativePath'].includes(k));
      if (extra.length && c.body.kind !== 'expression') {
        findings.bodyExtra.push({ role, file: c.file, line: c.line, op: key, kind: c.body.kind, feKeys: extra, beProps: Object.keys(beProps), forbidden: Boolean(o.body.additional), hasForm: o.hasForm });
      }
      if (c.body.kind !== 'expression') {
        for (const p of feTyped) {
          if (p.name.includes('.')) continue;
          const be = beProps[p.name];
          if (!be) continue;
          if (!compatible(p.type, be.type)) findings.bodyType.push({ role, file: c.file, line: c.line, op: key, field: p.name, feType: p.type, beType: be.type });
        }
      }
      findings.callSummary.push({ role, file: c.file, line: c.line, op: key, method: c.method, base: c.base, bodyKind: c.body.kind, feKeys: checkKeys, beProps: Object.keys(beProps), beRequired: Object.entries(beProps).filter(([, v]) => v.required).map(([k]) => k) });
    }
  }
}

// 查询参数
for (const c of scan.calls) {
  if (!c.query.keys.length || c.query.dynamic) continue;
  const roles = c.file.startsWith('hub/') ? ['hub', 'cloud'] : ['terminal', 'hub', 'cloud'];
  for (const role of roles) {
    const matched = matchOp(role, c.method === 'GET' && c.fn === 'apiBlob' && c.body.kind !== 'none' ? 'POST' : c.method, c.base);
    for (const o of matched) {
      const names = new Set(o.params.map((p) => p.name));
      const extra = c.query.keys.filter((k) => !names.has(k) && !k.startsWith('*'));
      if (extra.length) findings.queryExtra.push({ role, file: c.file, line: c.line, op: `${o.method} ${o.path}`, feQuery: extra, beParams: o.params.map((p) => p.name) });
    }
  }
}

// ---------- 反向：后端操作无前端调用 / 后端请求字段前端从不发 / 后端查询参数前端从不用 ----------
const unusedOps = {};
const beOnlyFields = {};
const beOnlyQuery = {};
for (const role of ['terminal', 'hub', 'cloud']) {
  unusedOps[role] = ops[role].filter((o) => !calledByRole[role].has(`${o.method} ${o.path}`)).map((o) => `${o.method} ${o.path}`);
  beOnlyFields[role] = [];
  beOnlyQuery[role] = [];
  for (const o of ops[role]) {
    const key = `${o.method} ${o.path}`;
    const fe = perOpFeKeys[role][key];
    if (!fe) continue;
    if (o.body && o.body.props) {
      const miss = Object.entries(o.body.props).filter(([k]) => !fe.has(k)).map(([k, v]) => `${k}${v.required ? '*' : ''}:${v.type}`);
      if (miss.length) beOnlyFields[role].push({ op: key, fields: miss, calls: calledByRole[role].get(key).map((x) => x.file + ':' + x.line) });
    }
    const missQ = o.params.filter((p) => !p.required && !c_hasQuery(calledByRole[role].get(key), scan, p.name));
    if (missQ.length) beOnlyQuery[role].push({ op: key, params: missQ.map((p) => `${p.name}:${p.type}`) });
  }
}
function c_hasQuery(callSites, scanAll, name) {
  for (const cs of callSites || []) {
    const c = scanAll.calls.find((x) => x.file === cs.file && x.line === cs.line);
    if (c && c.query.keys.includes(name)) return true;
  }
  return false;
}

const expectRespOut = {};
for (const role of Object.keys(expectResp)) {
  expectRespOut[role] = Object.fromEntries(Object.entries(expectResp[role]).map(([k, v]) => [k, { typeName: v.typeName, props: [...v.props].sort(), files: [...v.files] }]));
}
fs.writeFileSync(OUT + '/contract.json', JSON.stringify({ findings, unusedOps, beOnlyFields, beOnlyQuery, expectResp: expectRespOut, calledByRole: Object.fromEntries(Object.entries(calledByRole).map(([r, m]) => [r, Object.fromEntries([...m.entries()].map(([k, v]) => [k, v.map((x) => x.file + ':' + x.line)]))])) }, null, 1));

console.log('== 路由/方法对不上:', findings.route.length);
for (const r of findings.route) console.log(`  [${r.missingIn.join(',')}] ${r.file}:${r.line}  ${r.method} ${r.base}`);
console.log('\n== 前端多发的请求字段（后端模型没有）:', findings.bodyExtra.length);
for (const r of findings.bodyExtra) console.log(`  [${r.role}] ${r.file}:${r.line}  ${r.op}  fe=${JSON.stringify(r.feKeys)}${r.forbidden ? '  ← 后端 additionalProperties=false，会 422' : ''}`);
console.log('\n== 请求字段类型不匹配:', findings.bodyType.length);
for (const r of findings.bodyType) console.log(`  [${r.role}] ${r.file}:${r.line}  ${r.op}.${r.field}  fe=${r.feType}  be=${r.beType}`);
console.log('\n== 前端多发的查询参数（后端未声明，被忽略）:', findings.queryExtra.length);
for (const r of findings.queryExtra) console.log(`  [${r.role}] ${r.file}:${r.line}  ${r.op}  fe=${JSON.stringify(r.feQuery)}  be=${JSON.stringify(r.beParams)}`);
console.log('\n== 后端可选请求字段，前端从未发送:');
for (const role of Object.keys(beOnlyFields)) for (const r of beOnlyFields[role]) console.log(`  [${role}] ${r.op}  缺 ${r.fields.join(', ')}   ← ${r.calls.join(', ')}`);
console.log('\n== 后端可选查询参数，前端从未使用:');
for (const role of Object.keys(beOnlyQuery)) for (const r of beOnlyQuery[role]) console.log(`  [${role}] ${r.op}  ${r.params.join(', ')}`);
console.log('\n== 后端有、前端无调用的操作:');
for (const role of Object.keys(unusedOps)) { console.log(`  [${role}] ${unusedOps[role].length}`); for (const x of unusedOps[role]) console.log('     ', x); }
