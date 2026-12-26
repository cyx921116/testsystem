<!-- {'PASS': 1259, 'FAIL': 47} 失败 47 -->
| 用例 | 标题 | 实际（截断） |
|---|---|---|
| AGE-082 | PASS 轮次详情接口可用（docs/API.md 称通过轮也带明细） | 200 steps=None（源码只对非 PASS 轮保存明细） |
| AUTH-002 | login-hints 初始提示 admin/operator（仍在用初始密码） | 200 {'quick_fill': False, 'accounts': []} |
| AUTH-084 | admin 改密后 login-hints 中 admin 消失，operator（未改密）仍在 | 200 {'quick_fill': False, 'accounts': []} |
| FLS-004 | 重名上传覆盖旧条目（源码 register_firmware 语义） | 201 [{'id': 'fw_96ce95be06d248e4b1d71f347862a78c', 'name': 'bb_fw_a.bin', 'version': '1.0.0', 'product_model': '', 'component': '', 'description': '', |
| FLS-028 | 篡改固件文件后 verify 失败（校验和不匹配） | 200 固件 bb_fw_a.bin（v2.0.0）校验通过，SHA-256 与登记一致 |
| FLS-097 | execute version 返回仿真固件版本 | 200 {'ok': True, 'operation': 'version', 'result': '0.0.13.0.0.9'} |
| FLS-103 | play 不存在文件拒绝 422（设备拒绝执行） | 422 设备返回错误：Error:open file failed[P0] |
| FLS-149 | 真实硬件烧录后端联机烧录（jlink/esptool/pyocd/flashmagic/forge_writer/cc2530） | 无真实硬件与厂商工具环境，无法联机烧录；已用 simulator 仿真后端覆盖任务全流程，并用 flasher/test 验证各硬件后端探测路径的明确不可用应答（不 500） |
| VAL-009 | timeout_ms 0/负/超大(300001) 均 422 | 0->422; -1->422; 300001->201 |
| COMM-029 | carvera 内置信号目录 80 个 | HTTP 200, n=83 |
| HCS-055 | 登记维修：report_no 自动带出产品/工站/流程 | 422 {'detail': '不良代码 VOLT 不在字典里，请先在「不良代码」里维护，或清空该字段'} |
| HCS-056 | 维修 CRUD + 列表过滤 | 422/422/422/422/422/0 |
| HCS-060 | 故障码字典：列表/小写转大写 / 在用编码保留 | 200/200 ['SOLDER', 'VOLT'] / 200 kept=[] |
| HCS-063 | 维修联动：报告状态不被改写，看板 manual 计数 | FAIL manual=0 |
| HCS-064 | SN 全链路追溯（测试+维修+时间线；复测 SN 两次测试） | 200 {'tests': 1, 'passed': 0, 'failed': 1, 'first_status': 'FAIL', 'last_status': 'FAIL', 'first_pass': False, 'rework': True, 'fixed': False, 'scans' |
| HUB-015 | 通用码生成、错误码 403、占用工站 409 | 通用码接入已被占用工站（异设备）→ 409 station_taken（期望 HTTP 409，实际 HTTP 200 / body={"token": "7WTXf2i6bcJicM8_1v9CtYv9YEi4aKmVBv9krHn8yMI", "device": {"id": 3, "stati |
| HUB-018 | 专属码首次使用顶替原设备、旧 token 失效 | 被顶替设备旧 token → 401（期望 HTTP 401，实际 HTTP 200 / body={"hub_version": "0.15.0", "station_code": "BB-OPEN-01", "site_code": "default", "device_id": "bbopen |
| HUB-029 | 手动创建设备与重复/非法工站拒绝 | 重复创建设备 → 409（期望 HTTP 409，实际 HTTP 201 / body={"device": {"id": 9, "station_code": "BB-MAN-01", "site_code": "default", "name": "", "device_id": "", "ap |
| HUB-048 | 设备停用拒上行、启用恢复 | 停用设备（期望 HTTP 200，实际 HTTP 409 / body={"detail": "工站 BB-MAN-01 下有多台终端设备，请指定要操作的那一台（device_id）"}）；停用后设备 token 上行 → 401（期望 HTTP 401，实际 HTTP 200 / body={"o |
| HUB-049 | token 重置：旧 token 失效、新 token 重新绑定 | 重置 token → 200 新 token（期望 HTTP 200，实际 HTTP 409 / body={"detail": "工站 BB-MAN-01 下有多台终端设备，请指定要操作的那一台（device_id）"}）；重置后旧 token → 401（期望 HTTP 401，实际 HTTP  |
| HUB-050 | uplink/master 设备 token 403、无 token 401 | uplink/master 普通设备 token → 403（期望 HTTP 403，实际 HTTP 401 / body={"detail": "缺少设备 token（Authorization: Bearer ...）"}） |
| HUB-053 | 上行工站校验：未知 409 station_missing、空白 422 | 上行工站不在主数据 → 409 station_missing（期望 HTTP 409，实际 HTTP 401 / body={"detail": "缺少设备 token（Authorization: Bearer ...）"}）；上行工站为空白 → 422（期望 HTTP 422，实际 HTTP  |
| HUB-057 | v1 push：新产品、同内容幂等、版本过期 409 带 remote | 终端推送新产品 → 200 带 revision（期望 HTTP 200，实际 HTTP 401 / body={"detail": "缺少设备 token（Authorization: Bearer ...）"}）；同内容重复推送幂等（revision 不变）（期望 HTTP 200，实际 HTT |
| HUB-058 | v1 push 边界：entity=firmware、key 空/121 | push entity=firmware → 422（协议仅 product/station/flow）（期望 HTTP 422，实际 HTTP 401 / body={"detail": "缺少设备 token（Authorization: Bearer ...）"}）；push key 空 →  |
| HUB-059 | v1 push 按正确 base_revision 删除 | 按正确 base_revision 删除 → 200（期望 HTTP 200，实际 HTTP 401 / body={"detail": "缺少设备 token（Authorization: Bearer ...）"}） |
| HUB-060 | changes 全量/增量与 since/limit/wait 边界 | changes since=0 全量拉取（期望 HTTP 200，实际 HTTP 401 / body={"detail": "缺少设备 token（Authorization: Bearer ...）"}）；changes since=latest → 空（期望 HTTP 200，实际 HTTP  |
| HUB-061 | 长轮询 wait 期间新变更立即唤醒 | 长轮询 wait 期间有新变更立即唤醒（期望 200 且 <6s 返回含 BB-WAKE 的变更，实际 status=401 elapsed=0.02s） |
| HUB-085 | v1 下载固件内容哈希一致与 401/404 | 设备下载固件内容与哈希一致（期望 200 且内容/sha256/size 一致，实际 HTTP 401 len=? sha=None）；下载不存在的固件 → 404（期望 HTTP 404，实际 HTTP 401 / body={"detail": "缺少设备 token（Authorization |
| MC-007 | 开放接入同 station_code 第二台 → 409 station_taken（不顶替） | 第二台占用同工站 → 409（期望 HTTP 409，实际 HTTP 200 / body={"token": "FX-qUcOBxLCBAw1GoK5aichSlAFGav1VbryPStyoA4c", "device": {"id": 2, "station_code": "MC-P1", "s |
| MC-012 | 通用码接入已被占用工站（异设备）→ 409 不顶替 | 通用码抢占用工站 → 409（期望 HTTP 409，实际 HTTP 200 / body={"token": "fZXU4Xj2AB3KUgY3_tBnSgQcU7AM7It86GdXv28f4YQ", "device": {"id": 8, "station_code": "MC-P2", "s |
| MC-013 | 专属码首次使用顶替原终端、旧 token 立即失效 | 被顶替旧 token 握手 → 401（期望 HTTP 401，实际 HTTP 200 / body={"hub_version": "0.15.0", "station_code": "MC-P1", "site_code": "default", "device_id": "mcp1dev01" |
| MC-027 | 三真实终端经各自 station_id 接入 Hub（open/code），设备列表共 9 台 | Hub 设备列表共 9 台（期望 9，实际 12） |
| MC-040 | 不同工站相同 run_id（不同报告号）应按 (station,run_id) 各自留档 | 跨工站同 run_id 各自留档不报错（期望 200 且两 SN 各 1 份，实际 HTTP 409 SH1=1 SH2=0） |
| MC-058 | scan/audit 同 local_id 跨工站不合并（工站前缀键） | 同 batch_id 三工站各一行（工站前缀）（期望 3 工站，实际 0 行） |
| MC-060 | Hub 停用 T2 → ingest/handshake 401，历史数据保留 | 停用 MC-P2（期望 HTTP 200，实际 HTTP 409 / body={"detail": "工站 MC-P2 下有多台终端设备，请指定要操作的那一台（device_id）"}）；停用后 ingest → 401（期望 HTTP 401，实际 HTTP 200 / body={"ok":  |
| MC-061 | 停用终端自助接入 403；启用后 ingest 恢复 | 停用终端接入 → 403（期望 HTTP 403，实际 HTTP 200 / body={"token": "JmN89AEGkS6b0EfsZwUrYteFwBmWxfXjNK4CwUttOt0", "device": {"id": 3, "station_code": "MC-P2", "sit |
| MC-066 | 设备总数 9、主数据产品/流程/工站计数一致 | 设备总数 9（期望 9，实际 12） |
| RG-001 | 驱动脚本异常中断 | AssertionError: 终端未拉到 Hub 产品 RG-PROD |
| RUN-090 | 新增本地产品 | 201 {'code': 'BB-PROD', 'name': '黑盒产品', 'spec': 'BB-1', 'description': '', 'source': 'local', 'enabled': True, 'synced_at': None, 'updated_at': '2026- |
| RUN-103 | HTTP 模式同步（本地桩 MES）：按 items_path/field_map 拉取 | 200 {'products': {'total': 1, 'added': 1, 'updated': 0, 'disabled': 25, 'synced_at': '2026-12-26T00:43:18.311Z'}, 'stations': {'total': 1, 'added': 1, |
| RUN-107 | 删除被流程引用的产品：删除放行，但再保存流程被主数据校验拦截 | del=409 save=200 {'id': 16, 'name': '黑盒-引用产品流程', 'product_model': 'BB-REF', 'station_code': '', 'version': 2, 'enabled': True, 'step_count': 2, 'uid': |
| SC-065 | t2 删报告 → 回收站状态同步到 Hub；restore → 恢复 | 组内没有任何断言被执行（可能中途异常） |
| SC-066 | 驱动脚本异常中断 | StopIteration:  |
| SD-031 | t2 预检放行：SN_TRACE/SN_CROSS/SN_B（跨站同 SN 本地独立判定） | [False, False, True] |
| SM-055 | 撤销预置（无 TESTSYSTEM_CONFIG 重启）：managed 清空，页面恢复可改 | managed 清空（期望 managed 为空，实际 managed=['discovery']） |
| SM-068 | 两终端并发改同一产品：先推者赢，后推者 409 服务端为准 | t2 服务端为准覆盖本地（期望 name=T1改，实际 name=T2改） |
| SM-070 | 第二产品冲突 discard 处理：冲突清零，Hub 权威不变 | Hub 权威名不变（期望 Hub=T1改二，实际 被改） |
