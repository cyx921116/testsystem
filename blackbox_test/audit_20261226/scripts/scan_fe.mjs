// 前端 API 用法扫描（TypeScript 编译器 API + 类型检查）。
// 输出 out/fe_scan.json：每个 api()/apiBlob()/fetch() 调用的 方法/路径/查询键/请求体类型与字段/响应类型/所在条件分支，
// 以及全部命名 TS 类型的字段表、每个类型在代码（脚本 + 模板）里被实际读取的字段。
// 用法：node blackbox_test/audit_20261226/scripts/scan_fe.mjs
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const REPO = 'D:/PythonPro/PythonPro-test';
const SRC = REPO + '/src/testsystem/frontend/src';
const OUT = REPO + '/blackbox_test/audit_20261226/out';
const ts = (await import(pathToFileURL(REPO + '/node_modules/typescript/lib/typescript.js').href)).default;
const require = createRequire(REPO + '/package.json');
const { parse: parseSfc } = require('@vue/compiler-sfc');

const norm = (f) => path.resolve(f).replace(/\\/g, '/').toLowerCase();
const relOf = (f) => path.relative(SRC, f).replace(/\\/g, '/');

function walk(dir, out = []) {
  for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, ent.name);
    if (ent.isDirectory()) walk(full, out);
    else out.push(full);
  }
  return out;
}
const allFiles = walk(SRC);
const vueFiles = allFiles.filter((f) => f.endsWith('.vue'));
const tsFiles = allFiles.filter((f) => /\.ts$/.test(f));

// .vue → 虚拟 .vue.ts（只取 script 块；import './X.vue' 会被 TS 解析到 'X.vue.ts'，因此组件 props 也有类型）
const virtual = new Map();
for (const f of vueFiles) {
  const raw = fs.readFileSync(f, 'utf8');
  const { descriptor } = parseSfc(raw, { filename: f });
  const block = descriptor.scriptSetup || descriptor.script;
  if (!block) continue;
  virtual.set(norm(f + '.ts'), {
    content: block.content, lineOffset: block.loc.start.line - 1, real: f,
    template: descriptor.template ? descriptor.template.content : '',
  });
}

const config = ts.readConfigFile(REPO + '/tsconfig.json', ts.sys.readFile);
const parsed = ts.parseJsonConfigFileContent(config.config, ts.sys, REPO);
const options = { ...parsed.options, noEmit: true, skipLibCheck: true, noUnusedLocals: false, noUnusedParameters: false };
const host = ts.createCompilerHost(options, true);
const origGetSourceFile = host.getSourceFile.bind(host);
const origReadFile = host.readFile.bind(host);
const origFileExists = host.fileExists.bind(host);
host.getSourceFile = (fileName, lv, onError, shouldCreate) => {
  const v = virtual.get(norm(fileName));
  if (v) return ts.createSourceFile(fileName, v.content, lv, true);
  return origGetSourceFile(fileName, lv, onError, shouldCreate);
};
host.readFile = (fileName) => {
  const v = virtual.get(norm(fileName));
  return v ? v.content : origReadFile(fileName);
};
host.fileExists = (fileName) => virtual.has(norm(fileName)) || origFileExists(fileName);
host.writeFile = () => {};
const program = ts.createProgram({ rootNames: [...parsed.fileNames, ...[...virtual.keys()]], options, host });
const checker = program.getTypeChecker();

const srcFiles = program.getSourceFiles().filter((sf) => norm(sf.fileName).startsWith(norm(SRC)));
const lineOffset = (sf) => virtual.get(norm(sf.fileName))?.lineOffset || 0;
const where = (node) => {
  const sf = node.getSourceFile();
  const { line } = sf.getLineAndCharacterOfPosition(node.getStart(sf));
  return { file: relOf(virtual.get(norm(sf.fileName))?.real || sf.fileName), line: line + 1 + lineOffset(sf) };
};

const BUILTIN = new Set(['Array', 'ReadonlyArray', 'Promise', 'Object', 'Function', 'Date', 'File', 'Blob', 'FormData', 'Map', 'Set', 'WeakMap', 'RegExp', 'Error', 'HTMLElement', 'Event']);
const TF = ts.TypeFormatFlags.NoTruncation | ts.TypeFormatFlags.UseStructuralFallback;
const typeText = (t, at) => checker.typeToString(t, at, TF).replace(/\s+/g, ' ');
const unwrapAll = (e) => {
  while (e && (ts.isParenthesizedExpression(e) || ts.isAsExpression(e) || ts.isNonNullExpression(e) || ts.isSatisfiesExpression?.(e))) e = e.expression;
  return e;
};

function constituents(type) {
  let t = type;
  if (t.isUnion()) {
    const non = t.types.filter((x) => !(x.flags & (ts.TypeFlags.Null | ts.TypeFlags.Undefined)));
    if (non.length === 1) t = non[0];
  }
  if (t.flags & (ts.TypeFlags.Null | ts.TypeFlags.Undefined)) return [];
  if (t.isUnion()) return t.types.flatMap(constituents);
  return [t];
}
function namedOf(type) {
  const sym = type.symbol || type.aliasSymbol;
  if (!sym || !sym.declarations || !sym.declarations.length) return null;
  const decl = sym.declarations[0];
  if (!(ts.isInterfaceDeclaration(decl) || ts.isTypeAliasDeclaration(decl))) return null;
  if (!norm(decl.getSourceFile().fileName).startsWith(norm(SRC))) return null;
  return { sym, decl, name: sym.name };
}

// 把一个类型展开成 { typeName, props:[{name,type,optional,of}] }（嵌套两层，用 . 连接）
function expand(type, depth = 0, seen = new Set()) {
  const out = { typeName: null, props: [], note: null };
  for (const part of constituents(type)) {
    if (part.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown)) { out.note = 'any'; continue; }
    if (part.flags & ts.TypeFlags.StringLike) { out.note = 'string'; continue; }
    if (part.flags & (ts.TypeFlags.NumberLike | ts.TypeFlags.BooleanLike)) { out.note = 'primitive'; continue; }
    const isRef = part.objectFlags & ts.ObjectFlags.Reference;
    const refName = isRef && part.target ? part.target.symbol?.name : part.symbol?.name;
    if (isRef && (refName === 'Array' || refName === 'ReadonlyArray')) {
      out.typeName = [out.typeName, `[]${typeText(part.typeArguments[0], undefined)}`].filter(Boolean).join('|');
      const sub = expand(part.typeArguments[0], 3, seen);
      for (const sp of sub.props) out.props.push(sp);
      out.element = true;
      continue;
    }
    if (isRef && BUILTIN.has(refName)) { out.typeName = [out.typeName, typeText(part, undefined)].filter(Boolean).join('|'); out.builtin = refName; continue; }
    const named = namedOf(part);
    if (named) out.typeName = [out.typeName, named.name].filter(Boolean).join('|');
    let objType = part;
    if (named) {
      objType = ts.isTypeAliasDeclaration(named.decl) ? checker.getTypeFromTypeNode(named.decl.type) : checker.getDeclaredTypeOfSymbol(named.sym);
    }
    if (objType.isUnion()) {
      for (const x of objType.types) {
        const sub = expand(x, depth, seen);
        out.typeName = [out.typeName, sub.typeName].filter(Boolean).join('|');
        out.props.push(...sub.props);
      }
      continue;
    }
    for (const prop of objType.getProperties()) {
      const decl = prop.valueDeclaration || prop.declarations?.[0];
      let pt;
      try { pt = decl ? checker.getTypeAtLocation(decl) : checker.getAnyType(); } catch { pt = checker.getAnyType(); }
      const optional = Boolean(prop.flags & ts.SymbolFlags.Optional) || Boolean(pt.flags & ts.TypeFlags.Undefined) || Boolean(pt.isUnion() && pt.types.some((x) => x.flags & ts.TypeFlags.Undefined));
      const text = typeText(pt, decl);
      out.props.push({ name: prop.name, type: text.length > 90 ? text.slice(0, 87) + '...' : text, optional, of: named?.name || null });
      if (depth < 2) {
        const innerNamed = namedOf(pt);
        if (innerNamed && !seen.has(innerNamed.name + depth)) {
          seen.add(innerNamed.name + depth);
          const sub = expand(pt, depth + 1, seen);
          for (const sp of sub.props) out.props.push({ ...sp, name: `${prop.name}.${sp.name}` });
        }
      }
    }
  }
  return out;
}

// ---------- 常量折叠取字符串 ----------
const QUERY_HELPER = /^(buildQuery|qs|toQuery|queryString|withQuery|toSearchParams|encodeQuery|scoped|withScopedQuery)$/;
function isQueryExpr(expr) {
  const e = unwrapAll(expr);
  if (ts.isCallExpression(e)) return QUERY_HELPER.test(e.expression.getText()) || /URLSearchParams/.test(e.expression.getText());
  return false;
}
function strOf(expr) {
  if (!expr) return null;
  const e = unwrapAll(expr);
  if (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e)) return e.text;
  if (ts.isTemplateExpression(e)) {
    let s = e.head.text;
    for (const sp of e.templateSpans) {
      const v = strOf(sp.expression);
      s += (v == null ? `\${${sp.expression.getText()}}` : v) + sp.literal.text;
    }
    return s;
  }
  if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken) {
    const l = strOf(e.left);
    if (l == null) return null;
    const r = strOf(e.right);
    return l + (r == null ? `\${${e.right.getText()}}` : r);
  }
  if (ts.isConditionalExpression(e)) { const a = strOf(e.whenTrue), b = strOf(e.whenFalse); return a != null && b != null && a === b ? a : null; }
  if (ts.isIdentifier(e) || ts.isPropertyAccessExpression(e)) {
    const t = checker.getTypeAtLocation(e);
    if (t.isLiteral() && typeof t.value === 'string') return t.value;
  }
  return null;
}
// URL → { text（动态段写成 :p，查询串用 ?__Q__ 占位）, queryExpr, alt }
function urlOf(expr) {
  if (!expr) return null;
  const e = unwrapAll(expr);
  if (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e)) return { text: e.text, queryExpr: null };
  if (ts.isTemplateExpression(e)) {
    let s = e.head.text, qe = null;
    for (const sp of e.templateSpans) {
      if (isQueryExpr(sp.expression)) { qe = unwrapAll(sp.expression); s += '?__Q__'; }
      else { const v = strOf(sp.expression); s += v == null ? ':p' : v; }
      s += sp.literal.text;
    }
    return { text: s, queryExpr: qe };
  }
  if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken) {
    const l = urlOf(e.left);
    if (!l) return null;
    if (isQueryExpr(e.right)) return { text: l.text + '?__Q__', queryExpr: unwrapAll(e.right) };
    const r = urlOf(e.right);
    if (!r) return { text: l.text + ':p', queryExpr: null };
    return { text: l.text + r.text, queryExpr: l.queryExpr || r.queryExpr };
  }
  if (ts.isConditionalExpression(e)) {
    const a = urlOf(e.whenTrue), b = urlOf(e.whenFalse);
    if (a && b) return { text: a.text, queryExpr: a.queryExpr || b.queryExpr, alt: b.text === a.text ? null : b.text };
    return a || b;
  }
  if (ts.isIdentifier(e) || ts.isPropertyAccessExpression(e)) {
    const v = strOf(e);
    if (v != null) return { text: v, queryExpr: null };
  }
  return null;
}
function toPattern(u) {
  let text = u.text.replace(/\$\{[^}]*\}/g, ':p').replace(/^https?:\/\/[^/]+/, '');
  let queryExpr = u.queryExpr, alt = null, inlineQuery = '';
  if (!queryExpr && text.includes('?')) { const i = text.indexOf('?'); inlineQuery = text.slice(i + 1); text = text.slice(0, i); }
  text = '/' + text.replace(/^\/+/, '').replace(/\?__Q__$/, '').replace(/\/$/, '') || '/';
  if (u.alt) alt = '/' + u.alt.replace(/\$\{[^}]*\}/g, ':p').replace(/^https?:\/\/[^/]+/, '').replace(/^\/+/, '').replace(/\?__Q__$/, '');
  return { base: text, queryExpr, alt, inlineQuery };
}
// 内联查询串 `?a=${x}&b=1` → 键名；值是整段占位时键名有效，键名本身是表达式时记成未解析
function keysOfInlineQuery(text) {
  if (!text) return { keys: [], dynamic: false, unresolved: false, raw: '' };
  const keys = [];
  for (const pair of text.split('&')) {
    if (!pair) continue;
    const k = pair.split('=')[0];
    if (k.includes(':p')) return { keys, dynamic: true, unresolved: true, raw: text.slice(0, 80) };
    keys.push(k);
  }
  return { keys, dynamic: true, unresolved: false, raw: text.slice(0, 80) };
}
function keysOfQueryExpr(qe) {
  if (!qe) return { keys: [], dynamic: false, unresolved: false, raw: '' };
  let arg = ts.isCallExpression(qe) ? qe.arguments[0] || null : qe;
  if (!arg) return { keys: [], dynamic: true, unresolved: true, raw: qe.getText().slice(0, 60) };
  arg = unwrapAll(arg);
  if (ts.isObjectLiteralExpression(arg)) {
    const keys = [];
    for (const p of arg.properties) {
      if (ts.isSpreadAssignment(p)) { const ex = expand(checker.getTypeAtLocation(p.expression)); if (ex.note === 'any') return { keys, dynamic: true, unresolved: true, raw: qe.getText().slice(0, 80) }; for (const pr of ex.props) if (!pr.name.includes('.')) keys.push(pr.name); continue; }
      const n = propName(p);
      if (n) keys.push(n);
    }
    return { keys, dynamic: true, unresolved: false, raw: qe.getText().slice(0, 80) };
  }
  const ex = expand(checker.getTypeAtLocation(arg));
  const keys = ex.props.filter((p) => !p.name.includes('.')).map((p) => p.name);
  return { keys, dynamic: true, unresolved: ex.note === 'any' || !keys.length, raw: arg.getText().slice(0, 80) };
}
function methodOf(arg) {
  if (!arg || !ts.isObjectLiteralExpression(arg)) return null;
  for (const p of arg.properties) {
    if (ts.isPropertyAssignment(p) && propName(p) === 'method') return strOf(p.initializer);
  }
  return null;
}
function bodyOf(arg) {
  arg = unwrapAll(arg);
  if (!arg || !ts.isObjectLiteralExpression(arg)) return undefined;
  for (const p of arg.properties) {
    if (ts.isPropertyAssignment(p) && propName(p) === 'body') return p.initializer;
    if (ts.isShorthandPropertyAssignment(p) && p.name.text === 'body') return p.name;
  }
  return undefined;
}
function propName(p) {
  return p.name ? (ts.isIdentifier(p.name) || ts.isStringLiteral(p.name) || ts.isNumericLiteral(p.name) ? p.name.text : p.name.getText()) : '';
}
function enclosingFn(node) {
  for (let n = node.parent; n; n = n.parent) {
    if (ts.isFunctionDeclaration(n) && n.name) return n.name.text;
    if ((ts.isArrowFunction(n) || ts.isFunctionExpression(n)) && n.parent && ts.isVariableDeclaration(n.parent) && ts.isIdentifier(n.parent.name)) return n.parent.name.text;
    if (ts.isMethodDeclaration(n) && ts.isIdentifier(n.name)) return n.name.text;
    if (ts.isPropertyAssignment(n) && n.parent && ts.isObjectLiteralExpression(n.parent) && n.parent.parent && ts.isVariableDeclaration(n.parent.parent) && ts.isIdentifier(n.parent.parent.name)) return n.parent.parent.name.text;
  }
  return null;
}
// 所在条件分支（if / 三元 / && / watch 源）：用来判断「只在 hub / 云端 / 只读下才调用」
function guardOf(node) {
  const texts = [];
  for (let n = node.parent; n; n = n.parent) {
    if (ts.isIfStatement(n)) texts.push(n.expression.getText().replace(/\s+/g, ' ').slice(0, 90));
    else if (ts.isConditionalExpression(n)) texts.push(n.condition.getText().replace(/\s+/g, ' ').slice(0, 90));
    else if (ts.isBinaryExpression(n) && (n.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken || n.operatorToken.kind === ts.SyntaxKind.BarBarToken)) texts.push(n.left.getText().replace(/\s+/g, ' ').slice(0, 60));
    else if (ts.isCallExpression(n) && /^(watch|watchEffect|computed)$/.test(n.expression.getText()) && n.arguments[0]) texts.push(n.expression.getText() + '(' + n.arguments[0].getText().replace(/\s+/g, ' ').slice(0, 50));
  }
  return texts.join(' | ');
}
function describeLiteral(expr, via) {
  const keys = [], spreads = [];
  for (const p of expr.properties) {
    if (ts.isSpreadAssignment(p)) { spreads.push(p.expression.getText()); continue; }
    const n = propName(p);
    if (!n) continue;
    if (ts.isPropertyAssignment(p) && strOf(p.initializer) !== null) keys.push(`${n}=${JSON.stringify(strOf(p.initializer))}`);
    else keys.push(n);
  }
  const ex = expand(checker.getTypeAtLocation(expr));
  return { kind: 'object', via, keys, spreads, typeName: ex.typeName, props: ex.props, note: ex.note };
}
function describeBody(expr) {
  if (!expr) return { kind: 'none' };
  expr = unwrapAll(expr);
  if (ts.isObjectLiteralExpression(expr)) return describeLiteral(expr);
  const text = expr.getText().replace(/\s+/g, ' ');
  let target = expr;
  if (ts.isCallExpression(expr) && expr.arguments.length && /^(JSON\.stringify|unref|toRaw)$/.test(expr.expression.getText())) target = unwrapAll(expr.arguments[0]);
  // 变量 / 属性 → 追到声明处的对象字面量
  if (ts.isIdentifier(target) || ts.isPropertyAccessExpression(target)) {
    const sym = checker.getSymbolAtLocation(target);
    const decl = sym?.valueDeclaration;
    if (decl && ts.isVariableDeclaration(decl) && decl.initializer && ts.isObjectLiteralExpression(unwrapAll(decl.initializer))) return describeLiteral(unwrapAll(decl.initializer), target.getText());
  }
  const ex = expand(checker.getTypeAtLocation(target));
  const kind = ts.isIdentifier(target) || ts.isPropertyAccessExpression(target) ? 'variable' : 'expression';
  return { kind, text: text.length > 80 ? text.slice(0, 77) + '...' : text, typeName: ex.typeName, props: ex.props, note: ex.note, builtin: ex.builtin, element: ex.element };
}

// ---------- 1. API 调用 ----------
const calls = [];
const fetchCalls = [];
const apiLiterals = [];
for (const sf of srcFiles) {
  const visit = (node) => {
    if (ts.isCallExpression(node)) {
      const callee = node.expression;
      let sym = ts.isIdentifier(callee) ? checker.getSymbolAtLocation(callee) : null;
      // import { api } from '../lib/api'：拿到的是导入别名，要再解析到真正的声明
      if (sym && (sym.flags & ts.SymbolFlags.Alias)) sym = checker.getAliasedSymbol(sym);
      const declFile = sym?.declarations?.[0]?.getSourceFile();
      const declPath = declFile ? relOf(declFile.fileName) : '';
      if (ts.isIdentifier(callee) && (callee.text === 'api' || callee.text === 'apiBlob') && declPath === 'lib/api.ts') {
        const u = urlOf(node.arguments[0]);
        if (u) {
          const optionsArg = unwrapAll(node.arguments[1]);
          const bodyExpr = bodyOf(optionsArg);
          const method = methodOf(optionsArg) || (callee.text === 'apiBlob' && bodyExpr ? 'POST' : 'GET');
          const { base, alt, inlineQuery } = toPattern(u);
          const query = u.queryExpr ? keysOfQueryExpr(u.queryExpr) : keysOfInlineQuery(inlineQuery);
          const typeArgs = node.typeArguments?.map((t) => t.getText()) || [];
          const awaited = (() => { try { return checker.getAwaitedType(checker.getTypeAtLocation(node)); } catch { return checker.getAnyType(); } })();
          const resp = typeArgs.length ? expand(checker.getTypeFromTypeNode(node.typeArguments[0])) : expand(awaited);
          const guard = guardOf(node);
          calls.push({
            ...where(node), fn: callee.text, method, base, alt, query,
            body: describeBody(bodyExpr),
            resp: { typeArg: typeArgs.join(','), typeName: resp.typeName, props: resp.props, note: resp.note },
            fnName: enclosingFn(node), guard,
            optionsArg: optionsArg && !ts.isObjectLiteralExpression(optionsArg) ? optionsArg.getText().slice(0, 50) : undefined,
          });
        }
      } else if (ts.isIdentifier(callee) && callee.text === 'fetch') {
        const u = urlOf(node.arguments[0]);
        const init = unwrapAll(node.arguments[1]);
        fetchCalls.push({ ...where(node), url: u ? toPattern(u).base : node.arguments[0]?.getText().slice(0, 60), method: (init && ts.isObjectLiteralExpression(init) ? methodOf(init) : null) || 'GET', text: node.getText().replace(/\s+/g, ' ').slice(0, 160) });
      } else {
        for (const a of node.arguments) {
          const v = strOf(a);
          if (v != null && v.includes('/api/')) apiLiterals.push({ ...where(node), callee: callee.getText(), url: v.replace(/\$\{[^}]*\}/g, ':p'), text: node.getText().replace(/\s+/g, ' ').slice(0, 140) });
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
}

// ---------- 2. 类型表 ----------
const types = {};
for (const sf of srcFiles) {
  const visit = (node) => {
    if (ts.isInterfaceDeclaration(node) || ts.isTypeAliasDeclaration(node)) {
      const t = checker.getTypeAtLocation(node);
      const ex = expand(t);
      types[node.name.text] = { ...where(node), kind: ts.isInterfaceDeclaration(node) ? 'interface' : 'alias', typeName: ex.typeName, note: ex.note, props: ex.props.filter((p) => !p.name.includes('.')) };
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
}

// ---------- 3. 字段使用统计（脚本） ----------
const usage = {};
const addUsage = (typeName, prop, at) => {
  if (!typeName || !prop) return;
  (usage[typeName] ||= { props: {} });
  const u = (usage[typeName].props[prop] ||= { count: 0, files: new Set() });
  u.count += 1;
  u.files.add(at.file + ':' + at.line);
};
const recordBase = (expr, prop) => {
  const t = checker.getTypeAtLocation(expr);
  for (const part of constituents(t)) {
    const named = namedOf(part);
    if (named) addUsage(named.name, prop, where(expr));
  }
};
for (const sf of srcFiles) {
  const visit = (node) => {
    if (ts.isPropertyAccessExpression(node)) recordBase(node.expression, node.name.text);
    else if (ts.isElementAccessExpression(node) && node.argumentExpression && ts.isStringLiteral(node.argumentExpression)) recordBase(node.expression, node.argumentExpression.text);
    else if (ts.isVariableDeclaration(node) && ts.isObjectBindingPattern(node.name) && node.initializer) {
      const at = where(node);
      const t = checker.getTypeAtLocation(node.initializer);
      for (const el of node.name.elements) {
        if (ts.isBindingElement(el)) for (const part of constituents(t)) { const named = namedOf(part); if (named) addUsage(named.name, (el.propertyName && el.propertyName.getText()) || el.name.getText(), at); }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
}

// ---------- 4. Vue 模板里的字段使用 ----------
const unwrapRef = (init) => {
  if (!init) return null;
  if (ts.isCallExpression(init)) {
    const name = init.expression.getText();
    if (init.typeArguments?.length) return checker.getTypeFromTypeNode(init.typeArguments[0]);
    if (/^(computed|ref|reactive|shallowRef|shallowReactive|toRef)$/.test(name)) {
      if (name === 'computed' && init.arguments[0] && (ts.isArrowFunction(init.arguments[0]) || ts.isFunctionExpression(init.arguments[0]))) {
        const body = init.arguments[0].body;
        return checker.getTypeAtLocation(ts.isBlock(body) ? body.statements[0] || body : body);
      }
      if (init.arguments[0]) return checker.getTypeAtLocation(init.arguments[0]);
    }
    return checker.getTypeAtLocation(init);
  }
  return checker.getTypeAtLocation(init);
};
for (const [key, v] of virtual) {
  if (!v.template) continue;
  const sf = program.getSourceFile(key);
  if (!sf) continue;
  const bindings = new Map();
  for (const st of sf.statements) {
    if (!ts.isVariableStatement(st)) continue;
    for (const d of st.declarationList.declarations) {
      if (ts.isIdentifier(d.name)) bindings.set(d.name.text, unwrapRef(d.initializer));
      else if (ts.isObjectBindingPattern(d.name) && d.initializer && ts.isCallExpression(d.initializer)) {
        for (const el of d.name.elements) if (ts.isBindingElement(el) && ts.isIdentifier(el.name) && el.symbol) bindings.set(el.name.text, checker.getTypeOfSymbolAtLocation(el.symbol, el));
      }
    }
  }
  const forRE = /v-for="\s*\(?\s*([A-Za-z_$][\w$]*)(?:\s*,\s*[\w$]+)*\s*\)?\s+(?:in|of)\s+([^"]+?)\s*"/g;
  let m;
  const resolvePath = (exprText) => {
    const parts = exprText.trim().split(/\.|\?\./);
    let t = bindings.get(parts[0]);
    for (const p of parts.slice(1)) {
      if (!t) return null;
      let found = null;
      for (const part of constituents(t)) {
        const prop = part.getProperty?.(p);
        if (prop) { const d = prop.valueDeclaration || prop.declarations?.[0]; found = d ? checker.getTypeOfSymbolAtLocation(prop, d) : checker.getAnyType(); break; }
      }
      t = found;
    }
    return t;
  };
  while ((m = forRE.exec(v.template))) { const t = resolvePath(m[2]); if (t) bindings.set(m[1], checker.getTypeArguments(t)[0] || t); }
  const file = relOf(v.real);
  const re = /([A-Za-z_$][\w$]*)\s*(\?\.)?\.\s*([A-Za-z_$][\w$]*)/g;
  let mm;
  while ((mm = re.exec(v.template))) {
    const t = bindings.get(mm[1]);
    if (!t) continue;
    for (const part of constituents(t)) { const named = namedOf(part); if (named) addUsage(named.name, mm[3], { file, line: 0 }); }
  }
}
for (const name of Object.keys(usage)) usage[name].props = Object.fromEntries(Object.entries(usage[name].props).map(([k, u]) => [k, { count: u.count, files: [...u.files].sort().slice(0, 6), inTemplate: [...u.files].some((f) => f.endsWith(':0')) }]));

fs.writeFileSync(OUT + '/fe_scan.json', JSON.stringify({ calls, fetchCalls, apiLiterals, types, usage }, null, 1));
console.log('src files', srcFiles.length, '| vue', virtual.size, '| api calls', calls.length, '| fetch', fetchCalls.length, '| other api literals', apiLiterals.length, '| named types', Object.keys(types).length);
const verbs = {};
for (const c of calls) verbs[c.method] = (verbs[c.method] || 0) + 1;
console.log('verbs', JSON.stringify(verbs), '| body kinds', JSON.stringify(calls.reduce((a, c) => (a[c.body.kind] = (a[c.body.kind] || 0) + 1, a), {})));
console.log('query: dynamic', calls.filter((c) => c.query.dynamic).length, 'unresolved', calls.filter((c) => c.query.unresolved).length, 'static keys', calls.filter((c) => c.query.keys.length && !c.query.dynamic).length);
