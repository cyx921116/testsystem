# 代码审阅报告：Pilot 生产测试系统

| 项目 | 内容 |
| --- | --- |
| 审阅对象 | `testsystem`（FastAPI 后端 + Vue 3 前端 + PyInstaller 打包） |
| 审阅日期 | 2026-12-04 |
| 代码基线 | `HEAD 951f855` + 工作区未提交改动（`carvera.py`、`protocols.py`、`protocol_definitions.py`、`tests/test_carvera_protocol.py`、两份 docs） |
| 审阅范围 | 后端 16 个 Python 模块（约 6,000 行）、前端 43 个 Vue/TS 文件、12 个测试文件；对照 `README.md`、`docs/*.md` 的设计语义核对实际行为 |
| 基线测试 | `pytest` 全量 **124 passed**（上述问题均落在测试未覆盖的路径上） |
| 验证方式 | 逐文件阅读源码；对可疑点用项目 venv 或临时脚本动态复现；临时文件已删除，仓库源码未做修改 |
| 结论摘要 | 严重 1、高 9、中 15、低 14，共 39 项 |

> 严重级别定义：
> **严重（Critical）** 可导致服务/工位永久不可用；
> **高（High）** 功能看似成功但实际错误、数据损坏或整类功能不可用；
> **中（Medium）** 特定条件下结果错误、资源泄漏、状态错乱；
> **低（Low）** 影响局部体验或错误码/日志不准确。

---

## 0. 修复状态（2026-12-04 复核）

下列问题已逐条对照源码复核属实并修复，回归用例见 `tests/test_review_fixes.py`（24 个）；前端已通过 `vue-tsc` 类型检查并重建 `static/` 产物。

| 状态 | 编号 | 修复方式 |
| --- | --- | --- |
| 已修复 | C1、M1 | `FrameParser._extract` 校验失败只丢弃帧头 2 字节再重同步，每次失败缓冲区必然前进；新增 `MAX_FRAME_LENGTH` 边界 |
| 已修复 | H1 | 按 pymodbus 实际签名选择 `device_id=` / 旧版 `slave=` |
| 已修复 | H2 | 接口枚举改为属性访问（`flasher.jlink_interface`）；连接失败关闭已打开句柄 |
| 已修复 | H3 | 保持 `ok` 语义，但 `message` 标注“未校验”、`details.verified=false`，流程可断言 |
| 已修复 | H4、M8 | 拒绝 `firmware.json` 文件名；清单临时文件 + 原子替换；进程内互斥锁；清单损坏返回 409 可读错误 |
| 已修复 | H5 | 禁用 urllib 自动重定向，3xx 按失败处理并保留 `Location` |
| 已修复 | H6 | 新增 `/no-access` 提示页，`firstAllowedPath()` 无可见功能时落到该页 |
| 已修复 | H7 | 切换/新建/复制/保存流程时同步 JSON 文本框 |
| 已修复 | H8 | 默认分支补发 `buffer M495 …P1` |
| 已修复 | H9 | 文件传输按帧重新计算 deadline；`file_frame_size` 超限直接报错 |
| 已修复 | M2、M3、M4、M7、M9、M10 | 短字段补 None；MQTT 响应序号；连接失败回收 loop；`UPLOADING` 并发拒绝 + 重启收尾；请求级烧录超时优先；sleep/flash 受测试项时限约束 |
| 已修复 | M11、M12、M13、M14 | `getAt` 对失效路径抛错 + 选中签名校验；轮询令牌；报告请求序号；保存期间的新编辑不被覆盖 |
| 已修复 | L1、L2、L3、L4、L6、L7、L8、L9、L10、L11、L14 | 见各条目；回归用例覆盖 L1~L4、L14 |
| 未修复（需决策） | M5 | TCP `receive()` 单次 `recv`：涉及“读到何时为止”的协议语义，需按真实设备验证后再改 |
| 未修复（需决策） | M6 | 零测试项运行判 FAIL 并消耗复测次数：属于结果语义设计，建议产品侧确认后再调整 |
| 未修复（需决策） | M15 | `/api/local-files` 功能键范围：属权限策略，默认工程师角色是否可浏览文件系统需确认 |
| 未修复（需决策） | L5、L13、L12 | “今日”按 UTC 统计、扫码改写 SN 产品绑定、上传缺 Content-Length 预检：影响面小或涉及业务规则，暂保持现状 |

---

## 目录

- [1. 严重（Critical）](#1-严重critical)
- [2. 高（High）](#2-高high)
- [3. 中（Medium）](#3-中medium)
- [4. 低（Low）](#4-低low)
- [5. 修复优先级建议](#5-修复优先级建议)
- [6. 测试补强建议](#6-测试补强建议)
- [7. 复核后未发现问题的部分](#7-复核后未发现问题的部分)
- [8. 复现记录摘要](#8-复现记录摘要)

---

## 1. 严重（Critical）

### C1. Carvera 帧解析器遇到非法长度字段会永久死循环，挂死执行线程和整个工位

**位置**：`src/testsystem/carvera.py:172-210`（`feed()` 176-185 行，`_extract()` 196-201 行）

```python
# feed()
while True:
    try:
        frame = self._extract()
    except FrameError:
        self.dropped += 1
        continue          # ← 缓冲区没有前进，下一轮解析同样的字节

# _extract()
length = int.from_bytes(self._buffer[2:4], FRAME_BYTE_ORDER)
total = 2 + 2 + length + 2
if length < 3 or total > 2 + 2 + 8192 + 2 + 16:
    raise FrameError("数据长度非法")   # ← 抛错时还没执行 del self._buffer[:total]
```

**机制**：长度非法分支在 `del self._buffer[:total]`（第 205 行）**之前**抛出，缓冲区不前进；`feed()` 的 `except FrameError` 只会对同一段字节反复重试，形成 100% CPU 的死循环。

**影响**：
- `_wait_frame`（`protocols.py:1276-1295`）、`_drain_stale_frames`（`protocols.py:800-809`）、`_CarveraSimIO.write`（`protocols.py:1320-1324`）都在持有 `CarveraProtocol._io_lock` 时调用 `feed()`，因此锁永不释放；
- 后续所有 Carvera 请求在 `IO_LOCK_TIMEOUT_S=10s` 后报“设备正忙”；
- 手动控制页的常驻会话（`app.py:585-598` 的 `_manual_carvera`）永久卡死；
- 执行器是单线程池，一个卡死的测试项会让后续所有运行排队不执行。

**触发条件**：
1. 串口噪声，或长度字节位翻转（`86 68` 之后跟任意 <3 或 >8208 的长度）；
2. USB 重新枚举后解析器里残留的半个帧——正是最近提交 `951f855`“串口句柄被系统重置后自动重连”想解决的场景；
3. **无硬件也可触发**：把「文件传输帧长」`file_frame_size` 配成 9000（>8192 上限）再上传 ≥9 KB 文件，`_upload_file` 生成超限帧 → `_CarveraSimIO.write` → 挂死。

**动态验证**：

```text
# 1) 直接喂非法帧长度
feed(b"\x86\x68\x00\x00")  → 2 秒内 dropped = 1,199,920，线程仍存活、不返回
# 2) 仿真器 + file_frame_size=9000 + 18KB 文件
execute("upload_file", ...) → 4 秒后线程仍存活，无异常、无返回
```

**修复建议**：非法长度时先丢弃帧头再重新同步（如 `del self._buffer[:2]`，或直接 `self._buffer.clear()`），并为 `feed()` 增加最大重扫次数保护；补一个坏帧/fuzz 单测。

---

## 2. 高（High）

### H1. Modbus 所有读写操作 100% 失败（与锁定的 pymodbus 版本 API 不匹配）

**位置**：`src/testsystem/protocols.py:418-449`（`slave=` 出现在 432、434、436 行）；版本锁定见 `uv.lock:417-418`

```python
result = readers[operation](address=address, count=count, slave=unit)
result = self.client.write_register(address=address, value=..., slave=unit)
result = self.client.write_coil(address=address, value=..., slave=unit)
```

**机制**：`pyproject.toml` 声明 `pymodbus>=3.7,<4`，`uv.lock` 实锁 **3.16.2**。实测其客户端签名为：

```text
read_holding_registers(address, *, count=1, device_id=1, no_response_expected=False)
write_register(address, value, *, device_id=1, no_response_expected=False)
write_coil(address, value, *, device_id=1, no_response_expected=False)
```

没有 `slave` 参数，因此每次调用都抛 `TypeError`，被第 441 行包装成 `ProtocolError("Modbus 操作失败…")`。

**影响**：Modbus TCP/RTU 的读保持/输入寄存器、读线圈/离散量、写寄存器/线圈**全部不可用**。测试套件没有 Modbus 硬件用例，故未暴露。

**修复建议**：改用 `device_id=`（如需兼容旧版本，可按 `inspect.signature` 或版本号选择参数名）；补一个用 mock client 校验关键字参数的单元测试。

---

### H2. J-Link 连接 100% 失败，且失败路径泄漏 J-Link 句柄

**位置**：`src/testsystem/protocols.py:621`、`src/testsystem/flasher.py:282`

```python
self.device.set_tif(pylink.enums.JLinkInterfaces[interface])
```

**机制**：`uv.lock` 锁定 `pylink-square 1.7.0`，其 `JLinkInterfaces` 是普通类（`JTAG=0`、`SWD=1`…），不可下标：

```text
pylink.enums.JLinkInterfaces["SWD"] → TypeError: type 'JLinkInterfaces' is not subscriptable
hasattr(..., "SWD") → True，值为 1
pylink 自身源码使用 enums.JLinkInterfaces.SWD 属性访问
```

**影响**：
- `JLinkProtocol.connect()` 必然失败 → 协议测试连接、内存/寄存器读写、`execute` 全部不可用；
- `JLinkFlasher.flash()` 同样在连接后第一行失败 → J-Link 烧录后端不可用；
- `JLinkProtocol.connect()`（`protocols.py:608-628`）在 `device.open()` 成功、`set_tif` 抛错时**没有 `finally` 关闭句柄**，而 `close()`（657-661 行）被 `self.connected=False` 挡住，每重试一次泄漏一个会话。

**修复建议**：改为 `getattr(pylink.enums.JLinkInterfaces, interface)`；`connect()` 用 `try/except` 包裹，失败时关闭已打开的 `device`。

---

### H3. J-Link 烧录 `verify=True`（默认）被静默跳过，却返回 `ok=True` 让测试项 PASS

**位置**：`src/testsystem/flasher.py:293-307`；默认选项见 `flasher.py:118-120`

```python
if options["verify"]:
    self._tick(on_progress, 85, "校验 Flash")
    # TODO: 量产校验按芯片封装（CRC 或回读比对），当前明确标记为未校验。
    details["verify_note"] = "校验尚未按芯片封装，已跳过"
...
return {"ok": True, "backend": self.name, "firmware": firmware, ...}
```

**机制**：`verify` 只写了一条 `details["verify_note"]`，没有任何 CRC/回读比对，`device.flash_file()` 的返回值被丢弃，最终仍返回 `ok: True`。`details["verified"]` 全仓库无人读取。

**影响**：默认 `verify=true` 的语义是“已校验”，产线按 `flash_result.ok` 断言会得到**假 PASS**；烧录被连接问题损坏的板子会被记录为成功并进入报告。

**修复建议**：verify 未实现时让 `ok=False`/使用独立 `verified=false` 字段并在报告中标红，或直接抛 `FlashError`；至少让流程断言能区分“未校验”。

**备注**：`docs/FIRMWARE_FLASH.md:11,117` 已把量产校验标为 TODO，但当前对 `ok` 的语义仍会误导测试流程。

---

### H4. 上传名为 `firmware.json` 的固件会覆盖固件清单，永久损坏固件仓并使接口 500

**位置**：`src/testsystem/flasher.py:24`、`81-83`、`94-96`；`src/testsystem/app.py:707-710`

```python
INDEX_FILE = "firmware.json"
...
target_path = directory / source_path.name          # 与清单文件同名
if not (target_path.exists() and sha256_file(target_path) == sha256_file(source_path)):
    shutil.copy2(source_path, target_path)          # 先覆盖清单
...
index = [item for item in load_firmware_index() ...]  # 再读清单 → 已损坏
```

**动态验证**（隔离数据目录 + TestClient）：

```text
POST /api/firmware/upload?name=firmware.json  → 422（此时文件已写成二进制）
GET  /api/firmware                            → 500 FlashError: 固件清单读取失败
verify / register 其它固件                     → 全部 422
```

`list_firmware()` 没有捕获 `FlashError`，所以前端固件页直接报错；文件本身残留在固件仓目录中，清单条目全部丢失。

**修复建议**：拒绝 `name == INDEX_FILE`（大小写不敏感）；清单写入改为“临时文件 + `os.replace`”原子替换；`GET /api/firmware` 对损坏清单返回可读错误而不是 500。

---

### H5. MES 返回 301/302 时被当成“上传成功”（MES 实际没收到报告）

**位置**：`src/testsystem/mes.py:115-134`

```python
request = urllib.request.Request(endpoint, data=..., headers=headers, method=method)
with urllib.request.urlopen(request, timeout=..., context=ssl_context) as response:
    body = response.read(65536).decode("utf-8", errors="replace")
    if not 200 <= response.status < 300:
        raise MESUploadError(...)
```

**机制**：`urlopen` 自动跟随重定向，且 301/302 会把 POST **改写成 GET 并丢弃请求体与 Content-Type**；最终拿到对端 200，于是状态检查和 `HTTPError` 分支都不会触发。

**动态验证**（本地 HTTP 桩）：

```text
upload result: {'status': 'SUCCESS', 'response': '{"ok":"GET"}'}
server saw:    [('POST', '/redir', 18), ('GET', '/ok', 0)]
reports.mes_status = SUCCESS
```

**真实场景**：`http→https` 跳转、反向代理路径规范化 301、SSO 登录跳转。结果是报告中心显示“已上传”，无人重试，**追溯数据丢失**。

**修复建议**：使用禁用重定向的 opener（自定义 `HTTPRedirectHandler`），把任何 3xx 当作失败并保留 `Location` 便于排查；补一个重定向测试。

---

### H6. 零功能账号登录后路由守卫无限重定向，页面无法渲染

**位置**：`src/testsystem/frontend/src/router.ts:53-65` + `src/testsystem/auth.py:122-127` + `src/testsystem/frontend/src/pages/UsersPage.vue:96-106`

```ts
if (to.meta.public) return session.user ? "/" : true;      // /login：已登录 → /
if (to.meta.feature && !hasFeature(to.meta.feature)) return firstAllowedPath();
...
return first ? first.path : "/login";                      // 无任何功能 → /login
```

**机制**：管理员可在“账号权限 → 分配功能”里取消全部勾选并保存（`body: { features: [] }`）；后端 `_public_user` 对存储的 `"[]"` 判真后返回空列表。此时用户访问 `/` → 无 `production` 功能 → `firstAllowedPath()` 无匹配 → `/login`；`/login` 又因已登录跳回 `/`，形成循环。Vue Router 源码（`vue-router.mjs:1312`）连续重定向后会放弃并抛 `Infinite redirect in navigation guard`。

**影响**：该账号登录后**空白页/无法进入系统**，且没有任何提示。

**修复建议**：新增“无可用功能”提示页并让 `firstAllowedPath()` 返回它；或后端禁止保存空功能列表（空列表按角色默认处理）；前端 `firstAllowedPath` 无匹配时返回一个真实的兜底路由。

---

### H7. 流程编辑器 JSON 文本只在切换模式时同步——打开流程 B 后点“应用 JSON”会把 A 的内容写进 B

**位置**：`src/testsystem/frontend/src/pages/ScriptsPage.vue:261-263`、`openScript` 121-131、`applyJson` 265-275

```ts
watch(mode, (next) => {
  if (next === "json") jsonText.value = JSON.stringify(draft.value, null, 2);
});
```

**机制**：`jsonText` 只在 `mode` 变化时刷新。`openScript` / `createNewScript` / `duplicateScript` 替换 `draft.value` 时若已处于 JSON 模式，textarea 仍是上一份定义；而流程库列表始终可见（342-376 行）。

**复现路径**：打开流程 A → 切到 JSON → 在左侧点流程 B（`draft`/`draftId` 已变成 B，textarea 仍是 A）→ 点“应用 JSON” → `draft` 被写回 A → 保存时按 B 的 id 发 PUT，**静默覆盖 B 的定义**。

**修复建议**：在非 JSON 模式下监听 `draft` 变动同步 `jsonText`，或在 `applyJson` 前校验草稿 revision/`draftId`；切换流程时若 JSON 有未应用修改要提示。

---

### H8. `config_and_run` 默认分支漏了 `M495`，下发非法 buffer 指令

**位置**：`src/testsystem/protocols.py:1052`

```python
if params.get("leveling"):
    buffer = self._leveling_command(params, buffered=True)          # buffer M495 ...
elif params.get("z_probe"):
    buffer = f"buffer M495 X...Y...O...F..."                        # buffer M495 ...
elif params.get("scan_margin"):
    buffer = f"buffer M495 X...Y...C...D..."                        # buffer M495 ...
else:
    buffer = f"buffer X{...}Y{...}P1"                              # ← 缺少 M495
```

`do_margin`（1023 行）生成的是 `M495 X…Y…P1`，其它三个分支都是 `buffer M495 …`。仿真器对未识别的 G 代码一律回 `"ok"`（`carvera.py:670-672`），所以现有测试 `test_execute_config_and_run_starts_play` 只断言 `== "ok"`，发现不了。

**影响**：真机上不走调平/探测的 Config and Run 会收到无效指令（0x85 或超时），“配置并运行”实际未配置。

**修复建议**：改为 `buffer M495 X…Y…P1`，复用 `do_margin` 的拼装逻辑；测试改为断言实际 TX 帧内容。

---

### H9. Carvera 文件上传/下载整段传输共用一个 deadline，稍大文件必然中途超时

**位置**：`src/testsystem/protocols.py:1154`、`1170-1185`、`1207`、`1216-1235`

```python
deadline = time.monotonic() + timeout_ms / 1000
while seq < total_frames:
    self._io.write(...)
    frame = self._expect_frame({...}, deadline)   # 每帧成功后不续期
...
deadline = time.monotonic() + timeout_ms / 1000   # upload 同理
```

**机制**：`timeout_ms` 变成了**整段传输**的预算，而不是单次响应的超时。默认 `timeout_ms=2000`、串口帧长 128 B、每帧往返约 60 ms 时，约 4 帧（≈500 B 有效载荷）就会耗尽，超过约 20 KB 的文件永远传不完。

**动态验证**：仿真传输每帧加 60 ms、`file_frame_size=100`、1000 B 文件、`timeout_ms=200` → 下载 0.25 s 后、上传 0.28 s 后均报 `Carvera 设备响应超时`，而每一帧往返都远小于 200 ms。

**影响**：`play` / `config_and_run` 带 `local_path`（先上传本地 G 代码）在大文件上必然失败。

**修复建议**：每帧按 `timeout_ms` 重新计算 deadline，或拆分“单帧超时”和“总超时”两个配置。

---

## 3. 中（Medium）

### M1. 坏帧重同步会吞掉后续有效帧

- **位置**：`src/testsystem/carvera.py:204-207`
- **机制**：先 `del self._buffer[:total]` 再校验帧尾/CRC；长度字节损坏时会等待并一次性丢弃约 200 B 内的所有完整帧，与类 docstring“丢弃帧头逐字节重扫”的承诺相反。
- **验证**：损坏一帧的长度字节后追加 30 个完整帧，只解析出 12 帧，18 个有效帧被静默丢弃（`dropped=1`）。
- **建议**：帧尾/CRC 失败时只丢弃帧头 `2` 字节并重新 `find(FRAME_HEADER)`，而不是整段丢弃。

### M2. `parse_status` 对短字段无保护，抛裸 `IndexError`

- **位置**：`src/testsystem/carvera.py:249-251`（`F`）、`265-266`（`P`）
- **机制**：`result["feed"] = {"current": values[0], "target": values[1], "override": values[2]}` 未做长度判断；固件版本差异导致 `F:0.0` 这类短字段时抛 `IndexError`（`T`/`W` 等字段反而做了保护）。
- **影响**：`IndexError` 不在执行器的捕获列表 `(StepFailure, ProtocolError, OSError, ValueError)` 中，会把运行升级为系统错误；手动控制 API 也会 500。
- **验证**：`parse_status("<Idle|F:0.0>")` → `IndexError: list index out of range`。
- **建议**：统一用安全取值（缺失补 `None`），并把解析异常包装为 `ProtocolError`。

### M3. MQTT `receive()` 丢掉已经到达的响应

- **位置**：`src/testsystem/protocols.py:578-585`
- **机制**：`receive()` 进入即 `self.response_event.clear()`；`on_message` 若在 `receive()` 开始等待前已设置事件并保存 `last_response`，该响应会被丢弃。
- **影响**：受支持的 `send → sleep → receive` 动作序列（`executor.py:333-338`）对快速设备必然超时。
- **建议**：先检查 `last_response` 是否未被消费（使用序号/带锁的队列），再清事件等待。

### M4. MQTT 连接失败泄漏后台 loop 线程与连接

- **位置**：`src/testsystem/protocols.py:558-568`、`597-602`
- **机制**：`loop_start()` 在可能抛错的 `subscribe`（或缺失 `response_topic` 的 `KeyError`）之前执行；抛错后 `connected` 仍为 `False`，`close()` 跳过 `loop_stop()`/`disconnect()`。
- **影响**：反复点击“测试连接”会累积 paho 线程和 TCP 连接。
- **建议**：`except` 中显式 `loop_stop`/`disconnect`；或先 `subscribe` 再 `loop_start`。

### M5. TCP `receive()` 只 `recv` 一次且忽略 `size`

- **位置**：`src/testsystem/protocols.py:310-320`
- **机制**：TCP 是字节流，一次 `recv` 可能只拿到半包；`receive_format=decimal` 时半包直接触发 `DataCodecError`，文本模式则静默返回截断值。`protocol_definitions.py` 始终提供 `read_size`（默认 4096），所以执行器 `receive` 动作传入的 `size` 实际无效。
- **建议**：按 `size`/配置循环读到足量字节或超时；明确 `read_size` 与动作 `size` 的优先级。

### M6. v2 流程一个测试项都没执行时，报告判 FAIL 并消耗复测次数

- **位置**：`src/testsystem/executor.py:555`
- **机制**：`status = "PASS" if failed == 0 and items and not run["error"] else "FAIL"`——`items` 为空直接判 FAIL。
- **验证**：v2 流程 `condition` 为假、`then` 内是唯一 test、`else` 为空 → 运行 `FAIL`、`controls=[("condition","FALSE")]`、`summary={"total":0,"passed":0,"failed":0}`；下次扫码提示“上次测试失败，允许复测（第 2/4 次）”。
- **影响**：合法的“跳过全部测试”路径会生成失败报告，并占用复测额度，达到上限后该 SN 无法再测。
- **建议**：区分“零测试项”为独立结果（如 `SKIPPED`/无报告），或至少不消耗复测次数；报告摘要显式标注“未执行任何测试项”。

### M7. MES 并发重复上传

- **位置**：`src/testsystem/mes.py:54-65`
- **机制**：事务内只判断 `mes_status == "SUCCESS"`，第二个并发请求看到 `UPLOADING` 仍会自增次数并再次发送；网络阶段在事务外。未配置 `idempotency_header` 时没有服务端去重。
- **验证**：两个线程同时上传、1.5 s 的 MES 桩、无幂等头 → 服务端收到两次 POST，两条 `mes_upload_logs` 均为成功。
- **建议**：把 `UPLOADING` 视为进行中直接返回 409/等待；或使用 `UPDATE ... WHERE mes_status != 'UPLOADING'` 做原子占位。

### M8. 并发登记固件丢失清单项

- **位置**：`src/testsystem/flasher.py:94-96`、`60-64`
- **机制**：`load_firmware_index()` → `append` → `save_firmware_index()` 是无锁的读-改-写，且 `write_text` 是截断式写入（崩溃即损坏清单）。
- **验证**：8 个并发 `register_firmware`，磁盘上有 8 个文件，清单只登记 4 条，缺失项调用 `find_firmware` 报“固件未登记”，而两个调用方都收到成功。
- **建议**：进程内 `threading.Lock` + 原子替换写；跨进程场景改用 SQLite 存清单。

### M9. 请求级 `options.timeout_ms` 被所有烧录后端忽略

- **位置**：`src/testsystem/flasher.py:348`、`352-359`（外部工具）；J-Link 未使用；仿真器未使用
- **机制**：编译器校验 1~600000、`validate_flash_request` 规范化并保留，`docs/FIRMWARE_FLASH.md:69` 写明是“烧录总超时”，但 `ExternalToolFlasher` 只读后端配置的 `timeout_ms`（默认 120 s），`JLinkFlasher` 完全不设超时。
- **验证**：`options.timeout_ms=300` + 会 sleep 2 s 的外部命令 → 2.16 s 后仍返回 `ok=True`。
- **建议**：后端优先使用请求级 `options["timeout_ms"]`；并把 `options`（erase/verify/reset）暴露进命令模板上下文。

### M10. 测试项超时不约束单个 `sleep` / `flash` 动作

- **位置**：`src/testsystem/executor.py:298-322`
- **机制**：超时只在动作开始前检查。`sleep` 最长 60 s、`flash` 最长 600 s（`options.timeout_ms`）都可以远超 `step.timeout_ms`；若它是最后一个动作，测试项仍判 PASS。`request` 通过“剩余预算”被约束，其它动作没有。
- **建议**：为 `sleep` 截断到剩余预算并报超时；`flash` 以 `min(action 超时, 剩余预算)` 作为后端超时。

### M11. 图形画布选中路径失效后添加节点抛 `TypeError`

- **位置**：`src/testsystem/frontend/src/flow/FlowEditor.vue:59-69`、`104`；`src/testsystem/frontend/src/flow/model.ts:88-92`
- **机制**：`getAt` 是无检查遍历，越界下标返回 `undefined` 而不抛错，所以 FlowEditor 的 `try/catch` 校验形同虚设；`addFromPalette` 随后读 `selected.type` 崩溃，`duplicateSelected` 同理。
- **触发**：打开流程 → 画布选中某项 → 切“步骤列表”删除该项 → 切回画布 → 点节点库任意项：点击无反应（控制台 `Cannot read properties of undefined`）。删除中间项时更隐蔽——选中路径指向了别的节点，插入位置错误。
- **建议**：`getAt` 对越界返回 `undefined` 时由调用方判空；校验函数显式 `if (!node)` 重置选中路径。

### M12. 执行台轮询无法取消

- **位置**：`src/testsystem/frontend/src/pages/ProductionPage.vue:200-207`、`252-258`
- **机制**：`resetConsole` 只 `clearTimeout` 并清空 `run`，无法取消已发出的请求；响应回来后 `run.value` 重新赋值，第 258 行又排下一次 450 ms 轮询。
- **触发**：运行中点“清空/下一台”，刚清空的执行台几秒后带着 RUNNING 状态“复活”。运行中离开页面时，若恰有请求在途，销毁后的页面会继续每 450 ms/1.5 s 请求接口。
- **建议**：引入 `pollToken`/`AbortController`，在清空与 `onUnmounted` 时失效。

### M13. 报告弹窗响应乱序，显示错误的报告

- **位置**：`src/testsystem/frontend/src/components/ReportModal.vue:21-30`
- **机制**：`watch(modals.reportId)` 内 `Promise.all` 无请求序号/abort；后发请求先返回、先发请求后返回时，旧响应覆盖新状态。
- **触发**：点报告 A（加载中）→ 关闭 → 点报告 B；A 后返回时弹窗展示 A 的 SN、测试项与 MES 状态。
- **建议**：请求前记录 `id`，返回时 `if (id !== modals.reportId) return`。

### M14. 保存流程期间的编辑被静默丢弃

- **位置**：`src/testsystem/frontend/src/pages/ScriptsPage.vue:237-248`
- **机制**：`saving` 只禁用保存按钮，校验 + 保存往返期间画布/列表仍可编辑；第 245 行 `draft.value = clone(saved.definition)` 用服务端结果整体覆盖草稿，仍提示“已保存”。
- **建议**：保存期间禁用编辑，或在响应后做差异合并/提示“编辑已过期”。

### M15. `/api/local-files` 权限与文档不一致（工程师可遍历整机文件系统）

- **位置**：`src/testsystem/app.py:102`（规则放行 `manual/scripts/firmware/protocols`）、`665-667`（docstring 写“管理员”）
- **影响**：默认工程师角色拥有其中多个功能，可列出任意目录的名称、路径与大小；虽然不能直接读文件内容，但与 Carvera 的 `upload_file`（读本地文件）组合后可读取任意文件。
- **建议**：统一为“管理员”或明确降级为“工程师且仅限白名单目录”；同步修正注释/文档。

---

## 4. 低（Low）

| # | 问题 | 位置 | 说明 |
| --- | --- | --- | --- |
| L1 | v1 重试提示是死代码 | `src/testsystem/executor.py:493` | `attempts` 在循环头已被赋值为 `attempt`，`if attempt < attempts` 永远为假，“第 N 次失败，正在重试”从不显示（v2 的实现 `control_flow.py:175` 是正确的） |
| L2 | 超大数值触发未捕获 `OverflowError` | `src/testsystem/data_codec.py:168-178` | `float(value)` 对 `10**400` 抛 `OverflowError`（不是 `DataCodecError`），保存协议配置返回 500 而非 422；已复现 |
| L3 | 上传文件名 `..` 返回 500 | `src/testsystem/app.py:734-743` | `Path("..").name == ".."`，`staging/".."` 是目录，`write_bytes` 抛 `PermissionError`（非 `FlashError`），未被捕获；无路径穿越风险 |
| L4 | 报告不存在被映射成 502 | `src/testsystem/app.py:1210-1213` | 本地永久条件（报告已删）用 `MESUploadError` 表达，客户端按“网关错误”不断重试，应为 404 |
| L5 | “今日”指标按 UTC 日期统计 | `src/testsystem/app.py:441-445` | `substr(finished_at,1,10)` 与 UTC now 比较；东八区本地 00:00–08:00 会算到前一天（前端展示的时间本身是本地化的） |
| L6 | Inspector 子流程名未判空 | `src/testsystem/frontend/src/flow/Inspector.vue:81`、`207` | 应用 JSON 后 `subflows[currentFlow]` 可能不存在，读取 `.name` 崩溃；旁边画布横幅已用 `?.`，不一致 |
| L7 | 调试弹窗关闭后 `stop` 响应复活旧会话 | `src/testsystem/frontend/src/components/DebugModal.vue:89-98` | `command("stop", true)` 未 await，`run.value = null` 后被迟到响应重新赋值，重开弹窗看到已结束会话 |
| L8 | 报告详情的 `uploaded` 事件无监听 | `ReportModal.vue:19`、`59`；`App.vue:68` | MES 重传后报告列表的 `mes_status` / `mes_attempts` 不刷新，需手动重新查询 |
| L9 | 设备文件下拉无法逐级下钻 | `src/testsystem/frontend/src/stores/carveraFiles.ts:20-24` | 目录值无尾斜杠（后端返回的正是如此）时取到父目录，重新聚焦永远列父级，与注释“选中目录后再次聚焦可逐级进入”不符 |
| L10 | 本地文件选择器竞态 | `src/testsystem/frontend/src/components/LocalFilePicker.vue:16-23` | 无请求序号，慢响应覆盖后打开的目标目录，条目/路径与标题错位 |
| L11 | 开始测试无提交锁 | `src/testsystem/frontend/src/pages/ProductionPage.vue:234-249` | 双击/F2 连按发两个 POST，第二个被后端 409 拒绝，用户看到误导性的“工位忙” |
| L12 | 固件上传先全量读入再校验大小 | `src/testsystem/app.py:737-741` | 缺少 `Content-Length` 预检，超大请求体会先占满内存（上限 256 MB） |
| L13 | 扫码可静默改写 SN 绑定的产品型号 | `src/testsystem/app.py:964-968`、`1069-1072` | 同一 SN 用另一产品的流程扫码时，即使预检被拒（已 PASS/超次数）也会 `ON CONFLICT DO UPDATE product_model`，破坏 SN-型号绑定追溯 |
| L14 | 整数字段接受小数并静默截断 | `src/testsystem/compiler.py:140-143`、`control_compiler.py:135-139` | `count=2.9` / `max_workers=2.9` 通过编译后被 `int()` 截断为 2，无任何提示 |

---

## 5. 修复优先级建议

| 优先级 | 项目 | 理由 |
| --- | --- | --- |
| **P0** | C1 帧解析死循环 | 串口噪声即可让单工位生产彻底卡死；修复成本低（丢弃帧头重同步 + 重扫上限） |
| **P1** | H1 Modbus、H2 J-Link、H4 固件仓、H5 MES 重定向、H6 零功能导航、H7 JSON 串稿 | 属于“看起来成功/可用、实际错误”的类型，对产线数据与可操作性风险最高 |
| **P2** | H3 verify 假 PASS、H8/H9 Carvera 指令与传输、M1–M10 后端健壮性 | 影响真实硬件路径与报告可信度 |
| **P3** | 前端竞态/陈旧状态类（M11–M15、低危列表） | 不影响数据正确性，但影响操作信心与排障效率 |

建议修复顺序：**C1 → H1/H2（可选硬件路径整体不可用）→ H4/H5（数据完整性）→ H6/H7（前端数据损坏）→ 其余**。

---

## 6. 测试补强建议

现有 124 个用例全部通过，但下列问题均未被覆盖，建议补充：

**后端**
1. `FrameParser` 坏帧 fuzz：长度 0/2/0xFFFF/8193、帧尾错误、CRC 错误、粘包/拆包、坏帧后紧跟有效帧；断言 `feed()` 在有界时间内返回。
2. Modbus：用 mock client 断言调用关键字参数（`device_id` vs `slave`），避免锁定的库升级后静默失效。
3. J-Link：用 stub `pylink` 断言 `set_tif` 使用属性访问，并验证失败时句柄被关闭。
4. MES：3xx 重定向必须判失败；并发两次 upload 只允许一次真实发送（或幂等头存在）。
5. 固件仓：`name == firmware.json` 被拒绝；并发登记后清单包含全部条目；清单损坏时接口返回可读错误而非 500。
6. v2 控制流：`condition` 全不命中、`while` 打满 `max_iterations`、零测试项运行的报告状态与复测计数。
7. `options.timeout_ms` 真正生效（外部工具/J-Link）；`sleep`/`flash` 受 step 超时约束。

**前端**
8. 路由守卫：零功能账号、管理员访问非管理页、登录态访问 `/login`。
9. `ScriptsPage`：JSON 模式下切换流程后“应用 JSON”的行为。
10. `FlowEditor`：删除选中项后从节点库添加节点不崩溃。
11. 轮询/弹窗竞态：清空执行台后不再刷新；快速切换报告只显示最新一份。

---

## 7. 复核后未发现问题的部分

以下区域做了重点核对，未发现可复现缺陷，供后续回归参考：

- **CRC16 与帧格式**：`xmodem=0x31C3`、`ccitt-false=0x29B1`、`modbus=0x4B37`、`arc=0xBB3D` 与参考向量一致；帧头/长度/类型/CRC/帧尾布局自洽。
- **`data_codec.py`**：缩放、舍入、有/无符号、字节序、偏移/截取与配置预检（除 L2 的超大数值边界外）逻辑正确。
- **`protocol_definitions.py`**：字段定义与各驱动读取的配置键一致。
- **鉴权与 SQL**：PBKDF2 加盐、`hmac.compare_digest`、HMAC 签名令牌、`exp`/`session_version` 校验、功能按请求实时读取；MES/主数据 SQL 全部参数化，表名/列名走白名单；未发现越权或注入路径。
- **模板替换**：`render_template` 对整串占位符保留原始 JSON 类型，嵌入字符串时全量替换；`_split_command` 正确处理带空格和反斜杠的 Windows 路径。
- **`utils.py` / `database.py` 主体**：事务使用 `BEGIN IMMEDIATE`、WAL、外键与唯一索引兜底符合设计；迁移脚本可重复执行。

---

## 8. 复现记录摘要

| 编号 | 复现方式 | 关键结果 |
| --- | --- | --- |
| C1 | 线程中 `FrameParser.feed(b"\x86\x68\x00\x00")` | 2 s 内 `dropped≈1.2e6`，线程不返回 |
| C1 | 仿真传输 + `file_frame_size=9000` + 18 KB 文件 `upload_file` | 4 s 后线程仍存活 |
| H1 | `inspect.signature(ModbusTcpClient.read_holding_registers)` | 参数为 `device_id`，无 `slave` |
| H2 | `pylink.enums.JLinkInterfaces["SWD"]` | `TypeError: not subscriptable`；`.SWD == 1` |
| H4 | 隔离数据目录 TestClient 上传 `name=firmware.json` | 索引被覆盖；`GET /api/firmware` → 500 |
| H5 | 本地 HTTP 桩返回 301 → `/ok` | POST 被改写成无 body 的 GET，报告记 `SUCCESS` |
| H8 | stub IO 捕获 TX 帧 | 默认分支发出 `buffer X-5Y-3P1`（缺 `M495`） |
| H9 | 仿真传输每帧 +60 ms、`timeout_ms=200` | 0.25 s 后报“设备响应超时” |
| M2 | `parse_status("<Idle|F:0.0>")` | `IndexError` |
| M6 | v2 条件为假、唯一 test 在 then | `status=FAIL`、`total=0`、消耗 1 次复测 |
| M8 | 8 线程并发 `register_firmware` | 清单缺 4 条，无报错 |
| H6 | 阅读 `vue-router.mjs` 守卫实现 | 连续重定向后抛 `Infinite redirect in navigation guard` |
| L2 | `validate_codec_config({"receive_offset": 10**400})` | 未捕获 `OverflowError` |

---

*本报告由静态审阅 + 动态复现得出；所有复现均在隔离目录/临时脚本中完成，未修改仓库源码。*
