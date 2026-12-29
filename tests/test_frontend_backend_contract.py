"""前后端契约防 404 回归测试（Hub 控制台 + 终端）。

保证：
1. 前端代码里每一个被当作请求地址使用的 `/api/...`（api()/fetch()/window.open/href 等，含模板字符串、
   `+` 拼接与文件内 const 路径前缀常量），在其所属后端（终端 / Hub / 共用取并集）真实注册路由里存在；
   所有 `api(...)` 调用连 HTTP 方法也必须在对应路由允许的方法内（既防路径 404，也防方法不匹配）。
2. 两套 `navItems` 与路由懒加载组件映射键一致、所有组件 `.vue` 文件在磁盘上存在；两个路由都挂载了分包自愈模块。
3. 分包加载失败自动恢复纯逻辑（错误识别与防死循环窗口/次数上限）在 Node 下直接对 `.ts` 源码做单测。
4. 构建产物 `index.html` / `hub.html` 引用的全部静态文件及入口 JS 内引用的全部分包，在磁盘和真实 Hub HTTP 服务上全部 200。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from testsystem.hub.app import create_app as create_hub_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src" / "testsystem" / "frontend" / "src"
STATIC_DIR = ROOT / "src" / "testsystem" / "static"
HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _extract_routes(app: FastAPI) -> dict[str, set[str]]:
    """先触发 OpenAPI 物化（FastAPI 0.163 懒物化路由），再从完整路由表提取全部 /api 路径及方法。"""
    try:
        app.openapi()
    except Exception:
        pass
    table: dict[str, set[str]] = {}

    def add(path: Any, methods: Any) -> None:
        if not isinstance(path, str) or not path.startswith("/api") or not methods:
            return
        bucket = table.setdefault(path, set())
        for m in methods:
            if isinstance(m, str) and m.upper() in HTTP_METHODS:
                bucket.add(m.upper())

    def walk(routes: Any) -> None:
        for r in routes:
            if type(r).__name__ == "_IncludedRouter" and hasattr(r, "effective_candidates"):
                for ctx in r.effective_candidates():
                    add(getattr(ctx, "path", None), getattr(ctx, "methods", None))
                original_router = getattr(r, "original_router", None)
                if original_router is not None:
                    walk(getattr(original_router, "routes", []))
            else:
                add(getattr(r, "path", None), getattr(r, "methods", None))
            sub = getattr(r, "routes", None)
            if sub:
                walk(sub)

    walk(app.routes)
    return table


@pytest.fixture(scope="module")
def route_tables(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, set[str]]]:
    tmp = tmp_path_factory.mktemp("route_tables")
    os.environ.setdefault("TESTSYSTEM_HUB_DISCOVERY", "false")
    from testsystem.app import app as term_app

    hub_app = create_hub_app(
        HubDatabase(tmp / "hub.db"), storage=ArtifactStorage(tmp / "art"), role="hub", uplink_autostart=False
    )
    cloud_app = create_hub_app(
        HubDatabase(tmp / "cloud.db"), storage=ArtifactStorage(tmp / "art_c"), role="cloud", uplink_autostart=False
    )
    term = _extract_routes(term_app)
    hub = _extract_routes(hub_app)
    for p, ms in _extract_routes(cloud_app).items():
        hub.setdefault(p, set()).update(ms)
    assert len(term) > 100 and len(hub) > 90, f"路由表提取不全：term={len(term)} hub={len(hub)}"
    return {"term": term, "hub": hub}


# ---------- JS 字符串/模板与注释词法扫描 ----------


def _skip_quoted(text: str, pos: int) -> int:
    """从引号处开始跳过字符串或模板字面量（模板内 ${...} 支持嵌套模板/字符串/括号），返回结束后的位置。"""
    quote = text[pos]
    i = pos + 1
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i + 1
        if quote == "`" and ch == "$" and i + 1 < len(text) and text[i + 1] == "{":
            i = _skip_balanced_brace(text, i + 2)
            continue
        i += 1
    return i


def _skip_balanced_brace(text: str, pos: int) -> int:
    """pos 在 '{' 之后，返回匹配 '}' 之后的位置（跳过注释与字符串）。"""
    depth = 1
    i = pos
    while i < len(text):
        ch = text[i]
        if ch in ("\"", "'", "`"):
            i = _skip_quoted(text, i)
            continue
        if text.startswith("//", i):
            nl = text.find("\n", i + 2)
            i = len(text) if nl < 0 else nl + 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = len(text) if end < 0 else end + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return i


def _strip_comments_keep_strings(text: str) -> str:
    """去掉 // 和 /* */ 注释但保留字符串内容长度位置映射（用等长空格替换注释，保持行号与偏移不变）。"""
    out = list(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in ("\"", "'", "`"):
            i = _skip_quoted(text, i)
            continue
        if text.startswith("//", i):
            end = text.find("\n", i + 2)
            end = len(text) if end < 0 else end
            for k in range(i, end):
                out[k] = " "
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = len(text) if end < 0 else end + 2
            for k in range(i, end):
                if out[k] != "\n":
                    out[k] = " "
            i = end
            continue
        i += 1
    return "".join(out)


ENUM_SEGMENT_VALUES = ("products", "stations")


def _combine_segments(segments: list[list[str]]) -> list[str]:
    out = [""]
    for choices in segments:
        out = [prefix + c for prefix in out for c in choices]
        if len(out) > 32:
            out = out[:32]
    return out


def _collect_template_variants(inner: str, consts: dict[str, str]) -> list[str]:
    """把模板内部文本展开为候选路径列表：已知枚举段展开全部取值，其他动态段用 __SEG__ 通配。"""
    segments: list[list[str]] = []
    buf = ""
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and i + 1 < len(inner):
            buf += inner[i + 1]
            i += 2
            continue
        if ch == "?":
            break
        if inner.startswith("${", i):
            end = _skip_balanced_brace(inner, i + 2)
            expr = inner[i + 2 : end - 1].strip()
            if expr.startswith(("buildQuery", "queryString")) or expr.startswith("query"):
                break
            if buf:
                segments.append([buf])
                buf = ""
            if re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?", expr) and expr in consts:
                sub = _collect_template_variants(consts[expr], consts)
                segments.append(sub)
            elif expr in ("kind.value", "kind", "entity"):
                segments.append(list(ENUM_SEGMENT_VALUES))
            else:
                segments.append(["__SEG__"])
            i = end
            continue
        buf += ch
        i += 1
    if buf:
        segments.append([buf])
    return _combine_segments(segments) if segments else [""]


def _expr_to_path_variants(expr_text: str, consts: dict[str, str]) -> list[str]:
    """解析 URL 表达式（模板、const 标识符、+ 拼接）为候选路径列表；无法展开时返回空列表。"""
    parts: list[str] = []
    i = 0
    start = 0
    depth = 0
    while i < len(expr_text):
        ch = expr_text[i]
        if ch in ("\"", "'", "`"):
            i = _skip_quoted(expr_text, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "+" and depth == 0:
            parts.append(expr_text[start:i].strip())
            start = i + 1
        i += 1
    parts.append(expr_text[start:].strip())

    groups: list[list[str]] = []
    for p in parts:
        if not p:
            return []
        if p[0] in ("\"", "'", "`") and _skip_quoted(p, 0) == len(p):
            groups.append(_collect_template_variants(p[1:-1], consts))
        elif re.fullmatch(r"[A-Za-z_$][\w$]*", p) and p in consts:
            groups.append(_collect_template_variants(consts[p], consts))
        elif re.fullmatch(r"[\d.]+", p):
            groups.append([p])
        else:
            groups.append(["__SEG__"])
    out = []
    for v in _combine_segments(groups):
        clean = v.split("?", 1)[0].strip()
        if clean.startswith("/api/"):
            out.append(clean)
    return out


def _find_calls(text: str, names: tuple[str, ...]) -> list[tuple[str, str, int]]:
    """找出 `name(` / `name<...>(` 调用，返回 (调用名, 完整参数串, 起始偏移)。支持嵌套括号与字符串。"""
    results: list[tuple[str, str, int]] = []
    pattern = re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b")
    for m in pattern.finditer(text):
        # 排除属性访问 .api( 当它不是全局函数（api 一般直接调用；fetch 亦直接调用）
        before = text[: m.start()].rstrip()
        if before.endswith("."):
            continue
        j = m.end()
        while j < len(text) and text[j] in " \t\n\r":
            j += 1
        if j < len(text) and text[j] == "<":
            # 跳过泛型参数（简单平衡 < >）
            gdepth = 0
            while j < len(text):
                if text[j] == "<": gdepth += 1
                elif text[j] == ">":
                    gdepth -= 1
                    if gdepth == 0:
                        j += 1
                        break
                j += 1
            while j < len(text) and text[j] in " \t\n\r":
                j += 1
        if j >= len(text) or text[j] != "(":
            continue
        # 找匹配右括号并跳过字符串
        depth = 0
        q = j
        while q < len(text):
            ch = text[q]
            if ch in ("\"", "'", "`"):
                q = _skip_quoted(text, q)
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            q += 1
        results.append((m.group(1), text[j + 1 : q], m.start()))
    return results


def _first_arg(args_text: str) -> str:
    depth = 0
    i = 0
    while i < len(args_text):
        ch = args_text[i]
        if ch in ("\"", "'", "`"):
            i = _skip_quoted(args_text, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            return args_text[:i].strip()
        i += 1
    return args_text.strip()


def _const_strings(text: str) -> dict[str, str]:
    """提取文件内 `const X = '/api/...'` 或简单字符串字面量赋值，供拼接展开。"""
    out: dict[str, str] = {}
    pattern = re.compile(r"\bconst\s+([A-Za-z_$][\w$]*)\s*=\s*")
    for m in pattern.finditer(text):
        p = m.end()
        while p < len(text) and text[p] in " \t":
            p += 1
        if p < len(text) and text[p] in ("\"", "'", "`"):
            end = _skip_quoted(text, p)
            inner = text[p + 1 : end - 1]
            out[m.group(1)] = inner
    return out


# ---------- 后端路由匹配 ----------


def _route_regex(route_path: str) -> re.Pattern[str]:
    parts = [re.escape(part) for part in re.split(r"\{[^}]+\}", route_path)]
    return re.compile("^" + r"[^/]+".join(parts) + "$")


def _path_matches(route_path: str, candidate_path: str) -> bool:
    sample = candidate_path.replace("__SEG__", "zzsegzz")
    return bool(_route_regex(route_path).fullmatch(sample))


def _allowed_tables(scope: str, route_tables: dict[str, dict[str, set[str]]]) -> list[dict[str, set[str]]]:
    if scope == "term":
        return [route_tables["term"]]
    if scope == "hub":
        return [route_tables["hub"]]
    return [route_tables["term"], route_tables["hub"]]


# ---------- 模块依赖图 ----------


def _resolve_import(from_file: Path, spec: str) -> Path | None:
    if not spec.startswith("."):
        return None
    base = (from_file.parent / spec).resolve()
    for c in (base, Path(f"{base}.ts"), Path(f"{base}.vue"), Path(f"{base}.js"), base / "index.ts", base / "index.vue"):
        if c.is_file():
            return c.resolve()
    return None


def _reachable(entry_files: list[Path]) -> set[Path]:
    seen: set[Path] = set()
    stack = [f.resolve() for f in entry_files if f.is_file()]
    while stack:
        cur = stack.pop()
        if cur in seen or not cur.is_file():
            continue
        seen.add(cur)
        raw = cur.read_text(encoding="utf-8")
        specs = re.findall(r'\bfrom\s*["\']([^"\']+)["\']', raw)
        specs += re.findall(r'\bimport\s*\(\s*["\']([^"\']+)["\']\s*\)', raw)
        specs += re.findall(r'(?<!\w)import\s*["\']([^"\']+)["\']', raw)
        for spec in specs:
            resolved = _resolve_import(cur, spec)
            if resolved is not None and resolved not in seen:
                stack.append(resolved)
    return seen


@pytest.fixture(scope="module")
def module_scopes() -> dict[Path, str]:
    router_ts = (SRC_DIR / "router.ts").read_text(encoding="utf-8")
    hub_router_ts = (SRC_DIR / "hub" / "router.ts").read_text(encoding="utf-8")
    term_entry_specs = re.findall(r'import\(["\']([^"\']+\.vue)["\']\)', router_ts)
    hub_entry_specs = re.findall(r'import\(["\']([^"\']+\.vue)["\']\)', hub_router_ts)
    term_entries = [SRC_DIR / "main.ts"] + [SRC_DIR / s for s in term_entry_specs]
    hub_entries = [SRC_DIR / "hub" / "main.ts"] + [(SRC_DIR / "hub" / s).resolve() for s in hub_entry_specs]

    term_mods = _reachable(term_entries)
    hub_mods = _reachable(hub_entries)

    scopes: dict[Path, str] = {}
    for f in list(SRC_DIR.rglob("*.vue")) + list(SRC_DIR.rglob("*.ts")):
        if ".mimosa" in f.parts or not f.is_file():
            continue
        rp = f.resolve()
        in_t, in_h = rp in term_mods, rp in hub_mods
        if in_t and not in_h:
            scopes[rp] = "term"
        elif in_h and not in_t:
            scopes[rp] = "hub"
        else:
            scopes[rp] = "both"
    assert len(term_mods) > 40 and len(hub_mods) > 40
    return scopes


# ---------- 测试 1：前端 API 路径与方法契约 ----------


def test_all_frontend_api_urls_exist_on_backend(route_tables: dict[str, dict[str, set[str]]], module_scopes: dict[Path, str]) -> None:
    checked_calls = 0
    unmatched_path: list[str] = []
    unmatched_method: list[str] = []
    for f, scope in sorted(module_scopes.items(), key=lambda kv: kv[0].as_posix()):
        clean = _strip_comments_keep_strings(f.read_text(encoding="utf-8"))
        consts = _const_strings(clean)
        tables = _allowed_tables(scope, route_tables)
        rel = f.relative_to(ROOT).as_posix()

        for kind, args_text, offset in _find_calls(clean, ("api", "fetch")):
            first = _first_arg(args_text)
            variants = _expr_to_path_variants(first, consts)
            if not variants:
                continue
            line_no = clean.count("\n", 0, offset) + 1
            checked_calls += 1
            mm = re.search(r'\bmethod\s*:\s*["\']([A-Z]+)["\']', args_text[len(first):])
            method = mm.group(1) if mm else "GET"
            for pattern in variants:
                path_hit, method_hit = _match_in_tables(pattern, method, tables)
                if not path_hit:
                    unmatched_path.append(f"{rel}:{line_no} {kind}() 路径无对应路由：{pattern}（首参 {first[:100]}）")
                elif not method_hit:
                    unmatched_method.append(f"{rel}:{line_no} {kind}() 方法 {method} 不被路由允许：{pattern}")

        # window.open('/api/...') 与字符串形式的直接 API 地址（排除仅作前缀的变量赋值）
        for raw_m in re.finditer(r'["\'](/api/[A-Za-z0-9_./{}-]+)["\']', clean):
            path = raw_m.group(1)
            after = clean[raw_m.end() : raw_m.end() + 20].lstrip()
            before = clean[: raw_m.start()].rstrip()
            # 跳过 `const base = "/api/xxx"` 前缀常量且后面紧跟 + 拼接的独立片段
            if after.startswith("+"):
                continue
            if not any(_path_matches(rpath, path) for table in tables for rpath in table):
                # 排除被 `${base}` 引用作前缀、自身只是目录前缀的非完整常量（若本已是完整路由则上面已匹配）
                if before.endswith("=") or before.endswith("=") or re.search(r"=\s*$", before):
                    continue
                line_no = clean.count("\n", 0, raw_m.start()) + 1
                unmatched_path.append(f"{rel}:{line_no} 直接 API 路径字符串无对应路由：{path}")

    assert checked_calls > 150, f"提取到的 api()/fetch() 调用过少（{checked_calls}），检查解析器"
    assert not unmatched_path, "前端调用了后端不存在的 API 路径（会导致 404）：\n" + "\n".join(unmatched_path)
    assert not unmatched_method, "前端调用方法与后端路由允许方法不一致（会导致 405/路由失败）：\n" + "\n".join(unmatched_method)

    # 反向自检（确保测试本身有牙齿）：故意传入不存在的路径与错误方法必须判为不匹配
    all_tables = [route_tables["term"], route_tables["hub"]]
    assert not _match_in_tables("/api/nonexistent-endpoint-must-404-xyz", "GET", all_tables)[0]
    assert not _match_in_tables("/api/mes/products", "DELETE", all_tables)[1]  # 删除在 /api/mes/products/{code}
    assert _match_in_tables("/api/mes/products", "GET", all_tables)[1]


def _match_in_tables(pattern: str, method: str | None, tables: list[dict[str, set[str]]]) -> tuple[bool, bool]:
    path_hit, method_hit = False, False
    for table in tables:
        for rpath, methods in table.items():
            if _path_matches(rpath, pattern):
                path_hit = True
                if method is None or method in methods:
                    return True, True
    return path_hit, method_hit


# ---------- 测试 2：导航与懒加载组件一致性 ----------


def test_routers_nav_pages_consistent_and_chunk_recovery_registered() -> None:
    for rel, map_name in (("router.ts", "pageComponents"), ("hub/router.ts", "pages")):
        text = (SRC_DIR / rel).read_text(encoding="utf-8")
        nav_block = text.split("export const navItems")[1].split("];")[0]
        nav_names = set(re.findall(r'name:\s*"([^"]+)"', nav_block))
        m = re.search(rf"\bconst\s+{map_name}\b.*?=\s*\{{", text)
        assert m, f"{rel} 找不到 {map_name} 对象字面量"
        open_brace = m.end() - 1
        end_pos = _skip_balanced_brace(text, open_brace + 1)
        map_body = text[open_brace + 1 : end_pos - 1]
        entry_lines = [ln.strip() for ln in map_body.splitlines() if ln.strip() and not ln.strip().startswith("//")]
        map_keys: set[str] = set()
        for ln in entry_lines:
            km = re.match(r'^["\']?([A-Za-z0-9_-]+)["\']?\s*:\s*(.+?),?\s*$', ln)
            assert km, f"{rel} 页面映射行解析失败：{ln}"
            key, val = km.group(1), km.group(2)
            map_keys.add(key)
            im = re.search(r'import\(["\']([^"\']+)["\']\)', val)
            if im:
                assert ((SRC_DIR / rel).parent / im.group(1)).resolve().is_file(), f"{rel} 组件文件不存在：{im.group(1)}"
        assert nav_names == map_keys, f"{rel} navItems 与页面映射不一致：仅导航 {nav_names - map_keys}，仅映射 {map_keys - nav_names}"
        assert "installChunkLoadRecovery(router" in text, f"{rel} 未挂载分包自愈 installChunkLoadRecovery"


# ---------- 测试 3：分包自愈纯逻辑 Node 单测 ----------


def test_chunk_recovery_pure_logic_in_node() -> None:
    mod_url = (SRC_DIR / "lib" / "chunkRecovery.ts").resolve().as_uri()
    script = f"""
import {{ isChunkLoadError, evaluateChunkReload, parseReloadRecord }} from {json.dumps(mod_url)};
const assert = (cond, msg) => {{ if (!cond) {{ console.error('ASSERT FAILED:', msg); process.exit(1); }} }};

assert(isChunkLoadError(new TypeError('Failed to fetch dynamically imported module: http://x/a.js')) === true, 'chrome msg');
assert(isChunkLoadError(new Error('Importing a module script failed.')) === true, 'safari msg');
assert(isChunkLoadError(new Error('error loading dynamically imported module')) === true, 'firefox msg');
assert(isChunkLoadError(new Error('Unable to preload CSS for /a.css')) === true, 'css preload msg');
const wrapped = new Error('loading failed', {{ cause: new Error('Loading chunk master-abc123 failed.') }});
assert(isChunkLoadError(wrapped) === true, 'cause chain');
assert(isChunkLoadError(new TypeError('Cannot read properties of null')) === false, 'non chunk error must not trigger reload');

const t0 = 1_000_000;
const r1 = evaluateChunkReload('/master', null, t0);
assert(r1.allow === true, 'first failure should auto reload');
const r2 = evaluateChunkReload('/master', r1.record, t0 + 3000);
assert(r2.allow === false, 'same target within window must not loop');
const r3 = evaluateChunkReload('/comm-items', r2.record, t0 + 5000);
assert(r3.allow === true, 'second distinct target allowed');
const r4 = evaluateChunkReload('/other', r3.record, t0 + 6000);
assert(r4.allow === false, 'global max attempts in window caps bouncing');
const r5 = evaluateChunkReload('/master', r4.record, t0 + 65_000);
assert(r5.allow === true, 'window expiry allows future auto recovery');
const rBad = evaluateChunkReload('/master', 'not-json', t0);
assert(rBad.allow === true && parseReloadRecord(rBad.record).target === '/master', 'corrupt storage recovers cleanly');
console.log(JSON.stringify({{ ok: true }}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, f"分包自愈 Node 单测失败：\n{proc.stdout}\n{proc.stderr}"


# ---------- 测试 4：构建产物完整性与真实 HTTP 分包服务 ----------


def test_built_static_entry_and_lazy_chunks_all_served_200(tmp_path: Path) -> None:
    assert (STATIC_DIR / "index.html").is_file() and (STATIC_DIR / "hub.html").is_file()
    main_js_urls: set[str] = set()
    for html_name in ("index.html", "hub.html"):
        html = (STATIC_DIR / html_name).read_text(encoding="utf-8")
        refs = re.findall(r'(?:src|href)="(/static/assets/[^"]+)"', html)
        assert refs, f"{html_name} 没有任何静态资源引用"
        for ref in refs:
            local = STATIC_DIR / ref.removeprefix("/static/")
            assert local.is_file() and local.stat().st_size > 0, f"{html_name} 引用的文件在磁盘不存在：{ref}"
        for m in re.finditer(r'<script[^>]*\bsrc="(/static/assets/[^"]+\.js)"', html):
            main_js_urls.add(m.group(1))

    assert len(main_js_urls) >= 2
    chunk_to_check: set[str] = set()
    for js_url in sorted(main_js_urls):
        js_text = (STATIC_DIR / js_url.removeprefix("/static/")).read_text(encoding="utf-8")
        names = set(re.findall(r'([A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8}\.js)', js_text))
        assert len(names) >= 5, f"{js_url} 分包引用提取异常少"
        chunk_to_check.update(names)

    app = create_hub_app(
        HubDatabase(tmp_path / "hub.db"), storage=ArtifactStorage(tmp_path / "art"), role="hub", uplink_autostart=False
    )
    with TestClient(app) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200 and "text/html" in root_resp.headers.get("content-type", "")
        for js_url in sorted(main_js_urls):
            r = client.get(js_url)
            assert r.status_code == 200, f"HTTP 拉取入口 JS 失败 {js_url}: {r.status_code}"
        for name in sorted(chunk_to_check):
            local = STATIC_DIR / "assets" / name
            assert local.is_file(), f"懒加载分包磁盘缺失：{name}"
            rr = client.get(f"/static/assets/{name}")
            assert rr.status_code == 200 and not rr.headers.get("content-type", "").startswith("application/json"), (
                f"HTTP 懒加载分包返回非 200：{name} -> {rr.status_code}"
            )
