# 业务黑盒用例与未命中接口

2026-12-30 · Pilot 0.17.7 · [阅读复测报告](PRODUCTION_QA.md) · [架构与放行标准](PRODUCTION_ARCHITECTURE.md)

按模块内用例编号对照执行脚本。以下保留用例标题、预期、边界标记和最终结果，省略原始响应、凭证和运行日志。模拟组件的范围见复测报告。PASS 包括按预期拒绝操作的反向用例。SKIP 未计入通过。

## 模块索引

| 业务 | 可执行脚本 | 通过 / 总数 | 边界 | 跳过 |
|---|---|---:|---:|---:|
| [老化通道与任务](#aging) | [test_aging.py](../blackbox_test/scripts/test_aging.py) | 159 / 159 | 87 | 0 |
| [账户、权限和系统管理](#auth_sys) | [test_auth_sys.py](../blackbox_test/scripts/test_auth_sys.py) | 127 / 127 | 54 | 0 |
| [烧录与固件](#flash_fw) | [test_flash_fw.py](../blackbox_test/scripts/test_flash_fw.py) | 150 / 151 | 89 | 1 |
| [流程编排与通讯](#flows_comm) | [test_flows_comm.py](../blackbox_test/scripts/test_flows_comm.py) | 169 / 169 | 107 | 0 |
| [厂内与跨站汇总](#hub_aggregation) | [test_hub_aggregation.py](../blackbox_test/scripts/test_hub_aggregation.py) | 70 / 70 | 22 | 0 |
| [厂内控制台](#hub_console) | [test_hub_console.py](../blackbox_test/scripts/test_hub_console.py) | 110 / 110 | 54 | 0 |
| [厂内服务边界条件](#hub_edge) | [test_hub_edge.py](../blackbox_test/scripts/test_hub_edge.py) | 90 / 90 | 29 | 0 |
| [多终端冲突](#multi_conflict) | [test_multi_conflict.py](../blackbox_test/scripts/test_multi_conflict.py) | 71 / 71 | 7 | 0 |
| [历史缺陷回归](#regression) | [test_regression.py](../blackbox_test/scripts/test_regression.py) | 72 / 72 | 46 | 0 |
| [开测、报告与 MES](#runs_reports) | [test_runs_reports.py](../blackbox_test/scripts/test_runs_reports.py) | 108 / 108 | 56 | 0 |
| [三端同步链路](#sync_chain) | [test_sync_chain.py](../blackbox_test/scripts/test_sync_chain.py) | 79 / 79 | 9 | 0 |
| [业务数据同步](#sync_data) | [test_sync_data.py](../blackbox_test/scripts/test_sync_data.py) | 91 / 91 | 9 | 0 |
| [主数据发布与冲突](#sync_master) | [test_sync_master.py](../blackbox_test/scripts/test_sync_master.py) | 75 / 75 | 23 | 0 |
| [终端调试、备份与恢复](#terminal_deep) | [test_terminal_deep.py](../blackbox_test/scripts/test_terminal_deep.py) | 76 / 76 | 28 | 0 |
| **合计** | 14 组 | **1447 / 1448** | **620** | **1** |

## 未命中的 HTTP 操作

按角色、方法、路由模板计数，限上表 14 组脚本直接记录的请求。浏览器操作、服务间后台请求以及 pytest 不在这个统计里。表内项目仍需按场景补测，命中也不等同于验证了所有分支。

### 终端 · 26 项

```text
DELETE /api/firmware/components/{name}
DELETE /api/update/leftovers
DELETE /api/update/local
GET /api/firmware/components
GET /api/flash-bench
GET /api/manual/carvera/files
GET /api/manual/carvera/state
GET /api/scripts/{script_id}/export-table
GET /api/update/status
POST /api/camera-inspect-frame
POST /api/firmware/components
POST /api/firmware/{entry_id}/activate
POST /api/manual/carvera/files/upload
POST /api/manual/carvera/polling
POST /api/manual/carvera/refresh
POST /api/scripts/export-table
POST /api/scripts/{script_id}/move
POST /api/test-runs/{run_id}/jog
POST /api/test-runs/{run_id}/stop
POST /api/update/check
POST /api/update/install
POST /api/update/upload
PUT /api/aging/jobs/{job_id}/channels/{channel_no}/endpoint
PUT /api/firmware/components/{name}
PUT /api/flash-bench
PUT /api/update/config
```

### 厂内 Hub · 39 项

```text
DELETE /api/firmware/components/{name}
DELETE /api/hub/backup/{name}
DELETE /api/hub/terminal-users/{username}
DELETE /api/update/leftovers
DELETE /api/v1/firmware/{name}
GET /api/firmware/components
GET /api/hub/backup
GET /api/hub/backup/{name}/download
GET /api/hub/stats/camera
GET /api/hub/terminal-user-features
GET /api/hub/terminal-users
GET /api/reports/{report_no}/attachments/{filename}
GET /api/reports/{report_no}/images/{filename}
GET /api/scripts/{script_id}/export-table
GET /api/v1/firmware/{name}/manifest
GET /api/v1/master/terminal-users
GET /api/v1/update/download/{package_id}
GET /api/v1/update/latest
POST /api/comm/frame-preview
POST /api/firmware/components
POST /api/firmware/{entry_id}/activate
POST /api/hub/backup
POST /api/hub/maintenance/purge
POST /api/hub/terminal-users
POST /api/scripts/export-table
POST /api/scripts/{script_id}/move
POST /api/update/github/pull
POST /api/update/install-self
POST /api/update/upload
POST /api/v1/firmware/activate-sha
POST /api/v1/firmware/upload
POST /api/v1/sn-guard/check
POST /api/v1/sn-guard/claim
POST /api/v1/sn-guard/release
POST /api/v1/sn-guard/renew
PUT /api/firmware/components/{name}
PUT /api/hub/terminal-users/{username}/enabled
PUT /api/hub/terminal-users/{username}/features
PUT /api/hub/terminal-users/{username}/password
```

### 云端 · 83 项

```text
DELETE /api/auth/users/{username}
DELETE /api/comm-items/{name}
DELETE /api/mes/products/{code}
DELETE /api/mes/stations/{code}
DELETE /api/repairs/{repair_id}
DELETE /api/reports/{report_no}
DELETE /api/reports/{report_no}/purge
DELETE /api/scripts/{script_id}
DELETE /api/update/leftovers
DELETE /api/update/{platform}
GET /api/auth/features
GET /api/auth/login-hints
GET /api/auth/me
GET /api/auth/users
GET /api/comm-items
GET /api/health
GET /api/hub/audit
GET /api/hub/batches
GET /api/hub/dashboard/settings
GET /api/hub/master
GET /api/hub/reports/{report_no}/download
GET /api/hub/stats/aging/metrics
GET /api/hub/stats/audit
GET /api/hub/stats/camera
GET /api/hub/stats/flash
GET /api/hub/stats/items
GET /api/hub/stats/stations
GET /api/mes/products
GET /api/mes/stations
GET /api/repair-codes
GET /api/repairs
GET /api/repairs/{repair_id}
GET /api/reports/{report_no}/attachments/{filename}
GET /api/reports/{report_no}/download
GET /api/reports/{report_no}/images/{filename}
GET /api/scripts
GET /api/scripts/import-table/template
GET /api/scripts/{script_id}
GET /api/scripts/{script_id}/distribution
GET /api/scripts/{script_id}/export-table
GET /api/update
GET /api/update/github/config
GET /api/v1/master/changes
GET /api/v1/master/terminal-users
POST /api/auth/logout
POST /api/auth/password
POST /api/comm-items
POST /api/comm/frame-preview
POST /api/mes/stations
POST /api/reports/empty-trash
POST /api/reports/{report_no}/restore
POST /api/scripts
POST /api/scripts/export-table
POST /api/scripts/import-table
POST /api/scripts/validate
POST /api/scripts/{script_id}/disable
POST /api/scripts/{script_id}/draft/discard
POST /api/scripts/{script_id}/enable
POST /api/scripts/{script_id}/move
POST /api/scripts/{script_id}/publish
POST /api/update/github/pull
POST /api/update/install-self
POST /api/update/upload
POST /api/v1/enroll
POST /api/v1/handshake
POST /api/v1/ingest/aging
POST /api/v1/ingest/audit
POST /api/v1/ingest/flash
POST /api/v1/ingest/report-state
POST /api/v1/ingest/scan
POST /api/v1/master/push
POST /api/v1/status
PUT /api/auth/users/{username}/enabled
PUT /api/auth/users/{username}/features
PUT /api/auth/users/{username}/password
PUT /api/comm-items/{name}
PUT /api/hub/dashboard/settings
PUT /api/mes/products/{code}
PUT /api/mes/stations/{code}
PUT /api/repair-codes
PUT /api/repairs/{repair_id}
PUT /api/scripts/{script_id}
PUT /api/update/github/config
```

## aging

老化通道与任务 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_aging.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| AGE-001 | 创建任务 channels=1（下界合法） | 201 且 1 个通道 | 边界 | PASS |
| AGE-002 | 创建任务 channels=64（上界合法） | 201 且 64 个通道 | 边界 | PASS |
| AGE-003 | 创建任务 channels=0 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-004 | 创建任务 channels=65 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-005 | 创建任务 channels=-1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-006 | 创建任务 channels=2.5 非整数拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-007 | 创建任务 channels=true 布尔应拒绝 | 422（布尔不是合法通道数） | 边界 | PASS |
| AGE-008 | 创建任务 name 空串拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-009 | 创建任务 name 64 字符（上界合法） | 201 | 边界 | PASS |
| AGE-010 | 创建任务 name 65 字符拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-011 | 创建任务 name 全空白拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-012 | 创建任务 重名行为（文档无唯一性约束，允许） | 201（系统未约束任务名唯一） | 常规 | PASS |
| AGE-013 | 创建任务 script_id 不存在 404 | HTTP 404 且错误信息含「不存在」 | 边界 | PASS |
| AGE-014 | 创建任务 引用已停用流程 404 | HTTP 404 且错误信息含「停用」 | 边界 | PASS |
| AGE-015 | config interval_s=0 拒绝（下限 1） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-016 | config interval_s=-1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-017 | config interval_s=1（下界合法） | 201 | 边界 | PASS |
| AGE-018 | config interval_s=3600（上界合法） | 201 | 边界 | PASS |
| AGE-019 | config interval_s=3601 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-020 | config duration_minutes=-1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-021 | config duration_minutes=525600（上界合法） | 201 | 边界 | PASS |
| AGE-022 | config duration_minutes=525601 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-023 | config duration_minutes=0.5 非整数拒绝（单位为分钟整数） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-024 | config max_cycles=-1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-025 | config max_cycles=1e8（上界合法） | 201 | 边界 | PASS |
| AGE-026 | config max_cycles=1e8+1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-027 | config max_cycles=1.5 非整数拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-028 | config fail_policy 非法值拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-029 | config fail_limit=-1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-030 | config fail_limit=1e6（上界合法） | 201 | 边界 | PASS |
| AGE-031 | config fail_limit=1e6+1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-032 | config metrics 33 个拒绝（上限 32） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-033 | config metrics 非法变量名拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-034 | stop_conditions mode 非法拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-035 | stop_conditions cycles=0 拒绝（下限 1） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-036 | stop_conditions 9 条规则拒绝（上限 8） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-037 | stop_conditions 规则方向非法拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-038 | stop_conditions 阈值 NaN 拒绝 | HTTP 422 且错误信息含「有效数字」 | 边界 | PASS |
| AGE-039 | stop_conditions 变量名非法拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-040 | flow-preview 步骤式流程 supported=true 且给出变量候选 | supported=true，steps=2，variables 含 voltage/temp | 常规 | PASS |
| AGE-041 | flow-preview TCP 流程给出通讯项清单 | comms 含 TCP 通讯项 | 常规 | PASS |
| AGE-042 | flow-preview 含 condition 控制节点的流程拒绝且信息明确 | supported=false 且 message 含「顺序」 | 常规 | PASS |
| AGE-043 | flow-preview 含 loop 控制节点的流程拒绝且信息明确 | supported=false 且 message 含「顺序」 | 常规 | PASS |
| AGE-044 | flow-preview 含 parallel 控制节点的流程拒绝且信息明确 | supported=false 且 message 含「顺序」 | 常规 | PASS |
| AGE-045 | flow-preview 含 subflow 控制节点的流程拒绝且信息明确 | supported=false 且 message 含「顺序」 | 常规 | PASS |
| AGE-046 | flow-preview 含人工确认的流程拒绝 | supported=false 且 message 含「人工确认」 | 常规 | PASS |
| AGE-047 | flow-preview 含人工输入的流程拒绝 | supported=false 且 message 含「人工输入」 | 常规 | PASS |
| AGE-048 | flow-preview 含烧录动作的流程拒绝 | supported=false 且 message 含「烧录」 | 常规 | PASS |
| AGE-049 | flow-preview v2 纯测试节点顺序流程可用 | supported=true | 常规 | PASS |
| AGE-050 | flow-preview 流程不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-051 | 创建任务引用含控制节点的流程 422 | HTTP 422 且错误信息含「顺序」 | 边界 | PASS |
| AGE-052 | 追加通道 60+4=64（达上界合法） | 200 且 64 通道 | 边界 | PASS |
| AGE-053 | 追加通道 64+1 超上界拒绝 | HTTP 422 且错误信息含「64」 | 边界 | PASS |
| AGE-054 | 追加通道 count=0 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-055 | 追加通道 count=65 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-056 | 追加通道 count=-1 拒绝 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-057 | 删除空闲通道 64 成功且其余编号不变 | 200，63 个通道编号 1&#126;63 | 常规 | PASS |
| AGE-058 | 删除不存在的通道 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-059 | PUT comm 合法映射（simulator→仿真-坏） | 200 且映射生效 | 常规 | PASS |
| AGE-060 | PUT comm 引用流程里不存在的通讯项 422 | HTTP 422 且错误信息含「没有用到」 | 边界 | PASS |
| AGE-061 | PUT comm 目标类型不一致 422 | HTTP 422 且错误信息含「类型」 | 边界 | PASS |
| AGE-062 | PUT comm 目标通讯项不存在 422 | HTTP 422 且错误信息含「不存在」 | 边界 | PASS |
| AGE-063 | PUT script 通道另选流程固化快照（custom=true） | 200 且 flow.custom=true | 常规 | PASS |
| AGE-064 | 已另选流程的通道在原流程停用后仍可启动执行（快照不受影响） | 启动成功，按快照跑 1 轮后 FAIL（必失败流程） | 常规 | PASS |
| AGE-065 | PUT script null 清除另选回到跟随任务 | custom=false | 常规 | PASS |
| AGE-066 | PUT script 流程不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-067 | PUT script 含人工确认的流程 422 | HTTP 422 且错误信息含「人工确认」 | 边界 | PASS |
| AGE-068 | 启动通道（不扫码、不限轮次）进入 RUNNING | RUNNING | 常规 | PASS |
| AGE-069 | 运行中通道 PUT comm 409 | HTTP 409 且错误信息含「运行」 | 边界 | PASS |
| AGE-070 | 运行中通道 PUT script 409 | HTTP 409 且错误信息含「运行」 | 边界 | PASS |
| AGE-071 | 运行中通道 reset 409 | HTTP 409 且错误信息含「运行」 | 边界 | PASS |
| AGE-072 | 运行中通道 delete 409 | HTTP 409 且有明确错误信息 | 边界 | PASS |
| AGE-073 | 运行中通道重复 start 409 | HTTP 409 且错误信息含「运行」 | 边界 | PASS |
| AGE-074 | 运行中任务 delete 409 | HTTP 409 且错误信息含「停止」 | 边界 | PASS |
| AGE-075 | 启动不存在的通道 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-076 | stop 后通道 STOPPED | STOPPED | 常规 | PASS |
| AGE-077 | 删除已有轮次记录的通道 409（须先清空） | HTTP 409 且错误信息含「清空」 | 边界 | PASS |
| AGE-078 | reset 清零统计回到 IDLE 且轮次记录保留 | IDLE/计数 0/SN 解绑，cycles 记录不删 | 常规 | PASS |
| AGE-079 | reset 后通道可删除 | 200 且通道 1 移除 | 常规 | PASS |
| AGE-080 | max_cycles=3 跑满自动停 PASS，计数 3/3/0 | PASS，cycle=3 pass=3 fail=0 | 常规 | PASS |
| AGE-081 | cycles 列表逐轮记录（3 轮、编号 1&#126;3、含监控数值） | total=3，cycle_no=1,2,3，values 非空 | 常规 | PASS |
| AGE-082 | PASS 轮次详情 200：values 非空、steps=null（通过轮只存监控值，现行设计） | 200，status=PASS，values 非空，steps 为 null（aging._record_cycle：status=PASS 不存 steps_json） | 常规 | PASS |
| AGE-083 | 轮次详情不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-084 | cycles status 非法 422 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-085 | cycles limit=0 422 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-086 | cycles limit/offset 分页生效 | items=1 total=3 | 常规 | PASS |
| AGE-087 | 必失败流程 fail_policy=stop 第 1 轮失败即停 | FAIL，1 轮，first_fail_cycle=1 | 常规 | PASS |
| AGE-088 | 失败轮详情含测试项明细与断言 | steps[0] FAIL 且 assertions 非空 | 常规 | PASS |
| AGE-089 | fail_policy=continue 跑满 4 轮，最终 FAIL（失败 4 轮） | FAIL，4 轮全失败，消息含老化完成 | 常规 | PASS |
| AGE-090 | fail_limit=2 失败达上限提前停 | FAIL，fail=2，消息含上限 2 | 边界 | PASS |
| AGE-091 | fail_limit=1（下界）首轮失败即停 | fail=1，消息含上限 1 | 边界 | PASS |
| AGE-092 | fail_policy=stop 时 fail_limit 不生效（首轮即停） | fail=1，消息为第 1 轮失败 | 常规 | PASS |
| AGE-093 | max_cycles=1（下界）恰好 1 轮 | PASS，1 轮 | 边界 | PASS |
| AGE-094 | 同任务两通道各用坏/好通讯项：ch1 FAIL ch2 PASS 互不影响 | ch1 FAIL，ch2 PASS 2 轮 | 常规 | PASS |
| AGE-095 | 停止条件：单变量 voltage≤10 实测 9.9 首轮触发，PASS 提前结束 | PASS，1 轮，消息含停止条件满足/实测 9.9 | 常规 | PASS |
| AGE-096 | 触发轮监控数值入库（values.voltage=9.9） | voltage=9.9 | 常规 | PASS |
| AGE-097 | 停止条件不达标（voltage≥100 实测 12.3）跑满 3 轮正常完成 | PASS，3 轮，老化完成 | 边界 | PASS |
| AGE-098 | mode=all 仅一条达标不触发，跑满 3 轮 | PASS，3 轮 | 常规 | PASS |
| AGE-099 | mode=all 两条全达标首轮触发，消息含两条规则实测值 | PASS，1 轮，消息含 voltage 与 temp | 常规 | PASS |
| AGE-100 | mode=any 一条达标即触发 | PASS，1 轮 | 常规 | PASS |
| AGE-101 | 连续 2 轮满足才停（值 15,5,5 → 第 3 轮触发，消息含连续 2 轮） | PASS，3 轮，连续 2 轮 | 边界 | PASS |
| AGE-102 | 瞬时抖动（15,5,15,5,15）连续 2 轮条件不触发，跑满 5 轮 | PASS，5 轮，老化完成 | 边界 | PASS |
| AGE-103 | cycles=1（下界）首次达标即停（第 2 轮值 5） | PASS，2 轮 | 边界 | PASS |
| AGE-104 | 失败轮满足停止条件仍判 FAIL（不把失败洗白成正常结束） | FAIL，消息含停止条件与失败 | 常规 | PASS |
| AGE-105 | start-all 启动全部空闲通道 | started=[1,2,3] | 常规 | PASS |
| AGE-106 | 全运行中再 start-all：started 为空 | started=[] | 常规 | PASS |
| AGE-107 | stop-all 停止全部运行通道 | 3 通道均 STOPPED | 常规 | PASS |
| AGE-108 | 无运行通道再 stop-all 幂等 200 | 200 状态不变 | 常规 | PASS |
| AGE-109 | 扫码模式未绑 SN：start-all 全部跳过并说明原因 | started=[]，skipped 2 条含 SN 提示 | 常规 | PASS |
| AGE-110 | start-all 任务不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-111 | stop-all 任务不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-112 | 扫码模式未绑 SN 直接 start 409 | HTTP 409 且错误信息含「SN」 | 边界 | PASS |
| AGE-113 | scan 自动上第一个空闲通道并启动 | ch1 绑定 SN 且 RUNNING | 常规 | PASS |
| AGE-114 | scan 正在老化的 SN 409 | HTTP 409 且错误信息含「正在通道」 | 边界 | PASS |
| AGE-115 | scan 第二个 SN 上通道 2 | ch2 绑定 sn2 | 常规 | PASS |
| AGE-116 | scan 无空闲通道 409 | HTTP 409 且错误信息含「空闲」 | 边界 | PASS |
| AGE-117 | scan SN 格式不符 422 | HTTP 422 且错误信息含「格式」 | 边界 | PASS |
| AGE-118 | bind_sn 格式不符 422 | HTTP 422 且错误信息含「格式」 | 边界 | PASS |
| AGE-119 | scan 已停止通道的同一 SN 视为继续老化（原通道续跑） | ch1 继续 RUNNING | 常规 | PASS |
| AGE-120 | 扫码通道跑满 2 轮 PASS（续跑后轮次累计到 2） | 双 PASS，ch2 2 轮 | 常规 | PASS |
| AGE-121 | scan 已完成老化的 SN 409 | HTTP 409 且错误信息含「完成」 | 边界 | PASS |
| AGE-122 | 无全新通道时 scan 复用最早空闲通道并换绑重置统计 | ch1 换绑 sn4 且统计清零 | 常规 | PASS |
| AGE-123 | 不扫码任务 scan 409 | HTTP 409 且错误信息含「不扫码」 | 边界 | PASS |
| AGE-124 | 不扫码任务 bind_sn 409 | HTTP 409 且错误信息含「不扫码」 | 边界 | PASS |
| AGE-125 | bind_sn 换 SN 清空上一台统计回到 IDLE | IDLE 且计数 0 | 常规 | PASS |
| AGE-126 | bind_sn 重复绑定其他通道的 SN 409 | HTTP 409 且错误信息含「已绑定」 | 边界 | PASS |
| AGE-127 | 同任务第二通道用同一独占 TCP 被拒并说明占用者 | 409 且提示被老化任务通道 1 占用 | 常规 | PASS |
| AGE-128 | 跨任务不同通讯项指向同一 TCP 设备也被拒（资源按 host:port 归一） | 409 且提示占用者 | 常规 | PASS |
| AGE-129 | 手动控制连接被老化占用的 TCP 设备 409 并说明占用者 | 409 含老化占用提示 | 常规 | PASS |
| AGE-130 | 老化占用时生产测试启动 409 并说明占用者 | 409 含老化占用提示 | 常规 | PASS |
| AGE-131 | 通道停止释放资源后另一任务可启动 | 200 | 常规 | PASS |
| AGE-132 | 生产测试占用同一 TCP 设备时老化通道启动 409 并说明占用者 | 409 含生产测试占用提示 | 常规 | PASS |
| AGE-133 | 生产测试结束后老化通道可启动 | 200 | 常规 | PASS |
| AGE-134 | allow_shared=true 两通道可同时启动共用虚拟设备 | started=[1,2] | 常规 | PASS |
| AGE-135 | 共用 TCP 的两通道各自跑满 2 轮 PASS | 双 PASS | 常规 | PASS |
| AGE-136 | export CSV：BOM+中文表头+逐轮数据（必失败任务 4 行失败） | 200，BOM，中文表头，≥4 行 | 常规 | PASS |
| AGE-137 | export 通过轮次含中文状态“通过”与监控变量列 | 含通过/表头含 voltage | 常规 | PASS |
| AGE-138 | export 按 status/channel 筛选 | 4 行全失败 | 常规 | PASS |
| AGE-139 | export 任务不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-140 | export status 非法 422 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-141 | GET jobs 列表含已建任务与汇总 | 200 且含任务汇总 | 常规 | PASS |
| AGE-142 | PATCH 改名+整体替换 config | 名称与 config 更新 | 常规 | PASS |
| AGE-143 | PATCH name 空串 422 | HTTP 422 且有明确错误信息 | 边界 | PASS |
| AGE-144 | PATCH 任务不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-145 | GET 任务不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-146 | DELETE 空闲任务成功 | 200 | 常规 | PASS |
| AGE-147 | 删除后 GET 404 | 404 | 常规 | PASS |
| AGE-148 | DELETE 任务不存在 404 | HTTP 404 且有明确错误信息 | 边界 | PASS |
| AGE-149 | operator 可启动老化通道 | 200 | 常规 | PASS |
| AGE-150 | operator 可停止老化通道 | 200 | 常规 | PASS |
| AGE-151 | operator 有 aging 功能可创建任务（权限矩阵 &#42;/api/aging→aging） | 201 | 常规 | PASS |
| AGE-152 | operator 可删除老化任务 | 200 | 常规 | PASS |
| AGE-153 | 未分配 aging 功能的工程师访问 403 | 403 | 常规 | PASS |
| AGE-154 | 未登录访问 401 | 401 | 常规 | PASS |
| AGE-155 | duration_minutes=1 到时自动停（不限轮次），elapsed≥60s | PASS，elapsed≥59s，约 60 轮 | 常规 | PASS |
| AGE-156 | duration_minutes=0 表示不限（由 max_cycles 收尾） | PASS 2 轮 | 边界 | PASS |
| AGE-157 | 服务强杀重启后运行中通道标 INTERRUPTED 并提示可续跑 | INTERRUPTED，消息含重启 | 常规 | PASS |
| AGE-158 | 重启后历史轮次记录保留 | total 不变（2） | 常规 | PASS |
| AGE-159 | 重新启动从上次轮次继续（轮次号与计数接续累计） | 计数≥4，轮次号接续 | 常规 | PASS |

## auth_sys

账户、权限和系统管理 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_auth_sys.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| AUTH-001 | health 免登录且字段齐全 | 200，含 status/service/version/time/station/master_revision | 常规 | PASS |
| AUTH-002 | login-hints 默认关闭：quick_fill=false、accounts 为空 | 200，quick_fill=false、accounts=[]（config.login_hints_enabled 缺省 false；CHANGELOG v0.13.1） | 常规 | PASS |
| AUTH-002b | TESTSYSTEM_LOGIN_HINTS=true 重启后提示 admin/operator（仍在用初始密码） | 重启后 200，quick_fill=true，accounts 含 admin(〔测试口令已省略〕)/operator(〔测试口令已省略〕) | 常规 | PASS |
| AUTH-003 | 未登录访问受保护接口一律 401 | 全部 401「登录已失效，请重新登录」 | 常规 | PASS |
| AUTH-004 | admin 正确密码登录：200 + Cookie(HttpOnly/Strict) + default_password 提醒 | 200，role=admin，features=全部，default_password=true，Cookie HttpOnly+SameSite=strict | 常规 | PASS |
| AUTH-005 | me 返回当前登录用户 | 200，user.username=admin | 常规 | PASS |
| AUTH-006 | 错误密码登录 401 且提示明确 | HTTP 401，错误信息含「用户名或密码错误」 | 常规 | PASS |
| AUTH-007 | 不存在用户登录 401（与密码错误同提示，不泄露账号是否存在） | HTTP 401，错误信息含「用户名或密码错误」 | 常规 | PASS |
| AUTH-008 | 登录密码 1 位（LoginPayload min_length=1 下边界）→ 认证失败 401 | HTTP 401，错误信息含「用户名或密码错误」 | 边界 | PASS |
| AUTH-009 | 登录密码 128 位（max_length=128 上边界，错误口令）→ 401 而非 422 | HTTP 401，错误信息含「用户名或密码错误」 | 边界 | PASS |
| AUTH-010 | 登录密码 129 位（超上边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-011 | 登录密码空串（低于下边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-012 | 登录用户名空串 → 422 | HTTP 422 | 边界 | PASS |
| AUTH-013 | 登录用户名 64 位（max_length=64 上边界，不存在）→ 401 而非 422 | HTTP 401，错误信息含「用户名或密码错误」 | 边界 | PASS |
| AUTH-014 | 登录用户名 65 位（超上边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-015 | 用户名前后空格被 strip 后仍可登录 | 200，username=admin（服务端 strip） | 边界 | PASS |
| AUTH-016 | 篡改签名后的 Cookie 访问 me → 401 | 401 | 常规 | PASS |
| AUTH-017 | 登出后会话 Cookie 被清除，me 返回 401 | logout 200，随后 me 401，Cookie 已清除 | 常规 | PASS |
| AUTH-018 | 终端侧未启用登录节流：同一用户名连续 9 次失败仍 401（不出现 429 封禁） | 终端 login_guard 未配置（LoginThrottle 仅 Hub/云端启用），9 次均 401 | 边界 | PASS |
| AUTH-019 | operator 登录：角色与默认功能正确 | 200，role=operator，默认功能 production/reports/aging | 常规 | PASS |
| AUTH-020 | 空库看板结构正确：全 0、today_yield=null、列表为空 | 200，字段齐全，total=0/yield=0/today_yield=null/recent=[]/fail_ranking=[] | 常规 | PASS |
| AUTH-021 | 有数据看板：2 PASS + 1 FAIL 统计、良率、最近报告与失败排行正确 | total=3/passed=2/failed=1/today_yield=66.7/yield=66.67/recent=3/失败排行含 身份核对×1 | 常规 | PASS |
| AUTH-022 | 创建 engineer 账号：201，默认功能 9 项（不含 mes） | 201，role=engineer，默认 9 项功能 | 常规 | PASS |
| AUTH-023 | 创建 operator 账号：201，默认功能 3 项 | 201，role=operator，默认 production/reports/aging | 常规 | PASS |
| AUTH-024 | 创建 admin 账号：201，features 恒为全部（忽略传入分配） | 201，admin 功能=全部 10 项 | 常规 | PASS |
| AUTH-025 | operator 调 GET /api/auth/users（管理员专属）→ 403 | HTTP 403，错误信息含「没有该功能的访问权限」 | 常规 | PASS |
| AUTH-026 | operator 调 POST /api/auth/users → 403 | HTTP 403 | 常规 | PASS |
| AUTH-027 | operator 调 PUT /api/settings → 403 | HTTP 403 | 常规 | PASS |
| AUTH-028 | operator 调 GET /api/audit-logs → 403 | HTTP 403 | 常规 | PASS |
| AUTH-029 | operator 调备份 GET/POST/DELETE → 全部 403 | 全部 403 | 常规 | PASS |
| AUTH-030 | operator 调 POST /api/maintenance/purge → 403 | HTTP 403 | 常规 | PASS |
| AUTH-031 | engineer 调账号管理写接口与功能目录 → 全部 403 | 全部 403（账号管理仅管理员） | 常规 | PASS |
| AUTH-032 | operator 只读接口（settings/dashboard/reports/scripts/主数据）→ 全部 200 | 全部 200（登录即可/默认功能覆盖） | 常规 | PASS |
| AUTH-033 | engineer 读流程 200；operator 无 scripts 功能写流程 403 | GET 200 / POST 403 | 常规 | PASS |
| AUTH-034 | 越权尝试被记入操作日志（越权访问（已拒绝）） | 200，存在 op2 的越权拒绝记录 | 常规 | PASS |
| AUTH-035 | GET users：账号齐全、字段完整、不含口令哈希/盐等敏感字段 | 200，含全部账号，用户对象字段齐全且无敏感字段 | 常规 | PASS |
| AUTH-036 | GET features：功能目录 10 项 + 角色默认功能 | 200，10 个功能键，operator 默认 3 项 | 常规 | PASS |
| AUTH-037 | 创建重名账号 → 409 | HTTP 409，错误信息含「用户名已存在」 | 常规 | PASS |
| AUTH-038 | 用户名 1 字符（低于 2&#126;32 下边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-039 | 用户名 2 字符（下边界）→ 201 | 201 创建成功 | 边界 | PASS |
| AUTH-040 | 用户名 32 字符（上边界）→ 201 | 201 创建成功 | 边界 | PASS |
| AUTH-041 | 用户名 33 字符（超上边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-042 | 用户名含非法字符（空格/感叹号）→ 422 且提示格式规则 | HTTP 422，错误信息含「用户名需以字母开头」 | 常规 | PASS |
| AUTH-043 | 用户名数字开头 → 422 | HTTP 422，错误信息含「用户名需以字母开头」 | 常规 | PASS |
| AUTH-044 | 用户名空串 → 422 | HTTP 422 | 边界 | PASS |
| AUTH-045 | 创建密码 7 位（低于 8&#126;128 下边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-046 | 创建密码 8 位（下边界）→ 201 | 201 创建成功 | 边界 | PASS |
| AUTH-047 | 创建密码 128 位（上边界）→ 201 | 201 创建成功 | 边界 | PASS |
| AUTH-048 | 创建密码 129 位（超上边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-049 | display_name 空串 → 422 | HTTP 422 | 边界 | PASS |
| AUTH-050 | display_name 64 字符（上边界）→ 201 | 201 创建成功 | 边界 | PASS |
| AUTH-051 | display_name 65 字符（超上边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-052 | display_name 纯空白（strip 后为空）→ 422 且提示明确 | HTTP 422，错误信息含「显示名称不能为空」 | 边界 | PASS |
| AUTH-053 | 非法角色 → 422 | HTTP 422，错误信息含「角色仅支持」 | 常规 | PASS |
| AUTH-054 | features 空列表整体覆盖：生效功能为空（不再回退角色默认） | 200，features=[] | 边界 | PASS |
| AUTH-055 | 空功能 operator 访问 reports 只读接口 → 403（默认功能已被覆盖） | HTTP 403 | 常规 | PASS |
| AUTH-056 | features 全量 10 项：200 且按目录顺序去重返回 | 200，features=目录顺序 10 项 | 常规 | PASS |
| AUTH-057 | features 32 项（max_length=32 上边界，重复键）→ 200 去重 | 200，去重后=[production] | 边界 | PASS |
| AUTH-058 | features 33 项（超上边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-059 | features 非法键 → 422「未知功能」 | HTTP 422，错误信息含「未知功能」 | 常规 | PASS |
| AUTH-060 | 给 admin 分配功能 → 422（管理员恒全量） | HTTP 422，错误信息含「管理员拥有全部功能」 | 常规 | PASS |
| AUTH-061 | 给不存在用户分配功能 → 404 | HTTP 404，错误信息含「用户不存在」 | 常规 | PASS |
| AUTH-062 | 停用 op2：旧会话立即 401，重新登录 401 | 200 enabled=false；旧 Cookie me=401；再登录 401 | 常规 | PASS |
| AUTH-063 | 重新启用 op2 后可正常登录 | 200 enabled=true；登录 200 | 常规 | PASS |
| AUTH-064 | 停用当前登录账号（admin 停自己）→ 422 | HTTP 422，错误信息含「不能停用当前登录账号」 | 常规 | PASS |
| AUTH-065 | 另一管理员停用 admin：其会话立即 401；恢复后可重新登录（始终保留可用管理员） | 停用 200 + admin 旧会话 401；恢复 200 + 重新登录成功 | 常规 | PASS |
| AUTH-066 | 启用/停用不存在用户 → 404 | HTTP 404，错误信息含「用户不存在」 | 常规 | PASS |
| AUTH-067 | 管理员重置 eng1 密码：旧会话立即 401，新密码可登录、旧密码 401 | 200；旧 Cookie 401；新密码 200；旧密码 401 | 常规 | PASS |
| AUTH-068 | 重置密码 7 位（下边界外）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-069 | 重置密码 129 位（上边界外）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-070 | 重置不存在用户密码 → 404 | HTTP 404，错误信息含「用户不存在」 | 常规 | PASS |
| AUTH-071 | 删除启用中的账号 → 422「请先停用」 | HTTP 422，错误信息含「启用中的账号不能删除」 | 常规 | PASS |
| AUTH-072 | 删除已停用的非内置账号 → 200 且列表不再出现 | 200，ab 从列表消失 | 常规 | PASS |
| AUTH-073 | 删除内置默认账号 operator（已停用）→ 422「只能停用」 | HTTP 422，错误信息含「内置默认账号不能删除」 | 常规 | PASS |
| AUTH-074 | 删除不存在账号 → 404 | HTTP 404，错误信息含「用户不存在」 | 常规 | PASS |
| AUTH-075 | 同名账号重建后，被删账号的旧 Cookie 不会复活（会话版本号续增） | 201 重建；旧 Cookie me=401 | 常规 | PASS |
| AUTH-076 | 改密：current_password 错误 → 422「当前密码不正确」 | HTTP 422，错误信息含「当前密码不正确」 | 常规 | PASS |
| AUTH-077 | 改密：new_password 7 位（下边界外）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-078 | 改密：new_password 129 位（上边界外）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-079 | 改密：current_password 空串 → 422 | HTTP 422 | 边界 | PASS |
| AUTH-080 | 改密 new_password 8 位（下边界）成功，当前会话重新签发仍有效 | 200 密码已更新；当前会话 me=200 | 边界 | PASS |
| AUTH-081 | 改密后其他会话立即失效（另一客户端旧 Cookie 401） | 其他会话 me=401 | 常规 | PASS |
| AUTH-082 | 改密 new_password 128 位（上边界）成功；旧密码 401、新密码 200 | 200；旧密码登录 401；新密码登录 200 | 边界 | PASS |
| AUTH-083 | admin 改密（128 位）：当前会话仍有效、其他会话失效、旧密码不可登录 | 200；当前 me=200；其他会话 401；旧密码 401 | 边界 | PASS |
| AUTH-084 | admin 改密后 login-hints 中 admin 消失，operator（未改密）仍在 | 200，quick_fill=true，accounts 只含 operator | 常规 | PASS |
| AUTH-085 | GET settings 默认值与 DEFAULT_SETTINGS 一致（14 个字段） | 200，14 个字段默认值一致 | 常规 | PASS |
| AUTH-086 | PUT 合法修改（station_id/扫码即测/复测上限）后 GET 一致 | 200，GET 与修改值一致 | 常规 | PASS |
| AUTH-087 | max_retests 边界 0/20 合法，-1/21 拒绝 | 0/20 → 200；-1/21 → 422 | 边界 | PASS |
| AUTH-088 | max_parallel_tests 边界 1/32 合法，0/33 拒绝 | 1/32 → 200；0/33 → 422 | 边界 | PASS |
| AUTH-089 | backup_interval_hours 边界 1/720 合法，0/721 拒绝 | 1/720 → 200；0/721 → 422 | 边界 | PASS |
| AUTH-090 | backup_keep 边界 1/100 合法，0/101 拒绝 | 1/100 → 200；0/101 → 422 | 边界 | PASS |
| AUTH-091 | aging_keep_days 边界 0/3650 合法，-1/3651 拒绝 | 0/3650 → 200；-1/3651 → 422 | 边界 | PASS |
| AUTH-092 | audit_keep_days 边界 0/3650 合法，-1/3651 拒绝 | 0/3650 → 200；-1/3651 → 422 | 边界 | PASS |
| AUTH-093 | flash_stall_timeout_s 边界 30/3600 合法，29/3601 拒绝 | 30/3600 → 200；29/3601 → 422 | 边界 | PASS |
| AUTH-094 | flash_job_parallel 边界 1/16 合法，0/17 拒绝 | 1/16 → 200；0/17 → 422 | 边界 | PASS |
| AUTH-095 | station_id 空串 → 422 | HTTP 422 | 边界 | PASS |
| AUTH-096 | station_id 64 字符（上边界）→ 200 | 200 保存成功 | 边界 | PASS |
| AUTH-097 | station_id 65 字符（超上边界）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-098 | station_id 纯空白应被拒绝（非空约束不应被 strip 绕过） | 422 明确错误（或至少不落库为空串） | 边界 | PASS |
| AUTH-099 | sn_pattern 纯空白应被拒绝（清空后所有 SN 都无法通过预检） | 422 明确错误（或至少不落库为空串） | 边界 | PASS |
| AUTH-100 | sn_pattern 非法正则 → 422「SN 正则表达式无效」 | HTTP 422，错误信息含「SN 正则表达式无效」 | 常规 | PASS |
| AUTH-101 | sn_pattern 灾难性回溯写法 (a+)+$ → 422 风险提示 | HTTP 422，错误信息含「SN 规则里」 | 常规 | PASS |
| AUTH-102 | sn_pattern 合法修改后 GET 一致 | 200，GET 与修改值一致 | 常规 | PASS |
| AUTH-103 | 错误类型（字符串数字/非布尔/整数工位/浮点上限）→ 全部 422 | 全部 422 | 边界 | PASS |
| AUTH-104 | 部分更新：只改传了的字段，其余保持原值 | 仅 operator 变化 | 常规 | PASS |
| AUTH-105 | POST backup：201，文件名合规、size&gt;0、auto=false、db_bytes&gt;0 | 201，name 合规/size&gt;0/auto=false/db_bytes&gt;0 | 常规 | PASS |
| AUTH-106 | GET backup 列表：手动备份可见，且含启动时的自动备份（auto=true） | 200，含手动备份与 auto=true 的自动备份 | 常规 | PASS |
| AUTH-107 | 下载备份：zip 合法（PK 头），含 testsystem.db 与 manifest.json | 200，PK 头，zip 内含数据库与清单 | 常规 | PASS |
| AUTH-108 | DELETE 备份：200 且列表不再出现 | 200，列表已移除 | 常规 | PASS |
| AUTH-109 | 删除不存在的备份（名字合规）→ 404 | HTTP 404，错误信息含「备份文件不存在」 | 常规 | PASS |
| AUTH-110 | 删除名字路径穿越（../ 与 ..\）→ 均拒绝 404，数据库文件不受影响 | 两种穿越均 404（反斜杠形态提示「备份文件名不合法」），数据库仍在 | 边界 | PASS |
| AUTH-111 | 下载不存在的备份 → 404 | HTTP 404，错误信息含「备份文件不存在」 | 常规 | PASS |
| AUTH-112 | 下载名字不合规（evil.zip）→ 404 | HTTP 404，错误信息含「备份文件名不合法」 | 边界 | PASS |
| AUTH-113 | 连续快速创建 3 份备份：文件名唯一（同秒自动加序号） | 3 个互不相同的合规文件名 | 边界 | PASS |
| AUTH-114 | purge 返回结构齐全且 errors 为空；保留天数=0 时不清理（logs=0/cycles=0） | 200，{cycles,logs,scans,backup,errors}，0 天=不清理，auto_backup=false 不备份 | 边界 | PASS |
| AUTH-115 | auto_backup=true 且无自动备份时 purge 触发自动备份（auto=true） | 200，backup 为新建的自动备份对象 | 常规 | PASS |
| AUTH-116 | purge 操作被记入审计（手动清理过期记录，username=admin） | 200，≥2 条 admin 的成功清理记录 | 常规 | PASS |
| AUTH-117 | 登录成功/失败均有审计记录（含状态码与成功标志，不记密码） | 200，含 登录(success) 与 登录失败(401)，detail 无密码 | 常规 | PASS |
| AUTH-118 | 改密/备份/账号/设置等操作均有审计记录 | 200，操作名覆盖 ['保存系统设置', '修改密码', '分配功能权限', '创建备份', '创建账号', '删除备份', '启用/停用账号', '重置密码'] | 常规 | PASS |
| AUTH-119 | 按用户筛选：结果全部为 eng1 | 200，items 全为 eng1 且非空 | 常规 | PASS |
| AUTH-120 | 按操作名筛选：结果全部为 创建账号 | 200，items 全为 创建账号 | 常规 | PASS |
| AUTH-121 | 分页 limit=1：offset 0/1 返回不同记录，total 一致 | 两页各 1 条且 id 不同，total 相同 | 常规 | PASS |
| AUTH-122 | limit 边界：0/501 → 422，500 → 200 | 422/422/200 | 边界 | PASS |
| AUTH-123 | offset 边界：-1 → 422；超大 offset → 200 空列表 | 422；200 且 items=[] | 边界 | PASS |
| AUTH-124 | username 筛选 65 字符（超 max_length=64）→ 422 | HTTP 422 | 边界 | PASS |
| AUTH-125 | 日志新的在前（id 严格递减） | 200，id 降序 | 常规 | PASS |
| AUTH-126 | admin 登出后 Cookie 失效（me 401） | logout 200；me 401 | 常规 | PASS |

## flash_fw

烧录与固件 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_flash_fw.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| FLS-001 | 初始固件仓为空列表 | 200 [] | 常规 | PASS |
| FLS-002 | 上传合法 bin：201 且大小/SHA-256 正确 | 201 size=1024 sha256=785b0751fc2c53dc… | 常规 | PASS |
| FLS-003 | 固件列表含登记条目（版本/大小/校验和） | 列表含 bb_fw_a.bin v1.0.0 及正确 sha256 | 常规 | PASS |
| FLS-004 | 同名不同版本上传 → 版本历史两条并存（内容寻址版本管理，register_firmware 语义） | 201；同名固件 v1.0.0/v2.0.0 两条并存，各自 sha256 正确，新版本为当前版本(active) | 边界 | PASS |
| FLS-150 | 同名同版本同内容重复登记 → 幂等不另增历史 | 201；清单仍 2 条且条目 id/版本不变 | 边界 | PASS |
| FLS-151 | 同名同版本不同内容 → 拒绝（版本号唯一，防 名称@版本 引用被偷换） | 422 版本号已存在；清单仍 2 条不受影响 | 边界 | PASS |
| FLS-005 | 上传空文件拒绝 | 422 固件文件内容为空 | 边界 | PASS |
| FLS-006 | 上传超过 256MB 上限拒绝 | 422 超过 256 MB 上限 | 边界 | PASS |
| FLS-007 | 文件名 ../ 穿越被净化为 basename（不入仓外目录） | 201 name=bb_trav.bin（Path().name 净化） | 边界 | PASS |
| FLS-008 | 文件名 ..\ 反斜杠穿越同样净化 | 201 name=bb_trav2.bin | 边界 | PASS |
| FLS-009 | 文件名 .. 拒绝 | 422 文件名不能为空 | 边界 | PASS |
| FLS-010 | 文件名 / （basename 为空）拒绝 | 422 文件名不能为空 | 边界 | PASS |
| FLS-011 | 文件名 firmware.json（与清单冲突）拒绝 | 422 与固件清单文件冲突 | 边界 | PASS |
| FLS-012 | 文件名 FIRMWARE.JSON 大小写不敏感同样拒绝 | 422 与固件清单文件冲突 | 边界 | PASS |
| FLS-013 | 文件名 255 字符（上限）不应 500 | 201 登记或明确 4xx（Windows 路径上限需可读错误） | 边界 | PASS |
| FLS-014 | 文件名 256 字符（超上限）拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-015 | 文件名含空格/分号/#：按源码无额外限制应登记 | 201 原名入仓 | 边界 | PASS |
| FLS-016 | 文件名含冒号（Windows 非法/NTFS ADS）应明确拒绝 | 422 明确错误（不应 500，也不应登记出无法校验的条目） | 边界 | PASS |
| FLS-017 | 保留设备名 NUL.bin：明确拒绝或真实落盘可校验（随 OS），不应 500 | 422 或 201+verify 通过 | 边界 | PASS |
| FLS-018 | 上传缺 version 拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-019 | version 65 字符（超上限 64）拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-020 | POST /api/firmware 本地路径登记成功 | 201 复制入仓并登记校验和 | 常规 | PASS |
| FLS-021 | 登记不存在的源文件拒绝 | 422 固件文件不存在 | 常规 | PASS |
| FLS-022 | 登记版本全空白拒绝 | 422 固件版本不能为空 | 边界 | PASS |
| FLS-023 | 登记非法部件拒绝 | 422 部件应为枚举之一 | 边界 | PASS |
| FLS-024 | 登记合法部件（运控）成功 | 201 component=运控 | 常规 | PASS |
| FLS-025 | 登记源为目录拒绝 | 422 固件文件不存在 | 边界 | PASS |
| FLS-026 | verify 校验通过 | 200 ok=true SHA-256 一致 | 常规 | PASS |
| FLS-027 | verify 未登记固件拒绝 | 422 固件未登记 | 常规 | PASS |
| FLS-028 | 篡改固件 blob 文件后 verify 失败（校验和不匹配） | 422 固件校验和不匹配 | 边界 | PASS |
| FLS-029 | DELETE 固件后 verify 422 且清单不含 | 200 删除；verify 422；清单移除 | 常规 | PASS |
| FLS-030 | 重复 DELETE 同一固件 404 | 404 固件未登记 | 边界 | PASS |
| FLS-031 | 被启用流程引用的固件删除拒绝 409 | 流程创建 201；删除 409 正被流程引用 | 边界 | PASS |
| FLS-032 | 解除引用后固件可删除 | 200 删除成功 | 常规 | PASS |
| FLS-033 | GET /api/flashers 列出 8 个后端且 simulator 可用 | 8 后端，simulator driver_available=true | 常规 | PASS |
| FLS-034 | GET flasher/config 默认 simulator | 200 backend=simulator | 常规 | PASS |
| FLS-035 | PUT flasher/config 合法保存并回读 | 200 保存；GET 回读 step_delay_ms=20 | 常规 | PASS |
| FLS-036 | PUT flasher/config 未知 backend 拒绝 | 422 不支持的烧录后端 | 边界 | PASS |
| FLS-037 | PUT flasher/config 空 backend 拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-038 | PUT flasher/config backend 33 字符拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-039 | PUT flasher/config config 非对象拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-040 | GET profiles 初始含 default 通道（simulator） | 200 default=default simulator | 常规 | PASS |
| FLS-041 | PUT profiles 多通道保存并同步默认通道视图 | 200；GET profiles 3 通道；config 视图=simfast | 常规 | PASS |
| FLS-042 | profiles 通道名重复拒绝 | 422 通道名字重复 | 边界 | PASS |
| FLS-043 | profiles 空列表拒绝 | 422 至少一条通道 | 边界 | PASS |
| FLS-044 | profiles 默认通道不在列表拒绝 | 422 默认通道不存在 | 边界 | PASS |
| FLS-045 | profiles 未知 backend 拒绝 | 422 后端不支持 | 边界 | PASS |
| FLS-046 | profiles 通道名 41 字符拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-047 | profiles config 非对象拒绝 | 422 参数校验 | 边界 | PASS |
| FLS-048 | profiles 通道名 40 字符（上限）接受 | 200 保存成功 | 边界 | PASS |
| FLS-049 | flasher/test simulator 连接测试成功 | 200 ok=true 仿真烧录器就绪 | 常规 | PASS |
| FLS-050 | flasher/test external_tool 未配命令：明确不可用不 500 | 200 ok=false 未配置烧录命令模板 | 常规 | PASS |
| FLS-051 | flasher/test flashmagic 工具不存在：明确不可用不 500 | 200 ok=false 工具不存在 | 常规 | PASS |
| FLS-052 | flasher/test forge_writer 工具不存在：明确不可用不 500 | 200 ok=false 工具不存在 | 常规 | PASS |
| FLS-053 | flasher/test cc2530 工具不存在：明确不可用不 500 | 200 ok=false 工具不存在 | 常规 | PASS |
| FLS-054 | flasher/test 未知后端拒绝 | 422 不支持的烧录后端 | 边界 | PASS |
| FLS-055 | POST flash-jobs（simfast+固件+SN）创建任务 | 201 QUEUED/RUNNING，SN/固件校验和快照正确 | 常规 | PASS |
| FLS-056 | 任务轮询到 OK（progress=100） | status=OK progress=100 | 常规 | PASS |
| FLS-057 | 烧录记录可查且字段正确 | total=1 ok=true backend=simulator sha256 一致 has_log | 常规 | PASS |
| FLS-058 | 记录日志可下载且含阶段时间线 | 200 文本含 写入固件/[OK ] | 常规 | PASS |
| FLS-059 | active 列表可见运行中任务 | active 含该任务 status=RUNNING | 常规 | PASS |
| FLS-060 | 未填 SN 自动生成 AUTO-XXXXXX 编号 | 201 sn=AUTO-000001 形式 | 边界 | PASS |
| FLS-061 | 并行=1 时第二个任务排队（active 可见 QUEUED） | 201；active 含 QUEUED | 边界 | PASS |
| FLS-062 | 取消排队任务 → CANCELLED | 200 status=CANCELLED | 常规 | PASS |
| FLS-063 | 取消运行中任务拒绝 409（半砖保护） | 409 已在执行不支持中途取消 | 边界 | PASS |
| FLS-064 | 删除运行中任务拒绝 409 | 409 还在排队/执行中 | 边界 | PASS |
| FLS-065 | 取消已完成任务拒绝 409 | 409 已在执行（OK） | 边界 | PASS |
| FLS-066 | 取消不存在任务 409 明确错误 | 409 任务不存在 | 边界 | PASS |
| FLS-067 | 删除已结束任务成功且追溯记录保留 | 200 删除；records 仍可按 SN 查到 | 常规 | PASS |
| FLS-068 | 同批两次选同一通道拒绝 409 | 409 同一通道一次只能烧一台 | 边界 | PASS |
| FLS-069 | 同批两个任务挤同一串口拒绝 409 | 409 同一串口一次只能烧一台 | 边界 | PASS |
| FLS-070 | 串口后端未选串口拒绝 409 | 409 未选择串口 | 边界 | PASS |
| FLS-071 | 不存在的烧录通道拒绝 409 | 409 通道不存在 | 常规 | PASS |
| FLS-072 | 固件未登记拒绝 409 | 409 固件未登记 | 常规 | PASS |
| FLS-073 | 空 items 拒绝 422 | 422 至少一条任务 | 边界 | PASS |
| FLS-074 | 33 条任务（超上限 32）拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-075 | 未知手动烧录方式拒绝 409 | 409 烧录方式不支持 | 边界 | PASS |
| FLS-076 | 固件产品与所选产品不一致拒绝 | 4xx 明确产品不一致（源码 409） | 边界 | PASS |
| FLS-077 | 注入失败（fail_at_stage=写入固件）→ 任务 FAIL 且失败记录留痕 | 任务 FAIL 消息含阶段；记录 ok=false 有日志 | 常规 | PASS |
| FLS-078 | 行内手动方式（backend+config，无 profile）烧录成功 | 201 → OK，展示名 烧录台-simulator-&#42; | 常规 | PASS |
| FLS-079 | 清空历史任务：任务清空但追溯保留 | 200 cleared&gt;=1；历史空；records 保留 | 常规 | PASS |
| FLS-080 | flash-jobs limit=0 拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-081 | flash-jobs limit=201 拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-082 | 记录按结果筛选 ok=1/ok=0 正确 | ok=1 全成功；ok=0 全失败 | 常规 | PASS |
| FLS-083 | 记录结果筛选非法值 ok=2 拒绝 422 | 422 应为 1 或 0 | 边界 | PASS |
| FLS-084 | 记录日期格式非法拒绝 422 | 422 日期格式 YYYY-MM-DD | 边界 | PASS |
| FLS-085 | 日期边界：date_from/date_to 含当天（闭区间），date_to=昨天不含今天 | from=今天 total&gt;=1；to=今天 total&gt;=1；to=昨天 total=0 | 边界 | PASS |
| FLS-086 | SN 模糊筛选命中子串 | total=1 且 SN 完整返回 | 常规 | PASS |
| FLS-087 | 记录 limit=0 拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-088 | 记录 offset=-1 拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-089 | export.csv：BOM/表头/内容/下载头正确 | 200 BOM+表头+两条 SN 记录+attachment | 常规 | PASS |
| FLS-090 | export.csv 按 ok=0 筛选只含失败记录 | 全部数据行含 失败 | 常规 | PASS |
| FLS-091 | 不存在记录下载日志 404 | 404 记录不存在 | 边界 | PASS |
| FLS-092 | 记录 id 非整数 422 | 422 参数校验 | 边界 | PASS |
| FLS-093 | 未连接时 execute 拒绝 409 | 409 设备未连接 | 边界 | PASS |
| FLS-094 | connect 内置仿真成功并返回状态 | 200 ok=true connected=true state=Idle | 常规 | PASS |
| FLS-095 | connection 状态：connected=true transport=simulator | 200 connected=true simulator | 常规 | PASS |
| FLS-096 | execute status 返回结构化状态 | 200 result.state=Idle 含 mpos | 常规 | PASS |
| FLS-097 | execute version 返回仿真固件版本 | 200 result=0.0.13.0.0.9（仿真器对齐 A1S 新一代固件默认版本） | 常规 | PASS |
| FLS-098 | 倍率边界 下界 50 接受 | 200 ok | 边界 | PASS |
| FLS-099 | 倍率边界 上界 200 接受 | 200 ok | 边界 | PASS |
| FLS-100 | 倍率边界 下界外 49 拒绝 422 | 422 倍率取值范围 50&#126;200 | 边界 | PASS |
| FLS-101 | 倍率边界 上界外 201 拒绝 422 | 422 倍率取值范围 50&#126;200 | 边界 | PASS |
| FLS-102 | execute 未知操作拒绝 422 | 422 不支持的 Carvera 操作 | 边界 | PASS |
| FLS-103 | play 不存在文件拒绝 422（设备返回错误） | 422 设备返回错误 Error:open file failed[P0]（仿真器对齐真机文案） | 边界 | PASS |
| FLS-104 | frame text '?' 组帧：0xA1 + 独立 CRC16 核对 | 200 type=161 frame_hex=86 68 00 04 A1 3F 35 33 55 AA | 常规 | PASS |
| FLS-105 | frame text 'version' 组帧为 0xA2 多字节指令 | 200 type=162 payload=version | 常规 | PASS |
| FLS-106 | frame hex 合法帧解析回读 | 200 type=161 payload=? | 常规 | PASS |
| FLS-107 | frame hex CRC 错误拒绝 422 | 422 CRC16 校验失败 | 边界 | PASS |
| FLS-108 | frame hex 帧头错误拒绝 422 | 422 帧头不正确 | 边界 | PASS |
| FLS-109 | frame hex 帧尾错误拒绝 422 | 422 帧尾不正确 | 边界 | PASS |
| FLS-110 | frame hex 太短（&lt;7 字节）拒绝 422 | 422 帧太短 | 边界 | PASS |
| FLS-111 | frame hex 奇数个字符拒绝 422 | 422 HEX 字符个数必须是偶数 | 边界 | PASS |
| FLS-112 | frame hex 非十六进制字符拒绝 422 | 422 非十六进制字符 | 边界 | PASS |
| FLS-113 | frame hex 长度字段与实际不符拒绝 422 | 422 帧长度不符 | 边界 | PASS |
| FLS-114 | frame 非法 mode 拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-115 | execute raw_frame 原始帧收发：发 0xA1 收 0x81 状态帧 | 200 sent.type=161 received 含 0x81 Idle | 常规 | PASS |
| FLS-116 | execute raw_frame 坏帧拒绝 422（不打进设备） | 422 帧解析失败 CRC16 | 边界 | PASS |
| FLS-117 | comm-log 有收发记录且 limit=1 只回 1 条 | total&gt;0；limit=1 entries 长度 1 | 常规 | PASS |
| FLS-118 | comm-log limit=0 拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-119 | comm-log limit=501 拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-120 | DELETE comm-log 清空 | 200 清空；total=0 | 常规 | PASS |
| FLS-121 | 设备文件列表（仿真目录）含 demo.nc | 200 entries 含 /sd/gcodes/demo.nc | 常规 | PASS |
| FLS-122 | 设备路径不以 /sd 开头拒绝 422 | 422 必须以 /sd 开头 | 边界 | PASS |
| FLS-123 | 设备目录不存在拒绝 422 | 422 Could not open directory | 边界 | PASS |
| FLS-124 | disconnect 断开且 connection=false | 200 已断开；connected=false | 常规 | PASS |
| FLS-125 | 断开后 execute 拒绝 409 | 409 设备未连接 | 边界 | PASS |
| FLS-126 | 重复 disconnect 提示当前没有连接 | 200 当前没有连接 | 边界 | PASS |
| FLS-127 | 未连接时文件列表回退保存配置（默认仿真）仍可用 | 200 entries 非空（临时建连即释放） | 常规 | PASS |
| FLS-128 | discover 无设备：200 空列表且按时返回不崩溃 | 200 devices=[]，约 0.2s 返回 | 边界 | PASS |
| FLS-129 | discover timeout_ms=199（低于下界）拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-130 | discover timeout_ms=10001（超上界）拒绝 422 | 422 参数校验 | 边界 | PASS |
| FLS-131 | ports 串口枚举接口可用 | 200 ports 列表 + driver_available | 常规 | PASS |
| FLS-132 | connect 非法 transport 拒绝 422 | 422 连接方式仅支持… | 边界 | PASS |
| FLS-133 | connect tcp 空 host 拒绝 422 | 422 请填写 IP | 边界 | PASS |
| FLS-134 | connect tcp 端口 0 拒绝 422 | 422 TCP 端口超出范围 | 边界 | PASS |
| FLS-135 | connect tcp 端口 65536 拒绝 422 | 422 TCP 端口超出范围 | 边界 | PASS |
| FLS-136 | connect serial 无串口且无 MakeraZ1：422 明确错误 | 422 串口错误说明 | 边界 | PASS |
| FLS-137 | connect timeout_ms=1 被钳到下界仍成功 | 200（钳到 200ms） | 边界 | PASS |
| FLS-138 | 未登录访问固件仓 401 | 401 登录已失效 | 常规 | PASS |
| FLS-139 | operator（默认功能）上传固件 403 | 403 没有该功能的访问权限 | 常规 | PASS |
| FLS-140 | operator 删除固件 403 | 403 | 常规 | PASS |
| FLS-141 | operator 提交烧录任务 403 | 403 | 常规 | PASS |
| FLS-142 | operator 查烧录记录 200（默认含 reports 功能） | 200（reports 功能放行） | 常规 | PASS |
| FLS-143 | operator 手动控制连接 403（无 manual 功能） | 403 | 常规 | PASS |
| FLS-144 | operator 改烧录配置 403 | 403 | 常规 | PASS |
| FLS-145 | 仅 flash 功能账号读固件仓 200 | 200（flash 放行只读） | 常规 | PASS |
| FLS-146 | 仅 flash 功能账号上传固件 403（写需 firmware 功能） | 403 | 常规 | PASS |
| FLS-147 | 仅 flash 功能账号提交烧录任务 201 | 201（flash 功能） | 常规 | PASS |
| FLS-148 | 仅 flash 功能账号访问手动控制 403 | 403 | 常规 | PASS |
| FLS-149 | 真实硬件烧录后端联机烧录（jlink/esptool/pyocd/flashmagic/forge_writer/cc2530） | 具备环境时执行 | 常规 | SKIP |

## flows_comm

流程编排与通讯 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_flows_comm.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| FLOW-001 | 新建步骤式流程返回 201 且版本 1 | 201, version=1 | 常规 | PASS |
| FLOW-002 | 流程列表包含新建流程 | 列表含该 id | 常规 | PASS |
| FLOW-003 | 流程详情含完整 definition | definition.name 一致 | 常规 | PASS |
| FLOW-004 | PUT 修改后版本递增到 2 | version=2 | 常规 | PASS |
| FLOW-005 | DELETE 流程成功 | ok=true | 常规 | PASS |
| FLOW-006 | 删除后详情 404 | 404 | 边界 | PASS |
| FLOW-007 | 不存在 id 的 GET/PUT/DELETE/disable 均 404 | 全 404 | 边界 | PASS |
| FLOW-008 | name 为空拒绝 | 4xx + 明确错误 | 边界 | PASS |
| FLOW-009 | product_model 为空拒绝 | 4xx + 明确错误 | 边界 | PASS |
| FLOW-010 | 超长 name(1000字) 不崩溃 | 201 或明确 4xx（文档未限长） | 边界 | PASS |
| FLOW-011 | 重复 name 不崩溃（文档未要求唯一） | 两次均明确响应 | 边界 | PASS |
| FLOW-012 | validate 合法流程 valid=true 且返回 compiled | valid=true, compiled 对象 | 常规 | PASS |
| FLOW-013 | validate 非法流程 valid=false 且 errors 非空 | valid=false, errors 非空 | 常规 | PASS |
| FLOW-014 | include 非法值 422 | 4xx + 明确错误 | 边界 | PASS |
| FLOW-015 | definition 非对象 422 | 4xx + 明确错误 | 边界 | PASS |
| VAL-001 | 缺 steps 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-002 | validate 缺 steps 同样拒绝 | valid=false + errors | 边界 | PASS |
| VAL-003 | 空 steps 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-004 | 非法 schema_version=3 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-005 | step 缺 id 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-006 | 重复 step id 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-007 | 非法 protocol 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-008 | validate 非法 protocol 同样拒绝 | valid=false + errors | 边界 | PASS |
| VAL-009 | timeout_ms 0/负数 422；超旧上限 300001 放行 201（超时上限放开） | 0/-1→422；300001→201 | 边界 | PASS |
| VAL-010 | timeout_ms 现行上限边界 3600000 合法 / 3600001 拒绝 | 3600000 valid=true；3600001 valid=false | 边界 | PASS |
| VAL-011 | retries 负/超大(11) 均 422 | 两者均 4xx | 边界 | PASS |
| VAL-012 | retries 上限 10 合法 | valid=true | 边界 | PASS |
| VAL-013 | on_fail 非法值拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-014 | validate on_fail 非法同样拒绝 | valid=false + errors | 边界 | PASS |
| VAL-015 | steps 超过 100 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-016 | 单步 actions 超过 50 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-017 | comm 不存在拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-018 | comm 与 protocol 类型不一致拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-019 | step name 为空拒绝 | 4xx + 明确错误 | 边界 | PASS |
| VAL-020 | 非法动作类型拒绝 | 4xx + 明确错误 | 边界 | PASS |
| ASRT-001 | 各 operator 正例 + between 闭区间 + 数值容差 全 PASS | 运行 PASS 且 10 项全 PASS | 边界 | PASS |
| ASRT-002 | equals 反例判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-003 | not_equals 反例判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-004 | contains 反例判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-005 | regex 反例判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-006 | gt 相等边界判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-007 | lt 相等边界判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-008 | between 区间外判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-009 | truthy 假值判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-010 | exists 空串判 FAIL | 运行 FAIL + 断言失败 | 边界 | PASS |
| ASRT-011 | between 上下限颠倒编译期拒绝 | 4xx | 边界 | PASS |
| ASRT-013 | between 单元素拒绝 | 4xx + 明确错误 | 边界 | PASS |
| ASRT-014 | between 非数值上下限拒绝 | 4xx + 明确错误 | 边界 | PASS |
| ASRT-015 | regex 非法正则编译报错不崩溃 | 4xx + 明确错误 | 边界 | PASS |
| ASRT-016 | 不支持的 nonempty operator 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-001 | condition TRUE 走向 then 分支 | controls=TRUE, 执行 then, 运行 PASS | 常规 | PASS |
| CTRL-002 | condition FALSE 走向 else 分支 | controls=FALSE, 执行 else, 运行 PASS | 常规 | PASS |
| CTRL-003 | loop count=1 执行 1 次 | 1 项全 PASS | 常规 | PASS |
| CTRL-004 | loop count=100 执行 100 次 | 100 项全 PASS | 边界 | PASS |
| CTRL-005 | loop count 0/101 编译拒绝（上限100） | 两者均 4xx | 边界 | PASS |
| CTRL-006 | while 条件 iteration&lt;=3 执行 3 次 | 3 次迭代 PASS | 常规 | PASS |
| CTRL-007 | while 恒真被 max_iterations=2 截断 | 2 次后终止 PASS | 边界 | PASS |
| CTRL-008 | parallel 2 路合法执行（含分支输出 ${branches.&#42;}） | 运行 PASS, 控制事件 PASS | 常规 | PASS |
| CTRL-009 | parallel 8 路合法执行 | 运行 PASS, 控制事件 PASS | 边界 | PASS |
| CTRL-010 | parallel 1/9 路编译拒绝（2&#126;8） | 两者均 4xx | 边界 | PASS |
| CTRL-011 | subflow 输入 ${sn} 与输出 ${subflows.节点.变量} | 运行 PASS（输出可引用） | 常规 | PASS |
| CTRL-012 | 嵌套容器 condition&gt;loop&gt;test 路径正确 | 2 项 PASS 且路径含 c1.then/l1[N] | 常规 | PASS |
| CTRL-013 | 非法节点类型拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-014 | 子流程循环引用拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-015 | 子流程缺失引用拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-016 | 子流程调用超过 6 层拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-017 | 结构嵌套超过 6 层拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-018 | 跨分支重复节点 id 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-019 | 控制流节点超过 500 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| CTRL-020 | 控制流 500 节点上限合法 | valid=true | 边界 | PASS |
| CTRL-021 | break_on_fail=True 失败后停止循环（1 次） | 运行 FAIL, 1 次迭代 | 常规 | PASS |
| CTRL-022 | break_on_fail=False 失败后继续循环（3 次） | 运行 FAIL, 3 次迭代 | 常规 | PASS |
| CTRL-023 | on_fail=continue 失败后继续执行后续项 | 运行 FAIL 但第二步 PASS | 常规 | PASS |
| CTRL-024 | max_iterations 超过 100 拒绝 | 4xx + 明确错误 | 边界 | PASS |
| ACT-001 | request/send/set/extract/print/sleep/assert 组合执行 | 运行 PASS, print 记录电压≈12 | 常规 | PASS |
| ACT-002 | extract 正则不匹配按测试项失败 | FAIL + 文本提数失败 | 常规 | PASS |
| ACT-003 | extract 不匹配时存 default 值 | 运行 PASS（default=9.9） | 常规 | PASS |
| ACT-004 | extract 灾难性回溯正则拒绝 | 4xx + 明确错误 | 边界 | PASS |
| ACT-005 | sleep 负数拒绝 | 4xx + 明确错误 | 边界 | PASS |
| ACT-006 | sleep 0 边界合法且可执行 | 运行 PASS | 边界 | PASS |
| ACT-007 | 非法动作类型 delay 拒绝（应为 sleep） | 4xx + 明确错误 | 边界 | PASS |
| ACT-008 | ${sn}/${station} 模板替换为运行实际值 | print SN=运行SN, 工站=运行工站 | 常规 | PASS |
| ACT-009 | 未定义变量断言判 FAIL 不崩溃 | 运行 FAIL（无 500） | 常规 | PASS |
| ACT-010 | print 未定义变量标注且不判失败 | PASS + 未定义的变量标注 | 常规 | PASS |
| ACT-011 | confirm 弹窗受理后继续执行 PASS | 受理 200 + 运行 PASS | 常规 | PASS |
| ACT-012 | input 越界值(101&gt;max100) 拒绝 422 | 4xx + 明确错误 | 边界 | PASS |
| ACT-013 | input 合法值受理后 PASS | 受理 200 + 运行 PASS | 常规 | PASS |
| ACT-014 | confirm 超时(1ms)判 FAIL | FAIL + 人工确认超时 | 边界 | PASS |
| ACT-015 | input min&gt;max 编译拒绝 | 4xx + 明确错误 | 边界 | PASS |
| ACT-016 | retries=2 必失败项共尝试 3 次 | FAIL, attempts=3 | 常规 | PASS |
| ACT-017 | sleep 超出测试项时限判超时 FAIL | FAIL + 超时限制 | 边界 | PASS |
| XLS-001 | 模板下载 200 且 openpyxl 可读（三张工作表） | 200, xlsx 类型, 含 测试流程/流程信息/说明 | 常规 | PASS |
| XLS-002 | 1 行有效数据导入 valid=true 含 definition | 200, valid=true | 常规 | PASS |
| XLS-003 | 导入的流程可实际执行 PASS | 运行 PASS | 常规 | PASS |
| XLS-004 | 多行(3行)有效数据导入 valid=true | 200, valid=true, 3 行 | 常规 | PASS |
| XLS-005 | 多行导入流程执行 PASS | 运行 PASS | 常规 | PASS |
| XLS-006 | 0 数据行导入返回明确错误 | valid=false + 没有测试项 | 边界 | PASS |
| XLS-007 | 未知列被忽略并给出警告 | valid=true + 警告含备注 | 常规 | PASS |
| XLS-008 | 缺「测试项名称」表头 422 | 4xx + 明确错误 | 边界 | PASS |
| XLS-009 | 非法数值超时列给出带行号列名错误 | valid=false + 超时(ms) 列错误 | 常规 | PASS |
| XLS-010 | retries=11 越界导入报错 | valid=false + 错误 | 边界 | PASS |
| XLS-011 | 超长单元格(30000字)不崩溃 | 200/422 明确响应 | 边界 | PASS |
| XLS-012 | 非法区间期望值报错 | valid=false + 期望值列错误 | 常规 | PASS |
| XLS-013 | 非xlsx/空体/multipart 均 422 | 三者均 4xx | 边界 | PASS |
| XLS-014 | 超过 5MB 上限 422 | 4xx + 明确错误 | 边界 | PASS |
| XLS-015 | 指定不存在的工作表 422 | 4xx + 明确错误 | 边界 | PASS |
| XLS-016 | 缺名称/首行缺协议/非法判定方式 均行级报错 | 三者 valid=false 带列名 | 常规 | PASS |
| XLS-017 | Excel 期望值上下限颠倒(13&#126;11)应报错 | valid=false + 期望值列错误 | 边界 | PASS |
| COMM-001 | 内置通讯项包含各基础协议和 SAD350 光栅尺 | {'carvera': 'carvera', 'can': 'can', 'jlink': 'jlink', 'tcp': 'tcp', 'mqtt': 'mqtt', 'bluetooth': 'bluetooth', 'simulator': 'simulator', 'serial': 'serial', 'modbus': 'modbus', 'wifi': 'wifi', 'sad350': 'modbus'} | 常规 | PASS |
| COMM-002 | 新建 simulator 通讯项 201 | 201, name 生成 | 常规 | PASS |
| COMM-003 | 新建 tcp 通讯项 201 | 201, name 生成 | 常规 | PASS |
| COMM-004 | PUT 修改 tcp 配置指向虚拟设备 | 200, port=8732 | 常规 | PASS |
| COMM-005 | PUT simulator 配置含自定义信号点表 | 200 | 常规 | PASS |
| COMM-006 | 同类型重复 label 409 | 409 + 明确错误 | 边界 | PASS |
| COMM-007 | 空白 label 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-008 | label 超过 40 字 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-009 | 不支持的协议类型 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-010 | PATCH 自定义项改名成功 | 200, label 更新 | 常规 | PASS |
| COMM-011 | PATCH 内置项改名 409 | 409 + 明确错误 | 边界 | PASS |
| COMM-012 | PATCH 空 label 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-013 | PATCH 同类型重复 label 409 | 409 + 明确错误 | 边界 | PASS |
| COMM-014 | PATCH 不存在项 404 | 404 + 明确错误 | 边界 | PASS |
| COMM-015 | PUT 非法编解码类型 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-016 | simulator 连接测试 ok=true | ok=true | 常规 | PASS |
| COMM-017 | tcp 虚拟设备连接测试 ok=true | ok=true | 常规 | PASS |
| COMM-018 | tcp 不存在端口连接测试失败有明确错误 | 4xx + 明确错误 | 边界 | PASS |
| COMM-019 | 连接测试不存在项 404 | 404 + 明确错误 | 边界 | PASS |
| COMM-020 | simulator 信号试读返回数值 | ok=true, volt=12.3 | 常规 | PASS |
| COMM-021 | 试读不存在信号 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-022 | 试读空 keys 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-023 | 删除内置项 409 | 409 + 明确错误 | 边界 | PASS |
| COMM-024 | 删除被启用流程引用的通讯项 409 并列出流程 | 409 + detail.scripts | 常规 | PASS |
| COMM-025 | 解除引用后删除通讯项成功 | 200 | 常规 | PASS |
| COMM-026 | 删除不存在项 404 | 404 + 明确错误 | 边界 | PASS |
| COMM-027 | comm-items 列表结构正确 | 含 name/label/protocol/summary | 常规 | PASS |
| COMM-028 | comm-items/{name}/signals 返回结构 | 200 + items | 常规 | PASS |
| COMM-029 | carvera 内置信号目录 83 个且关键信号齐备 | 83 个内置信号（builtin=true）+ 关键键名存在 | 常规 | PASS |
| COMM-030 | 不存在通讯项 signals 404 | 404 + 明确错误 | 边界 | PASS |
| COMM-031 | carvera 设备文件列表（仿真）200 | 200 + entries 列表 | 常规 | PASS |
| COMM-032 | carvera 设备路径非 /sd 开头 422 | 4xx + 明确错误 | 边界 | PASS |
| COMM-033 | PUT 重复信号键名 422 | 4xx + 明确错误 | 边界 | PASS |
| FRM-001 | sum8 校验帧 AA55+cmd1 | hex=AA 55 00 01 00 | 常规 | PASS |
| FRM-002 | xor8 校验 | hex=AA 55 00 01 FE | 常规 | PASS |
| FRM-003 | 4 种 crc16 算法标准向量正确 | modbus/xmodem/ccitt_false/arc 校验值正确 | 常规 | PASS |
| FRM-004 | 变量替换 uint16 ${cmd} | hex=AA 55 00 03 02 | 常规 | PASS |
| FRM-005 | length 自动长度字段 | hex=AA 55 07 03 | 常规 | PASS |
| FRM-006 | uint16 65536 溢出报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-007 | int16 -32769 溢出报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-008 | int16 下限 -32768 / uint16 上限 65535 合法 | hex=80 00 FF FF | 边界 | PASS |
| FRM-009 | 非法 hex / 奇数长度报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-010 | 奇数长度 hex 报错 | error 非空 | 边界 | PASS |
| FRM-011 | 未知校验算法报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-012 | 未知字段类型报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-013 | 空字段表报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-014 | 未定义变量报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-015 | int16 非整数 1.5 报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| FRM-016 | checksum 起始字节超出可用范围报错 | 200 + error 非空（预览契约） | 边界 | PASS |
| MISC-001 | 无硬件 serial-ports 返回 200 列表 | 200 + 列表（可空） | 常规 | PASS |
| MISC-002 | local-files 空路径列盘符/根目录 | 200 + entries | 常规 | PASS |
| MISC-003 | local-files 有效目录列出条目 | 200 + entries | 常规 | PASS |
| MISC-004 | local-files 不存在目录 422 | 4xx + 明确错误 | 边界 | PASS |
| MISC-005 | local-files 路径穿越 ../ 由管理员解析（设计允许） | 200（管理员可浏览任意目录） | 边界 | PASS |
| MISC-006 | local-files 超长路径(&gt;500) 422 | 4xx + 明确错误 | 边界 | PASS |
| DIS-001 | disable 后详情仍可取且 enabled=false | 200 + enabled=false | 常规 | PASS |
| DIS-002 | 禁用后扫码预检 404 | 404 + 明确错误 | 边界 | PASS |
| DIS-003 | 禁用后开始测试 404 | 404 + 明确错误 | 边界 | PASS |
| DIS-004 | PUT 重新启用后版本递增且可扫码 | version=2, enabled=true, can_start=true | 常规 | PASS |
| TCP-001 | TCP 虚拟设备 AA55 帧流程执行 PASS | 运行 PASS, 3 项 | 常规 | PASS |
| TCP-002 | TCP 响应帧头不符按拆分失败判 FAIL | FAIL + 响应拆分失败 | 常规 | PASS |

## hub_aggregation

厂内与跨站汇总 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_hub_aggregation.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| HA-001 | Hub/云端管理员登录 | 200/200 admin | 常规 | PASS |
| HA-002 | 主数据：3 产品 + 3 工站 | 201×6 | 常规 | PASS |
| HA-003 | 三台虚拟终端 ST-A/ST-B/ST-C 接入拿 token | 3 token | 常规 | PASS |
| HA-004 | 注入 15 份报告（6/5/4，4P2F/3P2F/2P2F，今日/-3天/-10天） | 全部 200 ok | 常规 | PASS |
| HA-005 | 调试运行注入（不同型号 MDL-X，验证绑定先到先得） | 200 | 常规 | PASS |
| HA-006 | 老化注入：2 任务×2 通道×3 轮=12 轮 | 200 cycles=6 / 200 cycles=6 | 常规 | PASS |
| HA-007 | 烧录 3 条+任务 / 扫码 4 条 / 终端审计 3 条注入 | 200 count=3/4/3 | 常规 | PASS |
| HA-008 | 今日看板 KPI 精确（tests/passed/failed/retests/units/yield/fpy/avg） | status=200; tests=13; passed=8; failed=5; retests=4; units=9; yield%=61.5; fpy%=55.6; avg_ms=30000 | 常规 | PASS |
| HA-009 | 今日自动返修（首测失败 4 / 复测合格 3 / 未修复 1 / 修复率 75%） | rework=4; fixed=3; unfixed=1; fix_rate%=75.0 | 常规 | PASS |
| HA-010 | 7d/30d/24h 区间计数精确（-3天计入7d，-10天仅30d） | 7d.tests=14; 7d.units=10; 7d.yield%=64.3; 7d.fpy%=60.0; 30d.tests=15; 30d.units=11; 30d.yield%=60.0; 30d.fpy%=54.5; 24h.tests=13 | 常规 | PASS |
| HA-011 | 30d 自动返修（含 -10天首测失败：rework5 fixed3） | rework=5; fixed=3; fix_rate%=60.0 | 常规 | PASS |
| HA-012 | 今日失败排行与注入失败项一致（电压3/焊点2） | 电压检查=3; 焊点检查=2; 条目数=2 | 常规 | PASS |
| HA-013 | 看板产品/工站过滤精确 | MDL-B.tests=5; MDL-B.yield%=60.0; ST-A.tests=6; ST-A.units=4 | 常规 | PASS |
| HA-014 | 看板扩展块：扫码4(放行2)/烧录3/老化12轮/MES启用 | scans.total=4; scans.allowed=2; flash.total=3; aging.cycles=12; mes.used=True | 常规 | PASS |
| HA-015 | 设置日目标 20 → 达成率 45%（9/20）；归 0 后不显示 | put=200; achievement%=45.0; reset=200; ach0=None | 边界 | PASS |
| HA-016 | 设置边界：-1/10000001/3651 拒；3650 与 0 合法 | 422/422/422/200/200 | 边界 | PASS |
| HA-017 | 非法 range 422 / 空 range 默认 today | 422 / 200 today | 边界 | PASS |
| HA-018 | 工站统计精确（ST-A 6/4/2 良率66.7 FPY50；ST-B 5/3/2；ST-C今日2） | A.tests=6; A.passed=4; A.failed=2; A.yield%=66.7; A.fpy%=50.0; A.units=4; A.runtime_s=180; B.tests=5; B.yield%=60.0; B.fpy%=66.7; C.tests=2; C.yield%=50.0; sum.tests=13; sum.units=9; sum.yield%=61.5 | 常规 | PASS |
| HA-019 | 测试项统计精确（电压10执行7过/焊点3执行1过/自检13全过） | items数=3; 总执行=26; 总pass=21; 总fail=5; 总rate%=80.8; volt.tests=10; volt.pass=7; volt.rate%=70.0; solder.tests=3; solder.fail=2; solder.rate%=33.3; self.tests=13; self.rate%=100.0 | 常规 | PASS |
| HA-020 | 单项明细 SPC 序列（7 个合格样本，规格 11.0&#126;12.5）/ 未知项 404 | status=200; n=7; lsl=11.0; usl=12.5; 未知项=404 | 边界 | PASS |
| HA-021 | 烧录统计精确（3条2成率66.7；jlink2/1 stlink1/1；fwA2条；CHIP-A任务1） | records=3; ok=2; rate%=66.7; avg_ms=5000; jobs=1; jlink.records=2; jlink.ok=1; stlink.rate%=100.0; fwA.records=2; chip.jobs=1 | 常规 | PASS |
| HA-022 | 老化统计精确（台按结束时间4/3/1 率75；轮按开始12/11/1 率91.7） | jobs=2; units=4; units_pass=3; units_fail=1; pass_rate%=75.0; cycles=12; cycles_pass=11; cycles_fail=1; cycle_rate%=91.7; hours=2.0; avg_cycles=3.0 | 常规 | PASS |
| HA-023 | 老化按任务（AGH1：2台1过1败 率50，6轮5过） | units=2; pass=1; fail=1; rate%=50.0; cycles=6; cycles_pass=5 | 常规 | PASS |
| HA-024 | 老化曲线数值=注入监控值（n6 min9.5 max12.2 mean/sigma 精确，FAIL 点保留） | n=6; min=9.5; max=12.2; mean=11.616666666666667; sigma=1.0419532938988516; last=9.5; 点值集合=[9.5, 11.9, 12.0, 12.0, 12.1, 12.2]; FAIL点数=1 | 常规 | PASS |
| HA-025 | 单通道曲线（ch2：n3 last9.5，通道 SN-AG2） | n=3; last=9.5; sn=SN-AG2 | 常规 | PASS |
| HA-026 | 曲线边界：缺参422/未知任务404/channel 0与1025、points9、rows20001 → 422 | 422/404/422/422/422/422 | 边界 | PASS |
| HA-027 | 终端审计精确（默认排除成功登录=2；logins=true=3；控制台留痕&gt;0） | 默认=2; 含登录=3; console&gt;0=True | 常规 | PASS |
| HA-028 | 统计边界：source非法/limit 0与501/range非法 → 422；未知工站空结构 | 422×4 / 200 tests=0 | 边界 | PASS |
| HA-029 | SN-01 跨站追溯（ST-A过+ST-B败，型号绑定先到先得 MDL-A） | tests=2; passed=1; first=PASS; rework=False; model=MDL-A; 工站集=['ST-A', 'ST-B']; scans=1 | 常规 | PASS |
| HA-030 | SN-02 复测追溯（首测FAIL rework=true 后合格 fixed=true） | tests=2; first=FAIL; rework=True; fixed=True | 常规 | PASS |
| HA-031 | SN-AG1 老化+烧录追溯（1台3轮1烧录，轮次只算本 SN） | aging_units=1; aging_cycles=3; flash=1; tests=0 | 常规 | PASS |
| HA-032 | SN 边界：无记录404带提示/空白422/超128字符422 | 404/422/422 | 边界 | PASS |
| HA-033 | 登记 3 条维修（PENDING/FIXED/SCRAP，report_no 自动带出型号工站） | s1=201; s2=201; s3=201; model=MDL-A; station=ST-A; flow=flowHA | 常规 | PASS |
| HA-034 | 看板手工维修精确（total3 fixed1 scrap1 pending1 平均28分 修复率33.3） | total=3; fixed=1; scrap=1; pending=1; avg_min=28; fix_rate%=33.3; VOLT=2; SOLDER=1 | 常规 | PASS |
| HA-035 | 维修不改写报告状态/良率（仍 FAIL，yield 仍 61.5） | status=FAIL; yield%=61.5; tests=13 | 常规 | PASS |
| HA-036 | SN-04 追溯含维修与烧录失败（repairs1 flash1 flash_failed1） | repairs=1; flash=1; flash_failed=1 | 常规 | PASS |
| HA-037 | 删 2 份后看板精确剔除（13→11；SN-02 首测改判 R03；rework4→3） | del=200; del2=200; tests=11; passed=8; failed=3; units=9; yield%=72.7; fpy%=66.7; rework=3; fixed=2 | 常规 | PASS |
| HA-038 | 删除联动工站统计与追溯（ST-A 5/4/1 80%；ST-B 4/3/1；SN-02 剩1次） | A.tests=5; A.yield%=80.0; B.tests=4; B.passed=3; SN-02.tests=1 | 常规 | PASS |
| HA-039 | 恢复后指标完全复原（13/8/5 units9 yield61.5 fpy55.6） | restore=200; tests=13; passed=8; units=9; yield%=61.5; fpy%=55.6 | 常规 | PASS |
| HA-040 | purge 后报告彻底消失（详情404；30d 15→14；追溯仅剩登记 tests=0） | purge=200; detail=404; 30d.tests=14; trace.tests=0 | 边界 | PASS |
| HA-041 | 清空回收站（count1→空→再清0；7d 回落到今日13） | count=1; trash=0; again=0; 7d.tests=13 | 边界 | PASS |
| HA-042 | 重复注入 run/aging/flash/scan/audit 幂等（duplicate=true，看板与统计完全不变） | 200×6 duplicate 计数不变 | 常规 | PASS |
| HA-043 | 管理页 limit 上界 200 合法 / 201、0、offset-1 → 422 | 200/422/422/422 | 边界 | PASS |
| HA-044 | 多条件组合过滤精确（ST-A+FAIL=2；ST-B+PASS=3；SN-04=2；ST-C=2） | A_FAIL=2; B_PASS=3; SN-04=2; ST-C=2 | 常规 | PASS |
| HA-045 | 日期边界：今日=13；from&gt;to 为空；非法日期 422 | today=13; inverted=0; bad1=422; bad2=422 | 边界 | PASS |
| HA-046 | 云端创建 site-a / site-b（201 + 站点 token） | 201×2 带 token | 常规 | PASS |
| HA-047 | Hub 上报配置指向云端 site-a + 连接测试 + 启用 | 200×3 | 常规 | PASS |
| HA-048 | 主数据上报追平（cursor==latest&gt;0） | cursor==latest | 常规 | PASS |
| HA-049 | 补传 13 份存活报告（queued=13，unsynced→0） | queued=13 unsynced=0 | 常规 | PASS |
| HA-050 | 云端 site-a 概览=Hub 精确一致（报告13/近24h13过8/产品3/工站3/revision 追平） | reports=13; recent=13; recent_pass=8; products=3; stations=3; revision=9; runs&gt;=13=True | 常规 | PASS |
| HA-051 | 历史老化/烧录不回补（启用前注入：云端 site-a 均为 0，符合 CLOUD_HUB.md） | aging_cycles=0; flash_records=0 | 常规 | PASS |
| HA-052 | 云端总览（未注入 site-b 前）：sites=2 totals.reports=13 | sites2 reports13 | 常规 | PASS |
| HA-053 | site-b 直报主数据（applied2 skipped0 applied_to2 latest2） | status=200; applied=2; skipped=0; applied_to=2; latest=2 | 常规 | PASS |
| HA-054 | site-b token 直注 2 份报告（站点通用账号免工站校验） | 200×2 | 常规 | PASS |
| HA-055 | 站点隔离：site-b 2份/1过/产品1工站1；site-a 不受影响仍13；totals=15=13+2 | b.reports=2; b.recent_pass=1; b.products=1; b.stations=1; a.reports=13; a.products=3; totals.reports=15; totals.runs=15 | 常规 | PASS |
| HA-056 | 云端看板/报告按站点隔离（site-b tests2 yield50；报告 b=2 全=15） | b.tests=2; b.passed=1; b.yield%=50.0; rep_b=2; rep_all=15 | 常规 | PASS |
| HA-057 | 云端 SN 追溯按站点归属（SN-01 只在 site-a；SN-X1 只在 site-b） | SN-01=['site-a']; SN-X1=['site-b'] | 常规 | PASS |
| HA-058 | revision 语义：旧版本 skipped；新版本 applied；空批 applied_to=since | old.applied=0; old.skipped=1; old.latest=2; new.applied=1; new.latest=3; empty.applied_to=5 | 常规 | PASS |
| HA-059 | 上报校验：revision0 / entity非法 / key空 → 422 | 422×3 | 边界 | PASS |
| HA-060 | 鉴权边界：终端token调hub转发403 / 错token云端401 / 匿名401 | 403/401/401 | 边界 | PASS |
| HA-061 | 站点编号边界：重复409 / 非法字符、空、横线开头 422 | 409/422/422/422 | 边界 | PASS |
| HA-062 | 重置站点 token：旧 token 401 / 新 token 可用 | 200/401/200 | 边界 | PASS |
| HA-063 | 停用站点拒收上报（401/403），启用后恢复 | 200/拒/200/200 | 边界 | PASS |
| HA-064 | 站点改名生效 / 空名 422 | 200 新名 / 422 | 边界 | PASS |
| HA-065 | 云端只读：业务写 403 / 不允许创建操作工 | 403/403/拒 | 边界 | PASS |
| HA-066 | 更新总览 200（version/platform）；GET /{platform} 无此路由（404/405） | 200 / 404或405 | 边界 | PASS |
| HA-067 | GitHub 配置：读/写合法（token 只写不读） | get=200; put=200; has_token=True; 回读has_token=True; 不回显token=True | 常规 | PASS |
| HA-068 | 配置边界：repo非法/proxy非http 422；空串清token；缺省token保留 | 422/422/清除/200 | 边界 | PASS |
| HA-069 | 删除不存在的更新包 → 404 | 404 | 边界 | PASS |
| HA-070 | BLOCKED：破坏性更新接口不执行 | install-self/github/pull/upload 会下载并替换安装，属破坏性操作，按任务约束禁止执行 | 边界 | PASS |

## hub_console

厂内控制台 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_hub_console.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| HCS-001 | 管理员 admin/〔测试口令已省略〕 登录 | 200 且角色 admin | 常规 | PASS |
| HCS-002 | me/features/login-hints/health 基础接口 | 全部 200 | 常规 | PASS |
| HCS-003 | 错误密码登录 401 / 未登录访问看板 401 | 401/401 | 边界 | PASS |
| HCS-004 | 创建操作工账号 | 201 | 常规 | PASS |
| HCS-005 | 操作工登录且可读看板 | 200/200 | 常规 | PASS |
| HCS-006 | 创建产品/工站主数据并列表 | 201×4 + 列表 200 | 常规 | PASS |
| HCS-007 | 主数据编号边界：空白/空码/重复 | 422/422/409 | 边界 | PASS |
| HCS-008 | 专属接入码生成 + 两台终端自助接入 | 201+200 拿到 token | 常规 | PASS |
| HCS-009 | 错误接入码 403 / device_id 过短 422 | 403/422 | 边界 | PASS |
| HCS-010 | ingest run 正常 + 重复幂等 | 200 ok / 200 duplicate | 常规 | PASS |
| HCS-011 | 同报告号不同内容 409 / run.id 非法 / 正式测试缺报告 422 | 409/422/422 | 边界 | PASS |
| HCS-012 | 未知工站 409 station_missing / 无 token 401 | 409+code / 401 | 边界 | PASS |
| HCS-013 | 批量注入 11 份报告（多产品/工站/日期，PASS+FAIL）+1 调试运行 | 全部 200 ok | 常规 | PASS |
| HCS-014 | 老化注入：2 任务 3 通道 6 轮次 | 200 cycles=5 / 200 cycles=1 | 常规 | PASS |
| HCS-015 | 烧录 2 条+任务 / 扫码 3 条 / 终端审计 2 条注入 | 200 count=2/3/2 | 常规 | PASS |
| HCS-016 | MES 状态事件改写报告 mes_status | 200 且 mes_status=SUCCESS | 常规 | PASS |
| HCS-017 | 终端心跳×2 + 握手 | 200×3 握手带工站 | 常规 | PASS |
| HCS-018 | 终端拉取主数据变更 | 200 且含 station 变更 | 常规 | PASS |
| HCS-019 | 终端推送主数据（BBM-300） | 200 接受 | 常规 | PASS |
| HCS-020 | 今日看板指标与注入数据一致 | tests=8 passed=5 units=7 yield=62.5% fpy≈57.1% | 常规 | PASS |
| HCS-021 | 返修自动统计（首测失败 3 / 复测合格 1） | rework=3 fixed=1 | 常规 | PASS |
| HCS-022 | 区间 24h/7d/30d 计数 | 7d=10 30d=11 24h=200 | 常规 | PASS |
| HCS-023 | 非法 range 422 / 空 range 默认 today | 422 / 200 today | 边界 | PASS |
| HCS-024 | 看板产品/工站过滤 | BBM-200=2 ST01=6 | 常规 | PASS |
| HCS-025 | 看板设置默认值 | 200 全 0 | 常规 | PASS |
| HCS-026 | 设置日目标 100 → 达成率 7%，0=不显示 | 200 achievement=7.0；0 合法 | 边界 | PASS |
| HCS-027 | 设置边界：日目标 -1/10000001、保留天数 3651 拒；3650 与 0 合法 | 422/422/422/200/200 | 边界 | PASS |
| HCS-028 | 看板扩展块：扫码/调试/烧录/老化/MES | scans3(1放行) debug1 flash2 aging6轮 mes.used | 常规 | PASS |
| HCS-029 | 老化统计今日口径（台按结束时间/轮次按开始） | jobs2 units3 pass2 fail1 rate≈2/3 cycles6 pass5 | 常规 | PASS |
| HCS-030 | 老化统计 7d 正常 / 非法 range 422 / 未知工站空结构不 500 | 200/422/200 空结构 | 边界 | PASS |
| HCS-031 | 老化监控变量曲线（voltage n=5，通道详情） | 200 voltage.n=5 channel.sn=SN-AG1 | 常规 | PASS |
| HCS-032 | 曲线缺参 422 / 未知任务 404 / channel 越界 0/1025 → 422 | 422/404/422/422 | 边界 | PASS |
| HCS-033 | points 9/2001、rows 20001 拒；下界 10 合法 | 422/422/422/200 | 边界 | PASS |
| HCS-034 | 烧录统计今日（2 条成功率 50%，1 任务） | records2 ok1 rate50.0 jobs1 | 常规 | PASS |
| HCS-035 | 测试项分析（列表含电压检查/单项明细/未知项 404） | 200 含电压检查 / 200 明细 / 404 | 边界 | PASS |
| HCS-036 | 工站效率（ST01/ST02 有测试量，心跳后有在线时长） | 200 含两工站 | 常规 | PASS |
| HCS-037 | 操作日志：终端注入记录 + 控制台写操作 | terminal 含 test.start；console events&gt;0 | 常规 | PASS |
| HCS-038 | 操作日志 source 非法 / limit 0/501 → 422 | 422×3 | 边界 | PASS |
| HCS-039 | 老化 seq 陈旧快照丢弃 + 通道换绑归档旧台 | dropped≥1；SN-AG1 追溯仍有老化记录 | 边界 | PASS |
| HCS-040 | 老化任务墓碑：删除后晚到数据拒收、曲线 404 | dropped≥1 且 metrics 404 | 边界 | PASS |
| HCS-041 | 报告列表默认 total=12 | 200 total=12 | 常规 | PASS |
| HCS-042 | SN 模糊 + FAIL 过滤 | SN-A=6 FAIL=5 | 常规 | PASS |
| HCS-043 | status/mes_status 非法值 422 | 422/422 | 边界 | PASS |
| HCS-044 | 日期/工站/型号+MES 过滤 | 今日=8 ST02=2 BBM-100+SUCCESS=5 | 常规 | PASS |
| HCS-045 | 日期倒置为空 / 非法日期 422 | 空/422/422 | 边界 | PASS |
| HCS-046 | 分页边界：limit 0/201、offset -1 拒；超大 offset 空；limit=1 两页不重叠 | 422×3 / 空 items / 两页不同报告 | 边界 | PASS |
| HCS-047 | 缺失报告详情/下载 404 | 404/404 | 边界 | PASS |
| HCS-048 | 报告详情 + 下载 JSON 与注入完全一致 | 下载内容==注入 report_json | 常规 | PASS |
| HCS-049 | 回收站链：删除→重复 409→回收站可见→恢复→再恢复 409 | 200/409/total1/200/409 | 边界 | PASS |
| HCS-050 | 未删直接 purge 409 → 删除→purge→详情 404 | 409/200/200/404 | 边界 | PASS |
| HCS-051 | 回收站报告不计入看板（删→7 恢复→8） | 7 / 8 | 边界 | PASS |
| HCS-052 | 清空回收站 count=2 → 空 → 再清 count=0 | 2/0/0 | 边界 | PASS |
| HCS-053 | 管理页报告变体列表+下载 | 200/200 JSON | 常规 | PASS |
| HCS-054 | 报告制品文件丢失 → 410 | 410 | 边界 | PASS |
| HCS-055 | 登记维修：report_no 自动带出产品/工站/流程 | 201 自动填充 | 常规 | PASS |
| HCS-056 | 维修 CRUD + 列表过滤 | 201/200/FIXED/200/404/total1 | 常规 | PASS |
| HCS-057 | 维修 sn 空白 / result 非法 / 工时 -1 与 100001 → 422 | 422×4 | 边界 | PASS |
| HCS-058 | 关联不存在的报告 404 | 404 | 边界 | PASS |
| HCS-059 | 字典外故障码登记/修改均 422（提示先维护字典） | 422/422 提示不在字典里 | 边界 | PASS |
| HCS-060 | 故障码字典：列表带 in_use / 小写转大写 / 在用编码保留不删 | 列表 VOLT in_use=1 SOLDER=0；SOLDER 大写；VOLT kept_in_use 且仍在列表 in_use=1 | 常规 | PASS |
| HCS-061 | 字典边界：重复 409 / 空名 422 / 非法码 422 / 超长 422 | 409/422/422/422 | 边界 | PASS |
| HCS-062 | 维修列表非法 result/日期/limit → 422 | 422×3 | 边界 | PASS |
| HCS-063 | 维修联动：报告状态不被改写，看板 manual 计数 | 报告仍 FAIL；manual.total=1 | 常规 | PASS |
| HCS-064 | SN 全链路追溯（测试+维修+时间线；复测 SN 两次测试） | SN-A4 tests1 repairs1 timeline≥2；SN-A2 tests2 | 常规 | PASS |
| HCS-065 | SN 无记录 404 带提示 / 空白 422 / 超 128 字符 422 | 404/422/422 | 边界 | PASS |
| HCS-066 | 特殊字符 SN 注入并追溯 | 200/200 原样返回 | 边界 | PASS |
| HCS-067 | 新建流程草稿（version=0）/ 缺名称 422 | 201 v0 / 422 | 边界 | PASS |
| HCS-068 | 校验：合法 valid=true / 非法 valid=false+errors | true / false+errors | 常规 | PASS |
| HCS-069 | 发布 v1 + 下发进度（2 台均未拉） | v1 total2 synced0 | 常规 | PASS |
| HCS-070 | 终端拉取后 synced=1 | synced=1 | 常规 | PASS |
| HCS-071 | 草稿并发保护：expected_draft_at 不符 409 / 相符 200 | 200/409/200 | 边界 | PASS |
| HCS-072 | 再发布 v2 / 无草稿 409 / 内容不变不升版 | v2 / 409 / changed=false v2 | 边界 | PASS |
| HCS-073 | 停用/启用已发布；未发布停用 409 | 200 false / 200 / 409 | 边界 | PASS |
| HCS-074 | 放弃草稿 / view=published / 非法 view+include 422 | 200/200 无草稿/422/422/带 definition | 边界 | PASS |
| HCS-075 | 删除未发布流程（连草稿）→ 404 | 200/404 | 常规 | PASS |
| HCS-076 | 删除已发布流程：列表消失 + 变更日志下发 delete | 200 / 列表无 / delete 变更 | 常规 | PASS |
| HCS-077 | 上传合法固件（sha256 一致，file_ok） | 201 sha 一致 / file_ok | 常规 | PASS |
| HCS-078 | 固件边界：空文件/非法名/点开头/超长名 → 422 | 422×4 | 边界 | PASS |
| HCS-079 | 同名重传 = 新版本（内容 sha 更新） | 201 v1.1 新 sha | 常规 | PASS |
| HCS-080 | 超限固件 512MB+1 → 422 | 422 | 边界 | PASS |
| HCS-081 | 校验通过 / 篡改后 409 / 恢复后通过 | 200/409/200 | 边界 | PASS |
| HCS-082 | 烧录流程引用未登记固件 → 发布 422 | 422 固件未登记 | 边界 | PASS |
| HCS-083 | 上传固件后烧录流程发布成功 | 200 v1 | 常规 | PASS |
| HCS-084 | 被发布流程引用的固件删除 → 409 | 409 | 边界 | PASS |
| HCS-085 | 解除引用后删除 200 / 终端下载字节一致 / 未知固件 404 | 200 / 字节一致 / 404 | 常规 | PASS |
| HCS-086 | 导入模板下载（xlsx 魔数） | 200 PK | 常规 | PASS |
| HCS-087 | Excel 导入：正常 2 步 / 空与坏文件 422 / 行错误 200+errors | 200 2步 / 422 / 422 / 200+errors | 边界 | PASS |
| HCS-088 | 控制台写操作留痕（admin 发布/登记等） | 200 含 admin 记录 | 常规 | PASS |
| HCS-089 | 操作工越权写被拒并留痕 | 403 且存在越权拒绝记录 | 常规 | PASS |
| HCS-090 | 审计过滤 username + 分页不重叠；limit 0/501、offset -1 → 422 | 200 全 admin / 两页不同 / 422×3 | 边界 | PASS |
| HCS-091 | 上报默认状态（未启用、无 token） | 200 enabled=false has_token=false | 常规 | PASS |
| HCS-092 | 未配置：sync 200（disabled）/ test 422 | 200/422 | 边界 | PASS |
| HCS-093 | 配置边界 interval 4/601、timeout 2/301、启用缺 url/token → 422 | 422×5 | 边界 | PASS |
| HCS-094 | 配置虚拟 MES + 测试连接（未启用也能测） | 200/200 | 常规 | PASS |
| HCS-095 | 启用后 sync：主数据追平 + 云端收到报文 | cursor==latest 且 MES 收到 | 常规 | PASS |
| HCS-096 | 补传历史报告（启用前的数据） | queued≥10 且 unsynced→0 | 常规 | PASS |
| HCS-097 | backfill 边界 days 3651/limit 0 → 422；重复补传不重复 | 422/422/queued=0 | 边界 | PASS |
| HCS-098 | 云端不可达（关闭端口）：test 422 + last_error | 422 且 last_error 非空 | 边界 | PASS |
| HCS-099 | 云端拒绝主数据 → 上报失败列表有记录 | errors 含 master 记录 | 常规 | PASS |
| HCS-100 | 忽略失败记录 → 列表移除 | 200 且不再列出 | 常规 | PASS |
| HCS-101 | 忽略不存在的失败记录应 404 | 404 | 边界 | PASS |
| HCS-102 | 失败列表 limit 0/501 → 422 | 422/422 | 边界 | PASS |
| HCS-103 | 终端 token 调云端主数据转发接口 → 403 | 403 | 边界 | PASS |
| HCS-104 | 系统概览/主数据/上行批次/实时状态 | 全部 200，live.supported | 常规 | PASS |
| HCS-105 | 手动登记设备/列表/重置 token/停用启用 | 201 token / 200 / 新 token / false / 200 | 常规 | PASS |
| HCS-106 | 自助接入管理：查询/开放/通用码/专属码作废/不存在 404/关闭 | 200/open/通用码/201/200/404/off | 边界 | PASS |
| HCS-107 | 通讯项 CRUD | 201/200/200/200 | 常规 | PASS |
| HCS-108 | 主数据修改/删除；被引用产品删除 409 | 200/200/409/200 | 边界 | PASS |
| HCS-109 | 操作工写接口全部 403（维修/删报告/上报配置/建流程/回收站/看板设置） | 403×6 | 边界 | PASS |
| HCS-110 | 账号管理：改密/授权后可维修/退出/停用拒登/重置密码/列表/删号 | 改密200 授权后201 退出200 停用401 删号200 | 边界 | PASS |

## hub_edge

厂内服务边界条件 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_hub_edge.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| HUB-001 | 环境健康检查与管理员登录、静默终端同步 | 组内 5 项断言全部通过 | 常规 | PASS |
| HUB-002 | 空库看板结构：overview/live/batches | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-003 | 未登录/无 token 访问拒绝 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-004 | 登录错误与会话恢复、login-hints 公开 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-005 | 建用户密码长度边界 7/8/128/129 | 组内 4 项断言全部通过 | 边界 | PASS |
| HUB-006 | 建用户重复名/非法角色/用户名长度 1/33 | 组内 4 项断言全部通过 | 边界 | PASS |
| HUB-007 | operator 权限：账号/管理写 403、读开放 | 组内 6 项断言全部通过 | 常规 | PASS |
| HUB-008 | engineer 权限：管理路径 403、scripts 功能放行 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-009 | 停用/启用账号与登录联动 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-010 | 重置密码边界 7/8 与自助改密校验 | 组内 4 项断言全部通过 | 边界 | PASS |
| HUB-011 | 删除用户规则：须停用、404、不可停用自己 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-012 | 功能配置校验与退出登录 | 组内 5 项断言全部通过 | 常规 | PASS |
| HUB-013 | 接入方式设置与开放接入发 token | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-014 | enroll 字段边界：device_id 7/65、station 65/&#42; | 组内 4 项断言全部通过 | 边界 | PASS |
| HUB-015 | 通用码生成、错误码 403、同工站多台终端并存（不顶替） | 组内 5 项断言全部通过 | 常规 | PASS |
| HUB-016 | 专属码有效期边界 0/1/365/366 与工站 &#42; | 组内 5 项断言全部通过 | 边界 | PASS |
| HUB-017 | 专属码绑定、错工站/换设备拒绝、同设备换发 | 组内 5 项断言全部通过 | 常规 | PASS |
| HUB-018 | 专属码接入同工站的另一台电脑：并存、不顶替，原设备 token 仍有效 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-019 | 作废专属码：拒绝接入、幂等、404 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-020 | 关闭接入、通用码重生成旧码立即作废 | 组内 5 项断言全部通过 | 常规 | PASS |
| HUB-021 | 终端保存同步配置（接入码） | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-022 | 同步配置越界拒绝：interval 4/601、timeout 2/121、url 501 | 组内 5 项断言全部通过 | 边界 | PASS |
| HUB-023 | 同步配置上下界放行：interval 5/600、timeout 3/120 | 组内 4 项断言全部通过 | 边界 | PASS |
| HUB-024 | 测试连接自动接入与同步状态 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-025 | Hub 设备列表出现终端、再次测试 enrolled=false | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-026 | 错误地址/未启用同步测试连接 502 与恢复 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-027 | 终端 operator 同步权限 403 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-028 | conflicts/errors 分页边界与不存在 id 404 | 组内 5 项断言全部通过 | 边界 | PASS |
| HUB-029 | 手动创建设备：同工站可多台（各自独立 token）、非法工站拒绝 | 组内 6 项断言全部通过 | 边界 | PASS |
| HUB-030 | 握手鉴权、device_id 边界与绑定冲突 | 组内 5 项断言全部通过 | 边界 | PASS |
| HUB-031 | 运行包鉴权与 run.id 边界（路径/保留名/101/100） | 组内 7 项断言全部通过 | 边界 | PASS |
| HUB-032 | 完整运行包上行、报告可见、幂等与同报告号冲突 | 组内 5 项断言全部通过 | 常规 | PASS |
| HUB-033 | 调试运行无报告放行 | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-034 | 运行包 flow_version 非数字 → 应 4xx | 4xx（非法载荷被拒绝） | 边界 | PASS |
| HUB-035 | scan 合法事件批上行 | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-036 | scan events 为数字 → 应 4xx | 4xx（非法载荷被拒绝） | 边界 | PASS |
| HUB-037 | scan 事件 id 非数字 → 应 4xx | 4xx（非法载荷被拒绝） | 边界 | PASS |
| HUB-038 | audit 合法记录批上行 | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-039 | audit records 为数字 → 应 4xx | 4xx（非法载荷被拒绝） | 边界 | PASS |
| HUB-040 | flash 合法记录+任务上行 | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-041 | flash records 为数字 → 应 4xx | 4xx（非法载荷被拒绝） | 边界 | PASS |
| HUB-042 | flash job.id 非数字 → 应 4xx | 4xx（非法载荷被拒绝） | 边界 | PASS |
| HUB-043 | aging 合法快照与缺任务 id 拒绝 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-044 | aging channel_no 非数字 → 应 4xx | 4xx（非法载荷被拒绝） | 边界 | PASS |
| HUB-045 | aging 旧 seq 快照被丢弃 | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-046 | report-state 删除/恢复/purge 全链与非法请求 | 组内 9 项断言全部通过 | 常规 | PASS |
| HUB-047 | 心跳合法与 device_id/queue/cursor/total 边界 | 组内 5 项断言全部通过 | 边界 | PASS |
| HUB-048 | 设备停用拒上行、启用恢复（同工站多台时按 device_pk 指定，互不影响） | 组内 6 项断言全部通过 | 常规 | PASS |
| HUB-049 | token 重置：旧 token 失效、新 token 重新绑定（按 device_pk，不影响同工站其它终端） | 组内 5 项断言全部通过 | 常规 | PASS |
| HUB-050 | uplink/master 设备 token 403、无 token 401 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-051 | Hub 产品 CRUD 边界（编号空/65/空白/64、重复、改名、404） | 组内 8 项断言全部通过 | 边界 | PASS |
| HUB-052 | Hub 工站创建与非法编号/重复拒绝 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-053 | 上行工站校验：未知 409 station_missing、空白 422 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-054 | 产品删除：引用保护 409、幂等、404 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-055 | 通讯项 CRUD：内置目录、自动命名、非法名/占用/重复、404 | 组内 10 项断言全部通过 | 常规 | PASS |
| HUB-056 | Hub 主数据列表 mode=hub | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-057 | v1 push：新产品、同内容幂等、版本过期 409 带 remote | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-058 | v1 push 边界：entity=firmware、key 空/121 | 组内 3 项断言全部通过 | 边界 | PASS |
| HUB-059 | v1 push 按正确 base_revision 删除 | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-060 | changes 全量/增量与 since/limit/wait 边界 | 组内 8 项断言全部通过 | 边界 | PASS |
| HUB-061 | 长轮询 wait 期间新变更立即唤醒 | 组内 1 项断言全部通过 | 边界 | PASS |
| HUB-062 | 终端 sync-now 下行：游标追上、产品/工站一致 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-063 | 终端本地产品自动推送到 Hub | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-064 | 版本冲突进入列表、远端覆盖本地 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-065 | fork 处理冲突生成 FORK2 副本 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-066 | discard 处理冲突并清零 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-067 | Hub 新增/删除产品下行到终端 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-068 | 模拟器主数据同步（products+stations） | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-069 | 绑定 MES 产品的流程推送被拒、记入错误列表 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-070 | Hub 补建产品后重试错误解决、流程到达 Hub | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-071 | backfill 全量上传（含 MES 来源产品/工站） | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-072 | 终端建运行产品与仿真流程 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-073 | 仿真测试 #1：扫码预检/启动/完成 PASS | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-074 | 仿真测试 #2：扫码预检/启动/完成 PASS | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-075 | 两条运行报告自动上行到 Hub | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-076 | backfill-data 全量补传与幂等 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-077 | backfill-data 日期边界：非法格式 422、until&lt;since 排队 0 | 组内 3 项断言全部通过 | 边界 | PASS |
| HUB-078 | Hub 停机：错误记录、数据积压、连接 502 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-079 | Hub 恢复：重启、积压清空、补推、错误清除 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-080 | 有数据后 overview 计数正确 | 组内 1 项断言全部通过 | 常规 | PASS |
| HUB-081 | live 实时状态与汇总一致 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-082 | batches 多类批次与 limit 边界 | 组内 3 项断言全部通过 | 边界 | PASS |
| HUB-083 | 报告过滤与 limit 边界、未登录 401 | 组内 3 项断言全部通过 | 边界 | PASS |
| HUB-084 | 固件上传与名称/空文件边界 | 组内 4 项断言全部通过 | 边界 | PASS |
| HUB-085 | v1 下载固件内容哈希一致与 401/404 | 组内 3 项断言全部通过 | 常规 | PASS |
| HUB-086 | 固件 verify 与终端自动同步下载 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-087 | 固件删除下行到终端 | 组内 2 项断言全部通过 | 常规 | PASS |
| HUB-088 | 未配置云端 uplink：状态可读、测试/启用 422 不崩溃 | 组内 4 项断言全部通过 | 常规 | PASS |
| HUB-089 | 接入码节流：成功重置后 8 次失败封锁 429 | 组内 3 项断言全部通过 | 边界 | PASS |
| HUB-090 | 登录节流：8 次失败后 429 | 组内 2 项断言全部通过 | 边界 | PASS |

## multi_conflict

多终端冲突 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_multi_conflict.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| MC-001 | 环境健康：Hub role=hub，三终端正常 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-002 | 四端管理员登录、终端初始关闭后台同步/发现 | 组内 7 项断言全部通过 | 常规 | PASS |
| MC-003 | 三终端 station_id 改为不同值（MC-E1/E2/E3） | 组内 6 项断言全部通过 | 常规 | PASS |
| MC-004 | 空库总览为零、未登录/无 token 拒绝 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-005 | 接入方式初始关闭：自助接入 403、非法方式 422 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-006 | 开放接入：T1 注册成功发 token | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-007 | 开放接入同 station_code 第二台 → 200 并存（独立设备行与 token，不顶替） | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-008 | T2/T3 各自工站开放接入成功 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-009 | 三终端握手绑定 device_id，hub_id 一致 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-010 | 握手工站不一致 409、token 已绑定异设备 409 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-011 | 通用接入码：三终端各自工站注册成功 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-012 | 通用码接入同工站的另一台电脑：200 并存，原终端 token 仍有效 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-013 | 专属码首次使用：新电脑接入并独占该码；原终端不被顶替、token 仍有效 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-014 | 已用专属码换设备再接 → 403（一码一机） | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-015 | 专属码配错工站 → 403 | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-016 | token 重置：旧 token 401、新 token 可用、解绑后可重新自助接入 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-017 | 接入审计：成功与被拒均留痕 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-018 | 接入字段边界：device_id 7/65、station 65/&#42; → 422 | 组内 4 项断言全部通过 | 边界 | PASS |
| MC-019 | Hub 主数据种子：产品 A/B + 9 个工站 | 组内 11 项断言全部通过 | 常规 | PASS |
| MC-020 | T1 推送产品 MC-CPX 版本A → 200 带 revision | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-021 | T2 同产品 base0 版本B → 409 带远端（版本A） | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-022 | T2 按正确基线推版本B 成功；T1 旧基线被拒；Hub 保留版本B | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-023 | T3 同内容重复推送幂等（revision 不变） | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-024 | 两终端并发推同一产品（同基线不同内容）：一成一拒，不互相覆盖 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-025 | 两终端推同一 flow_uid：T1 v1 成功，T2 同版本不同内容 409 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-026 | T2 升版 v2 成功；T1 旧版被拒；T3 拉取到 v2 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-027 | 三真实终端经各自 station_id 接入 Hub（open/code），设备列表共 12 台（同工站并存不合并） | 组内 7 项断言全部通过 | 常规 | PASS |
| MC-028 | t1 下行同步：游标追上、本地含 Hub 产品 | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-029 | 终端本地改产品 vs Hub 改产品 → 版本冲突进入终端冲突列表 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-030 | 冲突后服务端覆盖本地；fork 另存本地副本 MC-CPX-FORK2 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-031 | discard 清零剩余冲突 | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-032 | 主数据推送/拉取边界：key 空、entity=firmware、limit 0/501 → 422 | 组内 4 项断言全部通过 | 边界 | PASS |
| MC-033 | 同 SN 跨工站：T1 产品A、T2 产品B 各上报一份报告 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-034 | 两份报告都留档，SN 查询可见两条（工站/型号各异） | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-035 | SN 谱系型号绑定只认第一次（产品A） | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-036 | 后到扫码（异型号放行/拦截）不改写已绑定型号 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-037 | 同 report_no 不同内容跨终端 → 第二个 409，原报告内容不变 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-038 | 同 report_no 相同内容跨终端 → 幂等 duplicate，不产生双份 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-039 | 同工站同 run_id 同报告号不同内容 → 409 | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-040 | 不同工站相同 run_id（不同报告号）→ 409 run_station_conflict，先到的报告保留 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-041 | 同工站相同 run_id 不同报告号 → 409 run_report_conflict，原报告不丢 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-042 | 调试运行无报告放行（两工站）；run.id 非法/缺报告 422 | 组内 4 项断言全部通过 | 边界 | PASS |
| MC-043 | T2 对 T1 报告 delete → ignored 且数据不变 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-044 | T2 对 T1 报告 restore → ignored | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-045 | T2 对 T1 报告 purge → ignored 且报告仍在 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-046 | T2 对 T1 报告 mes → ignored 且 MES 状态不变 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-047 | 越权尝试记入审计（终端越权上报） | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-048 | T1 对自己报告 delete→回收站可见→restore→恢复 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-049 | purge 不在回收站的报告 → ignored；delete 后 purge 彻底删除 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-050 | 跨工站代传归属：T2 替 MC-P1 传报告，T3 越权 ignored，T2/T1 可管理 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-051 | report-state 未知报告 ignored、非法 action/缺 report_no 422 | 组内 3 项断言全部通过 | 边界 | PASS |
| MC-052 | 本终端 MES 状态 seq 乱序：旧 seq 不回退 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-053 | 3 终端并发上行 30 份不同报告 → Hub 精确 30、无重复 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-054 | 同批次 30 份并发重发 → 全幂等 duplicate，总数不增 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-055 | 并发首次上行同一新报告号（check-then-insert 竞态）→ 不应 500/重复 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-056 | 老化批次 seq 乱序：先 seq2 后 seq1，旧快照被丢弃 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-057 | 烧录台任务 seq 乱序：先 seq5 DONE 后 seq4 RUNNING，状态不回退 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-058 | scan/audit 同 local_id 跨工站不合并（批次键 = 设备前缀 + batch_id） | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-059 | 真实终端 t1 跑仿真测试 → 报告按 MC-E1 自动上行 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-060 | Hub 停用 T2 → ingest/handshake 401，历史数据保留；同工站另一台不受影响 | 组内 6 项断言全部通过 | 常规 | PASS |
| MC-061 | 被停用的那台自助接入 403；启用后 ingest 恢复 | 组内 3 项断言全部通过 | 常规 | PASS |
| MC-062 | 接入方式切 off：新注册 403，已接入终端不受影响 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-063 | 总览报告数与账本精确一致 | 组内 1 项断言全部通过 | 常规 | PASS |
| MC-064 | 总览运行数/审计数与账本一致 | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-065 | 各工站报告数与账本精确一致 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-066 | 设备总数 12、主数据产品/流程/工站计数一致 | 组内 4 项断言全部通过 | 常规 | PASS |
| MC-067 | 批次多类覆盖与 limit 边界 | 组内 3 项断言全部通过 | 边界 | PASS |
| MC-068 | SN-X 最终追溯一致（purge 后剩 1 份有效，谱系仍绑 A） | 组内 2 项断言全部通过 | 常规 | PASS |
| MC-069 | 报告/追溯查询边界：limit 0、空 SN、未知 SN | 组内 3 项断言全部通过 | 边界 | PASS |
| MC-070 | 上行工站不在主数据 → 409 station_missing；老化缺 id/seq 非整 422 | 组内 4 项断言全部通过 | 边界 | PASS |
| MC-071 | 三终端并发心跳 → 实时看板在线，汇总一致 | 组内 2 项断言全部通过 | 常规 | PASS |

## regression

历史缺陷回归 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_regression.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| RG-001 | BUG-01 run.flow_version='abc' → 422 带字段名 | HTTP 422 且含「run.flow_version」 | 边界 | PASS |
| RG-002 | BUG-02 scan events=5 → 422 带字段名 | HTTP 422 且含「events」 | 边界 | PASS |
| RG-003 | BUG-03 scan events[0].id='abc' → 422 带字段名 | HTTP 422 且含「events[].id」 | 边界 | PASS |
| RG-004 | BUG-04 audit records=5 → 422 带字段名 | HTTP 422 且含「records」 | 边界 | PASS |
| RG-005 | BUG-05 flash records=5 → 422 带字段名 | HTTP 422 且含「records」 | 边界 | PASS |
| RG-006 | BUG-06 flash job.id='abc' → 422 带字段名 | HTTP 422 且含「job.id」 | 边界 | PASS |
| RG-007 | BUG-07 aging channels[0].channel_no='abc' → 422 带字段名 | HTTP 422 且含「channels[].channel_no」 | 边界 | PASS |
| RG-008 | 补充 scan events=[1] 混非对象元素 → 422 对象数组 | HTTP 422 且含「events」 | 边界 | PASS |
| RG-009 | 补充 run.flow_version=true（布尔）→ 422 | HTTP 422 且含「run.flow_version」 | 边界 | PASS |
| RG-010 | 补充 run.flow_version='1.5'（浮点字符串）→ 422 | HTTP 422 且含「run.flow_version」 | 边界 | PASS |
| RG-011 | 补充 run.flow_version='7'（数字字符串）→ 不冒 500（按数字接收） | 200 ok（int('7') 安全转换） | 边界 | PASS |
| RG-012 | BUG-06 关联 文档字段 jobs=[{id:'abc'}] → 422 或被处理（不得静默丢弃） | 422 带字段名，或 200 且 count&gt;=1 | 边界 | PASS |
| RG-013 | BUG-19 跨工站同 run_id 不同报告号 → 409 run_station_conflict | HTTP 409 | 边界 | PASS |
| RG-014 | BUG-19 第一份数据完好（SH1 一份、工站 RG-P1；SH2 未留档） | SH1=1/RG-P1，SH2=0 | 常规 | PASS |
| RG-015 | BUG-20 同工站同 run_id 不同报告号 → 409 run_report_conflict，原报告不动 | 409 run_report_conflict 且 SH1 仍 1 份 | 边界 | PASS |
| RG-016 | BUG-21 并发首传同号同内容 → 全 &lt;500、一成一 duplicate、库里精确 1 份 | [200,200] 且 1 duplicate 且 total=1 | 边界 | PASS |
| RG-017 | BUG-21 并发同号不同内容 → 一成一 409、库里 1 份 | [200,409] 且 total=1 | 边界 | PASS |
| RG-018 | BUG-17 defect_code='不存在的故障码!!' → 422 | HTTP 422 且含「字典」 | 边界 | PASS |
| RG-019 | BUG-17 字典内故障码与留空仍放行（201） | 两个 201 | 常规 | PASS |
| RG-020 | BUG-17 修改时字典外故障码同样 422 | HTTP 422 | 边界 | PASS |
| RG-021 | BUG-18 DELETE /api/hub/uplink/errors/999999 → 404 | HTTP 404 | 边界 | PASS |
| RG-022 | BUG-09 station_id=' ' → 422 | HTTP 422 | 边界 | PASS |
| RG-023 | BUG-09 sn_pattern=' ' → 422 | HTTP 422 | 边界 | PASS |
| RG-024 | BUG-09 默认操作员纯空白 → 422 | HTTP 422 | 边界 | PASS |
| RG-025 | BUG-09 正常值仍 200 且生效 | 200 station_id=RG-T1 operator=rgop | 常规 | PASS |
| RG-026 | BUG-09 空白拒收后原设置未被清空 | sn_pattern 非空 | 常规 | PASS |
| RG-027 | BUG-10 251 字符文件名 → 不再 500（422 可读或 201） | 201 或 422 可读错误 | 边界 | PASS |
| RG-028 | BUG-10 255 字符边界 → 不再 500（422 可读或 201） | 201 或 422 可读错误 | 边界 | PASS |
| RG-029 | BUG-11 冒号名 bb:bad.bin → 422 | HTTP 422 | 边界 | PASS |
| RG-030 | BUG-11 非法字符 &lt; &gt; " &#124; ? &#42; 全部 422 | 6x422 | 边界 | PASS |
| RG-031 | BUG-11 结尾点/空格 → 422 | [422,422] | 边界 | PASS |
| RG-032 | BUG-11 Windows 保留名 CON/NUL/COM1 → 422 | 3x422 | 边界 | PASS |
| RG-033 | BUG-11 固件仓无垃圾宿主文件（bb 等 0 字节残留） | 仅 firmware.json/blobs | 边界 | PASS |
| RG-034 | 正常固件上传 rg_fw.bin → 201（后续烧录用） | HTTP 201 | 常规 | PASS |
| RG-035 | BUG-12 between expected=[10,1] 保存 → 422 且提示下限 | 422 含「下限」 | 边界 | PASS |
| RG-036 | BUG-12 正常 [1,10] 仍可保存 → 201 | HTTP 201 | 常规 | PASS |
| RG-037 | BUG-12 Excel 期望 13&#126;11 → 拒绝/valid=false 且提示下限 | 200 valid=false（errors 含下限）或 422 | 边界 | PASS |
| RG-038 | BUG-12 Excel 正常 11&#126;13 → valid=true | 200 valid=true | 常规 | PASS |
| RG-039 | BUG-13 channels=true → 422（不再 lax 强转 1） | HTTP 422 | 边界 | PASS |
| RG-040 | BUG-13 duration_minutes=true → 422 | HTTP 422 | 边界 | PASS |
| RG-041 | BUG-13 script_id='1' 文本数字 → 422（严格整数） | HTTP 422 | 边界 | PASS |
| RG-042 | BUG-13 channels=2 正常建任务 | 201 且 2 通道 | 常规 | PASS |
| RG-043 | BUG-16 PASS 轮详情 steps=null 且带监控值（新文档契约） | PASS 且 steps=null、values 非空 | 常规 | PASS |
| RG-044 | BUG-16 关联 FAIL 轮仍带测试项明细（steps 非空） | FAIL 且 steps 非空列表 | 常规 | PASS |
| RG-045 | BUG-08 导出不存在任务 /export → 404（响应头前校验） | HTTP 404 | 常规 | PASS |
| RG-046 | BUG-08 导出不存在任务 /export.csv → 404 | HTTP 404 | 边界 | PASS |
| RG-047 | BUG-08 关联 存在任务导出仍 200 且 CSV 非空 | 200 非空 CSV | 常规 | PASS |
| RG-048 | BUG-14 不存在 run 提交交互 → 404 | HTTP 404 | 常规 | PASS |
| RG-049 | BUG-14 真实运行交互受理 → 200 | 200 | 常规 | PASS |
| RG-050 | BUG-14 已处理交互再提交 → 409（与 404 区分） | 409 且运行 PASS | 边界 | PASS |
| RG-051 | BUG-15 本地产品 source='local'（与现行 API.md 一致） | 201 source=local | 常规 | PASS |
| RG-052 | BUG-15 同步产品 source='mes'（与现行 API.md 一致） | 200 且存在 source=mes 行 | 常规 | PASS |
| RG-053 | 0.10.0 GET /api/scripts 默认摘要（无 definition 有 step_count），include=definition/单条才带 | 默认无 definition；include 与单条有 | 常规 | PASS |
| RG-054 | 0.10.0 dashboard 新字段 failed/today_failed/today_yield/fail_ranking 存在且口径合理 | failed&gt;=1 today_failed&gt;=1 today_yield∈[0,100] fail_ranking 非空 | 常规 | PASS |
| RG-055 | 0.11.0 单条删除 → 200 {ok,record} 且列表减 1 | 200 ok record.sn=RG-FL-C1 total-1 | 常规 | PASS |
| RG-056 | 0.11.0 重复删同一记录 → 404 | HTTP 404 | 边界 | PASS |
| RG-057 | 0.11.0 删不存在记录 999999 → 404 | HTTP 404 | 边界 | PASS |
| RG-058 | 0.11.0 无 flash/reports/firmware 功能账号 → 403（删与查） | 403/403 | 边界 | PASS |
| RG-059 | 0.11.0 按筛选批量删 sn=RG-FL-A → cleared=2，其余保留 | 200 cleared=2 剩 RG-FL-B1 | 常规 | PASS |
| RG-060 | 0.11.0 非法筛选 ok=2 / 坏日期 → 422 | [422,422] | 边界 | PASS |
| RG-061 | 0.11.0 删除后统计联动：export.csv 行数 == 列表 total | CSV 数据行=1 | 常规 | PASS |
| RG-062 | 0.11.0 只删终端本地：Hub 已同步副本保留 | Hub flash&gt;=1（本地已删 A/C） | 常规 | PASS |
| RG-063 | 0.11.0 不带筛选 = 清空全部 | 200 cleared=1 total=0 | 常规 | PASS |
| RG-064 | 409 坏数据经真实同步 → 进 /api/hub/errors 且队列确认（pending 不涨） | 当前运行错误可查时 run 队列已确认，5 秒内 pending_total=0 | 边界 | PASS |
| RG-065 | 不再无限重试：8s 后 pending 仍 0、错误条数不增长 | pending=0 且 errors 不增 | 常规 | PASS |
| RG-066 | errors retry：run 坏数据无可重发内容 → 422 并提示放弃（不假装已重新排队） | 422 提示放弃 | 边界 | PASS |
| RG-067 | errors discard → 200 且失败记录解决（pending=0，不复活风暴） | 200 记录解决 pending=0 | 常规 | PASS |
| RG-068 | retry 不存在的失败记录 → 404 | HTTP 404 | 边界 | PASS |
| RG-069 | 0.10.0 回收站报告下载：非管理员 404、管理员 200 | 404/200 | 边界 | PASS |
| RG-070 | 0.10.0 恢复后非管理员可下载 | 200 | 常规 | PASS |
| RG-071 | 0.10.0 库有记录但制品文件缺失 → 410（原 500） | HTTP 410 | 边界 | PASS |
| RG-072 | 0.10.0 账号删除：启用中 422、停用后 200、内置 operator 停用后仍 422 | 422/200/422 | 边界 | PASS |

## runs_reports

开测、报告与 MES · [执行步骤与检查逻辑](../blackbox_test/scripts/test_runs_reports.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| RUN-001 | 扫码合法 SN（DEMO-20261205-0001）预检通过 | 200 can_start=true attempt=1 max_attempts=4(默认复测3) | 常规 | PASS |
| RUN-002 | 小写 SN 与首尾空白：默认正则允许小写、自动 strip | 200（正则 ^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$ 允许小写；strip 后校验） | 边界 | PASS |
| RUN-003 | SN 长度下界 4 与上界 64 均合法 | 200（4 位与 64 位都在规则内） | 边界 | PASS |
| RUN-004 | SN 长度 3 与 65 越界拒绝 | 422 SN 格式不符合规则 | 边界 | PASS |
| RUN-005 | SN 空串与超 128 字符拒绝 | 422（请求体校验 min_length=1 max_length=128） | 边界 | PASS |
| RUN-006 | SN 特殊字符/下划线开头/含空格拒绝 | 422（# 非法、首字符必须字母数字、内部空格非法） | 边界 | PASS |
| RUN-007 | 流程不存在 / 已停用扫码 404 | 404 测试脚本不存在或已停用 | 边界 | PASS |
| RUN-008 | 仿真流程全链路 PASS：报告生成、明细实际值/期望/耗时齐全 | PASS + 报告 items 含 actual/expected/duration_ms/assertions | 常规 | PASS |
| RUN-009 | TCP 虚拟设备流程（AA55 协议）PASS | PASS（电压≈12.3 / 温度≈41 / 自检=1 全部断言通过） | 常规 | PASS |
| RUN-010 | 必失败流程 FAIL 且报告留档 | FAIL + FAIL 报告保留断言失败明细 | 常规 | PASS |
| RUN-011 | on_fail=stop：失败后后续项标记未执行 | 整体 FAIL，第二项 FAIL+前序测试失败本项未执行 | 常规 | PASS |
| RUN-012 | on_fail=continue：失败项之后继续执行 | 整体 FAIL 但第二项 PASS | 常规 | PASS |
| RUN-013 | 失败后复测通过（修改仿真响应 9.9→12.3） | 第一次 FAIL，第二次 PASS | 常规 | PASS |
| RUN-014 | 复测通过后历史 FAIL 报告仍保留 | 两份报告（FAIL+PASS）都留档 | 常规 | PASS |
| RUN-015 | 已 PASS 的 SN 同流程禁止再测（scan 与 POST 都拒绝） | scan can_start=false 已合格；POST 409 | 边界 | PASS |
| RUN-016 | 已 PASS 的 SN 换其他流程仍可测（按 SN+流程判定） | can_start=true attempt=1 | 边界 | PASS |
| RUN-017 | 流程 max_retests=1：失败后允许第 2/2 次 | attempt=2 max_attempts=2 允许复测 | 边界 | PASS |
| RUN-018 | 达到 1+max_retests 上限后拒绝（scan 与 POST） | scan 拒绝 + POST 409 复测次数已用完 | 边界 | PASS |
| RUN-019 | 复测次数按流程独立累计（另一流程不受影响） | 另一流程 attempt=1 可测 | 边界 | PASS |
| RUN-020 | max_retests=0：失败一次即禁止复测 | max_attempts=1，失败后拒绝 | 边界 | PASS |
| RUN-021 | 流程未配置 max_retests 时跟随工位策略（默认 3） | max_attempts=4(1+3) | 边界 | PASS |
| RUN-022 | 工位策略 max_retests=0 语义：失败后不可复测；改回 3 恢复 | 0→max_attempts=1 拒绝；3→可复测 | 边界 | PASS |
| RUN-023 | 删除报告进回收站释放复测次数，恢复后重新计入 | 删除后可复测；恢复后再次拒绝 | 边界 | PASS |
| RUN-024 | 同一工位已有运行时再开测试 409 | 409 当前工位有测试正在执行 | 常规 | PASS |
| RUN-025 | 运行中再扫同 SN：提示工位忙并带回 active_run_id | can_start=false active_run_id=运行中ID | 常规 | PASS |
| RUN-026 | 不同工位并行运行，active 列表包含两条 | 两个工位的 RUNNING 都在 active 列表 | 常规 | PASS |
| RUN-027 | 同一 SN 不允许同时在两个工位测（POST 409 / scan 拒绝） | 409 该 SN 正在其他工位测试中 | 边界 | PASS |
| RUN-028 | 达到 max_parallel_tests 上限拒绝新运行（POST 409 / scan 拒绝） | 409 已达最大并行测试数（2/2） | 边界 | PASS |
| RUN-029 | 终止后工位释放，active 列表清空 | 两次运行 FAIL（人为终止），active=[] | 常规 | PASS |
| RUN-030 | 独占 TCP 设备被调试占用：scan 拒绝 / POST 409 | scan 提示设备被占；POST 409 无法开始测试 | 边界 | PASS |
| RUN-031 | confirm 动作暂停运行并给出待交互信息 | RUNNING + interactions[confirm] 含提示文案 | 常规 | PASS |
| RUN-032 | POST interaction confirm 后继续执行并 PASS | 200 → 运行 PASS | 常规 | PASS |
| RUN-033 | 人工确认等待时间不计入测试项 duration_ms | 等待 1.2s 后确认，项耗时 &lt;1000ms | 边界 | PASS |
| RUN-034 | 重复提交 / 不存在的交互 ID 返回 409（幂等拒绝） | 409 该交互不存在或已被处理 | 边界 | PASS |
| RUN-035 | input 弹窗元数据齐全；非数值/布尔/操作类型不符均 422 | kind/min/max/unit 正确；字符串、bool、confirm 都 422 | 边界 | PASS |
| RUN-036 | input 越界拒绝：9.99&lt;min 与 20.01&gt;max 均 422 | 422 输入值不能小于 10 / 不能大于 20 | 边界 | PASS |
| RUN-037 | input 下边界 min=10 可提交并 PASS | 200 → PASS | 边界 | PASS |
| RUN-038 | input 上边界 max=20 可提交；整数保持整数写入报告 | PASS，报告实际值为 '20'（不是 20.0） | 边界 | PASS |
| RUN-039 | 对不存在的 run 提交交互应 404（API.md 约定） | 404 运行不存在 | 边界 | PASS |
| RUN-040 | abort 终止整次测试：FAIL + 终止文案 | FAIL error=操作员终止了测试，后续项未执行 | 常规 | PASS |
| RUN-041 | confirm 超时（timeout_ms=200，retries=1）：两次弹窗均超时判 FAIL | FAIL attempts=2 超时文案 | 边界 | PASS |
| RUN-042 | 断点调试启动即暂停在第一个测试项前 | 201 debug_run=true paused@volt | 常规 | PASS |
| RUN-043 | debug-active 找回调试运行；active 列表不含调试 | debug-active=该运行；active 不含它 | 常规 | PASS |
| RUN-044 | 暂停中的调试占着工位：scan 拒绝且不给 active_run_id，POST 409 | scan 提示调试占用 active_run_id=null；POST 409 | 边界 | PASS |
| RUN-045 | 已有调试运行时再开调试 409 | 409 已有调试运行在进行 | 边界 | PASS |
| RUN-046 | 单步 step：执行当前项后暂停在下一项 | volt PASS，暂停@selftest | 常规 | PASS |
| RUN-047 | 继续 continue：命中断点后继续到结束；调试不生成报告 | PASS report_id=null 报告数 0 debug.finished=true | 常规 | PASS |
| RUN-048 | stop 中止调试：按操作员终止收尾，无报告 | FAIL error 含中止，report_id=null | 常规 | PASS |
| RUN-049 | 对非调试运行 / 已结束的调试发命令 409 | 409 该运行当前未处于调试暂停状态 | 边界 | PASS |
| RUN-050 | 非法调试参数 422：command/mode/缺 target/target 不存在 | 全部 422 | 边界 | PASS |
| RUN-051 | only 模式只执行选中测试项 | selftest 执行，volt 保持 PENDING+说明 | 常规 | PASS |
| RUN-052 | from 模式跳过目标之前的测试项 | volt 跳过，selftest 起执行 | 常规 | PASS |
| RUN-053 | 调试不受已合格限制（同一 PASS SN 可调试） | 201（调试跳过合格/复测闸门） | 边界 | PASS |
| RUN-054 | 操作工无流程编排权限：调试启动与 debug-active 均 403 | 403 | 常规 | PASS |
| RUN-055 | 操作工有生产测试权限可扫码 | 200 can_start=true | 常规 | PASS |
| RUN-056 | 报告列表返回全部报告并按完成时间倒序 | 200 total&gt;=10 倒序 | 常规 | PASS |
| RUN-057 | SN 模糊筛选 | 只含该 SN 的报告 | 常规 | PASS |
| RUN-058 | 结果筛选 PASS / FAIL | PASS+FAIL 数量之和=总数 | 常规 | PASS |
| RUN-059 | 非法 status / mes_status 筛选值 422 | 422 筛选值无效 | 边界 | PASS |
| RUN-060 | mes_status=PENDING 筛选（尚未上传） | 全部 PENDING | 常规 | PASS |
| RUN-061 | 产品型号 / 工站筛选 | 型号全匹配；STATION-02 有并发阶段报告 | 常规 | PASS |
| RUN-062 | 本地日期筛选：今天起=全部，昨天止=0 | date_from=今天 全量；date_to=昨天 0 | 边界 | PASS |
| RUN-063 | 非法日期格式 422 | 422 日期格式应为 YYYY-MM-DD | 边界 | PASS |
| RUN-064 | 组合筛选 sn+status | 1 条 FAIL | 常规 | PASS |
| RUN-065 | 分页边界 limit=0 / limit=201 / offset=-1 均 422 | 422（limit 1&#126;200，offset&gt;=0） | 边界 | PASS |
| RUN-066 | 分页边界 limit=200 合法 / 超大 offset 空页 / offset 翻页一致 | 200；空 items 但 total 不变；第 2 条一致 | 边界 | PASS |
| RUN-067 | export.csv 带 BOM、中文表头不乱码、行数与筛选一致 | BOM+中文表头+FAIL 行数一致 | 常规 | PASS |
| RUN-068 | export.csv 跟随 sn 筛选 | 表头+2 行（该 SN 两份报告） | 常规 | PASS |
| RUN-069 | download 返回完整报告 JSON 附件 | JSON 含 report_no/sn/items + attachment 文件名 | 常规 | PASS |
| RUN-070 | 报告详情结构完整（脚本快照/汇总/明细） | script.id/summary/report_no/station 齐全 | 常规 | PASS |
| RUN-071 | 不存在的报告：详情/下载/上传日志均 404 | 404 | 边界 | PASS |
| RUN-072 | DELETE 进回收站：deleted=true 可见、普通列表不可见 | 回收站可见，正常列表消失 | 常规 | PASS |
| RUN-073 | 重复 DELETE 409 已在回收站 | 409 | 边界 | PASS |
| RUN-074 | restore 恢复；对未删除报告 restore 409 | 200 恢复；再恢复 409 不在回收站 | 边界 | PASS |
| RUN-075 | 彻底删除未进回收站的报告 409 | 409 | 边界 | PASS |
| RUN-076 | purge 彻底删除：报告与运行记录都 404 | 200 → 报告 404、运行 404 | 常规 | PASS |
| RUN-077 | empty-trash 批量清空回收站 | count=2，回收站空 | 常规 | PASS |
| RUN-078 | 非管理员 DELETE/purge/restore/empty-trash 均 403 | 全部 403 | 常规 | PASS |
| RUN-079 | 非管理员查回收站 403 | 403 | 常规 | PASS |
| RUN-080 | 回收站中的报告对非管理员按 404 处理 | 404 | 边界 | PASS |
| RUN-081 | 回收站各步操作均有审计记录 | 审计含删除/恢复/彻底删除/清空回收站 | 常规 | PASS |
| RUN-082 | 默认 endpoint 不可达：上传 502、状态 FAILED、日志留痕 | 502 + FAILED + upload-logs 错误原文 | 常规 | PASS |
| RUN-083 | 修复 endpoint 后重试成功：SUCCESS + 虚拟 MES 收到报文 + Idempotency-Key | SUCCESS；报文 event/idempotencyKey/data 正确 | 常规 | PASS |
| RUN-084 | 重复上传幂等：直接返回 SUCCESS 不再发报文 | SUCCESS 且 received 不增加 | 边界 | PASS |
| RUN-085 | preview 报文结构（event/idempotencyKey/data，不发送） | mapped 模板渲染最新报告 | 常规 | PASS |
| RUN-086 | MES 配置边界：非法 endpoint/method/超时 0 与 121/payload_mode/guard 类型均 422 | 全部 422 | 边界 | PASS |
| RUN-087 | 回收站中的报告禁止上传 409 | 409 请先恢复再上传 | 边界 | PASS |
| RUN-088 | auto_upload=true：报告完成后自动上传 SUCCESS | 10s 内 mes_status=SUCCESS | 常规 | PASS |
| RUN-089 | payload_mode=full：直接发送完整报告 JSON | 报文顶层即报告字段 | 常规 | PASS |
| RUN-090 | 新增本地产品 | 201 source=local enabled=true（mes_master.create_item 落 source='local'；API.md 产品对象约定 source:"mes"&#124;"local"） | 常规 | PASS |
| RUN-091 | 产品编号重复 409 | 409 | 边界 | PASS |
| RUN-092 | 产品编号空 / 名称空 / 编号超 64 均 422 | 422 | 边界 | PASS |
| RUN-093 | 本地产品改名；只发 enabled 不覆盖名称（exclude_unset） | 改名成功；停用后名称保留 | 常规 | PASS |
| RUN-094 | 不存在的产品 PUT/DELETE 404；本地产品可删、重复删 404 | 404/404/200/404 | 边界 | PASS |
| RUN-095 | 工站 CRUD：新增/重复 409/改产线/删除 | 201/409/200/200 | 常规 | PASS |
| RUN-096 | 模拟器同步主数据：25 产品 + 20 工站 | added=25/20，含 DEMO-100/STATION-01 | 常规 | PASS |
| RUN-097 | sync 只同步 products 时只返回该键；非法 target 422 | 仅 products 键；422 | 边界 | PASS |
| RUN-098 | MES 同步行：改名 422、仅可启停、禁止本地删除 409 | 422/200/409 | 边界 | PASS |
| RUN-099 | 停用产品不能绑定新流程 422 | 422 产品已停用 | 边界 | PASS |
| RUN-100 | 主数据非空时未知产品不能绑定 422 | 422 | 边界 | PASS |
| RUN-101 | 流程绑定工站与所选工站不一致 409 | 409 | 边界 | PASS |
| RUN-102 | 绑定工站一致可执行；scan 带出主数据产品型号 | PASS@STATION-02 product_model=DEMO-100 | 常规 | PASS |
| RUN-103 | HTTP 模式同步（本地桩 MES）：按 items_path/field_map 拉取 | added=1/1，字段映射正确，source=mes（HTTP 同步行落 source='mes'；API.md 产品对象约定 source:"mes"&#124;"local"） | 常规 | PASS |
| RUN-104 | HTTP 同步上游不可达 502 | 502 查询网络失败 | 边界 | PASS |
| RUN-105 | 关闭模拟数据：清掉模拟器同步行（purged_simulator=45）且禁止同步 422 | purged=45；sync 422 | 边界 | PASS |
| RUN-106 | 重新打开模拟数据再同步灌回；HTTP 同步行不受清理影响 | added=25，HTTP-100 仍在 | 常规 | PASS |
| RUN-107 | 删除被流程引用的产品 409（引用保护）；无引用产品可删 | 删除被引用产品 409 且提示仍被流程引用；流程再保存 200；无引用产品新增 201、删除 200 | 边界 | PASS |
| RUN-108 | 关闭 repeat_test_guard：已合格 SN 可再测且 max_attempts=0；重开后立即恢复拦截 | 关闭时可测 max_attempts=0；开启后拒绝 | 边界 | PASS |

## sync_chain

三端同步链路 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_sync_chain.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| SC-001 | 环境健康：Hub role=hub，三真实终端正常 | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-002 | 四端管理员登录；终端初始关闭同步/自动发现（防干扰） | 组内 7 项断言全部通过 | 常规 | PASS |
| SC-003 | 三终端 station_id 设为 SC-E1/E2/E3 并生效 | 组内 6 项断言全部通过 | 常规 | PASS |
| SC-004 | 接入方式初始 off：自助接入 403、非法方式 422 | 组内 3 项断言全部通过 | 边界 | PASS |
| SC-005 | 生成通用接入码（切 code 模式） | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-006 | 三终端本地建主数据与仿真流程（产品/工站/流程，真实业务基础） | 组内 9 项断言全部通过 | 常规 | PASS |
| SC-007 | 三终端保存同步配置并测试连接：凭接入码自助接入成功 | 组内 7 项断言全部通过 | 常规 | PASS |
| SC-008 | Hub 设备列表 3 台全部启用；接入审计留痕 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-009 | 主数据 backfill 上传：Hub 收到产品/工站/流程，终端游标追上 | 组内 5 项断言全部通过 | 常规 | PASS |
| SC-010 | t1 真实跑 2 个仿真测试（scan→test-runs→报告） | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-011 | t2 真实跑 2 个仿真测试 | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-012 | t3 真实跑 2 个仿真测试 | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-013 | 不手动 sync：后台线程自动上行，三工站各精确 2 份报告 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-014 | 报告工站归属与内容正确（report_no/sn/型号/状态与终端一致） | 组内 9 项断言全部通过 | 常规 | PASS |
| SC-015 | 运行与 SN 谱系到达：overview.runs=6，每 SN tests=1 | 组内 7 项断言全部通过 | 常规 | PASS |
| SC-016 | 扫码预检记录经游标补传自动到达（每 SN scans&gt;=1） | 组内 6 项断言全部通过 | 常规 | PASS |
| SC-017 | 终端 status 语义：pending 清零、last_success 有值、last_error 为空 | 组内 12 项断言全部通过 | 常规 | PASS |
| SC-018 | Hub 批次台账：scan/audit 类别齐全且工站归属正确 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-019 | Hub 报告详情内容与终端报告一致（report_json.sn） | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-020 | 终端审计（登录等）经 flush_audit 自动到达 Hub 并按工站归属 | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-021 | 持续负载：三终端各跑 5 个测试（共 15）+ sync-now 加速 | 组内 30 项断言全部通过 | 常规 | PASS |
| SC-022 | Hub 精确 +15：每工站 7 份、报告号无重复 | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-023 | 重复 sync-now ×3：总数不增（幂等），队列保持清空 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-024 | outbox 大载荷文件确认后清理（sync-outbox 目录无残留 bundle） | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-025 | 运行总数精确一致（overview.runs == 账本 21） | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-026 | 空队列时 oldest_pending=None（积压时长语义） | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-027 | Hub 停机：终端测试连接明确 502，终端自身不受影响 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-028 | 断网期间 t1 继续真实跑 3 个测试（业务不受同步影响） | 组内 6 项断言全部通过 | 常规 | PASS |
| SC-029 | 积压可见：pending_total&gt;=3、last_error 记录连接失败（网络错误走退避重试不丢数据） | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-030 | Hub 同数据目录重启：历史数据完整保留 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-031 | Hub 恢复后纯后台自动补推：积压 3 份全部到达（不手动 sync） | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-032 | 补推后队列清空、错误提示自愈、无重复 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-033 | t2 关同步后跑 2 个测试：pending 积压（outbox 与业务同事务落盘） | 组内 6 项断言全部通过 | 常规 | PASS |
| SC-034 | t2 强杀重启（同数据目录）：outbox/配置/游标持久化不丢 | 组内 5 项断言全部通过 | 常规 | PASS |
| SC-035 | t2 重新启用同步：积压自动补推，精确 +2 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-036 | 重启不重传已确认数据：SC-E2 报告号集合精确一致 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-037 | 重启后扫码游标续传：新 SN 扫码各到达一次（不重不漏） | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-038 | t3 批量 5 个测试上行过程中重启 Hub（sync-now 触发后立即重启） | 组内 11 项断言全部通过 | 常规 | PASS |
| SC-039 | 无半截批次：SC-E3 最终精确 12 份（要么整批要么重试） | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-040 | t3 队列清空、错误自愈 | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-041 | Hub 运行总数与账本一致（重启不丢运行） | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-042 | Hub 重置 t2 token：旧 token 立即失效、设备解绑 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-043 | t2 令牌失效后跑测试：401 进错误提示，凭接入码自动重新接入并恢复上行 | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-044 | 恢复后错误提示清空；Hub 接入审计含 SC-E2 再次接入 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-045 | 第二次重置：手工把新 token 填回终端 → 测试连接成功（人工恢复路径） | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-046 | 被重置的旧 token 握手 → 401（明确拒绝） | 组内 1 项断言全部通过 | 边界 | PASS |
| SC-047 | Hub 停用 t3：同步被拒、数据留队列、历史保留 | 组内 5 项断言全部通过 | 常规 | PASS |
| SC-048 | 停用终端测试连接 → 502（自助接入被拒，错误明确不崩溃） | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-049 | 启用 t3 → 积压自动恢复上行（凭据问题数据不丢） | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-050 | 恢复后队列/错误清零，报告号集合精确一致 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-051 | 错误配置：hub URL 指向关闭端口 → 测试连接 502 明确报错不崩溃 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-052 | 错误地址期间跑测试：数据积压、status 错误明确 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-053 | 改回正确地址：sync-now 后积压清空、报告到达、错误自愈 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-054 | 配置边界：interval/timeout 越界 → 422；边界值 600/120 可保存 | 组内 4 项断言全部通过 | 边界 | PASS |
| SC-055 | 手工设备接入：建 SC-MAN 工站与设备，未来时间运行包上行成功 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-056 | 过去时间运行包上行；Hub 落库 clock_skew_ms 精确记录（只读核对 hub.db） | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-057 | 统计归桶按 started_at 口径：今日看板计入落在区间内的偏移运行 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-058 | clock_skew_ms 非法类型 → 422；真实终端自动上行 skew 恒为 0（源码口径） | 组内 2 项断言全部通过 | 边界 | PASS |
| SC-059 | t1 全量 backfill-data：与增量重叠无重复（全部已同步 → 幂等） | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-060 | backfill 后增量同步仍正常：新跑 1 个测试精确 +1 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-061 | backfill 日期边界：since&gt;until → 0 份不报错 | 组内 1 项断言全部通过 | 边界 | PASS |
| SC-062 | backfill 非法日期格式 → 422 | 组内 2 项断言全部通过 | 边界 | PASS |
| SC-063 | backfill 今日范围：数量正确；审计/扫码游标清零重传仍幂等 | 组内 5 项断言全部通过 | 常规 | PASS |
| SC-064 | t1 改密操作 → 审计按工站归属自动到达 Hub | 组内 5 项断言全部通过 | 常规 | PASS |
| SC-065 | t2 删报告 → 回收站状态同步到 Hub；restore → 恢复 | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-066 | t2 backfill 重置审计游标重传：批次幂等不产生重复审计 | 组内 4 项断言全部通过 | 常规 | PASS |
| SC-067 | Hub 审计按工站汇总：E1/E2/E3 均有归属记录 | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-068 | 三终端心跳在线：hub live 在线状态正确 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-069 | 在测实时可见：t1 慢速流程运行中 live.testing 出现该 SN | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-070 | 心跳带回主数据版本：三终端 synced 标记为真 | 组内 1 项断言全部通过 | 常规 | PASS |
| SC-071 | 最终一致性：Hub 总览报告/运行与账本精确一致 | 组内 5 项断言全部通过 | 常规 | PASS |
| SC-072 | Hub 报告查询边界：limit 0/201 → 422 | 组内 2 项断言全部通过 | 边界 | PASS |
| SC-073 | Hub 批次查询边界：limit 0/201 → 422 | 组内 2 项断言全部通过 | 边界 | PASS |
| SC-074 | 终端同步页边界：errors/conflicts limit 越界 → 422 | 组内 2 项断言全部通过 | 边界 | PASS |
| SC-075 | 未知资源明确 404：SN 追溯 / 报告详情 | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-076 | 错误/冲突处理未知 id → 404（可恢复不崩溃） | 组内 2 项断言全部通过 | 常规 | PASS |
| SC-077 | 关闭同步时 sync-now 安全无副作用；重新启用正常 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-078 | 收尾：三终端队列/错误/冲突全清零 | 组内 3 项断言全部通过 | 常规 | PASS |
| SC-079 | 全程无意外 5xx（/api/hub/test 的 502 为预期错误返回） | 组内 1 项断言全部通过 | 常规 | PASS |

## sync_data

业务数据同步 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_sync_data.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| SD-001 | 四环境启动 + 管理员登录（hub/cloud/t1/t2） | 200×4 | 常规 | PASS |
| SD-002 | Hub 主数据：2 产品 + 3 工站（含边界虚拟站 SD-EB） | 201×5 | 常规 | PASS |
| SD-003 | 云端创建站点 sd-site（201 + token） | 201 带 token | 常规 | PASS |
| SD-004 | Hub 上行指向云端 + 连接测试 + 启用（业务数据前先启用，日志全程记录） | 200×3 | 常规 | PASS |
| SD-005 | 两终端自助接入成功（SD-E1/SD-E2，enrolled_at 非空） | SD-E1/SD-E2 | 常规 | PASS |
| SD-006 | 终端主数据拉取追平（master_cursor≥5：2产品+3工站） | cursor≥5×2 | 常规 | PASS |
| SD-007 | SD-E1 老化任务创建+换绑必失败流程+绑SN+双通道启动 | 201/200×4 | 常规 | PASS |
| SD-008 | SD-E2 老化任务创建+换绑必失败流程+绑SN+双通道启动 | 201/200×4 | 常规 | PASS |
| SD-009 | SD-E1 终端本地：好通道 3 轮 PASS / 必失败通道 3 轮 FAIL | ch1 PASS×3 / ch2 FAIL×3 | 常规 | PASS |
| SD-010 | SD-E2 终端本地：好通道 3 轮 PASS / 必失败通道 3 轮 FAIL | ch1 PASS×3 / ch2 FAIL×3 | 常规 | PASS |
| SD-011 | 两终端 sync-now 后发件箱清空（pending_total=0） | pending=0×2 | 常规 | PASS |
| SD-012 | Hub 老化汇总精确（2任务/4台/12轮/6过6败/通过率50%） | jobs=2; units=4; units_pass=2; units_fail=2; cycles=12; cycles_pass=6; cycles_fail=6; pass_rate=50.0; cycle_pass_rate=50.0 | 常规 | PASS |
| SD-013 | Hub by_job SD-E1 任务名/通道/轮次精确 | name=SD老化-SD-E1; channels=2; bound=2; units=2; pass=1; fail=1; cycles=6; cycles_pass=3; cycles_fail=3; pass_rate=50.0 | 常规 | PASS |
| SD-014 | Hub by_job SD-E2 任务名/通道/轮次精确 | name=SD老化-SD-E2; channels=2; bound=2; units=2; pass=1; fail=1; cycles=6; cycles_pass=3; cycles_fail=3; pass_rate=50.0 | 常规 | PASS |
| SD-015 | Hub metrics SD-E1 ch1 监控曲线与终端逐轮值一致（3点=12.3） | n=3 min=max=mean=12.3 逐轮值相等 | 常规 | PASS |
| SD-016 | Hub metrics SD-E2 ch1 监控曲线与终端逐轮值一致（3点=12.3） | n=3 min=max=mean=12.3 逐轮值相等 | 常规 | PASS |
| SD-017 | Hub 必失败通道详情可查（FAIL/3轮/3败） | status=FAIL cycle=3 fail=3 | 常规 | PASS |
| SD-018 | Hub 老化按工站合计=终端之和（各 6 轮，合计 12） | E1.cycles=6; E2.cycles=6; 合计=12 | 常规 | PASS |
| SD-019 | Hub live 实时看到运行中老化任务（心跳→RUNNING） | live aging RUNNING 任务名一致 | 常规 | PASS |
| SD-020 | Hub live 轮次递增（seq 快照持续刷新） | cycle&gt;0 | 常规 | PASS |
| SD-021 | Hub metrics 运行中通道状态 RUNNING | 200 RUNNING | 常规 | PASS |
| SD-022 | 停止通道→Hub 通道状态同步 STOPPED | 终端 STOPPED + Hub STOPPED | 常规 | PASS |
| SD-023 | 删除任务→Hub 墓碑（by_job 移除 + metrics 404，轮次/通道清除） | 200 删除；by_job 无；metrics 404 | 常规 | PASS |
| SD-024 | 删除后 Hub 老化汇总回到 2 任务 / 12 轮 | jobs=2; cycles=12 | 常规 | PASS |
| SD-025 | SD-E1 烧录 2 任务完成（仿真 OK + 写入固件阶段 FAIL） | OK+FAIL | 常规 | PASS |
| SD-026 | SD-E2 烧录 2 任务完成（仿真 OK + 写入固件阶段 FAIL） | OK+FAIL | 常规 | PASS |
| SD-027 | Hub 烧录汇总精确（4记录2成功/4任务2成2败） | records=4; ok=2; jobs=4; jobs_ok=2; jobs_fail=2 | 常规 | PASS |
| SD-028 | Hub 按固件分组精确（A/B 各 2 记录 1 成功，任务各 2） | A.records=2; A.ok=1; A.jobs=2; B.records=2; B.ok=1; B.jobs=2 | 常规 | PASS |
| SD-029 | Hub 按芯片/工站分组精确（CHIP-A/B 各 1 成 1 败；每站 2 记录） | A.jobs_ok=1; A.jobs_fail=1; B.jobs_ok=1; B.jobs_fail=1; E1.records=2; E2.records=2 | 常规 | PASS |
| SD-030 | t1 预检放行：SN_TRACE/SN_CROSS/SN_A（Hub 尚无记录，can_start=true×3） | true×3 | 常规 | PASS |
| SD-031 | t2 预检放行：同型号流程扫跨站 SN_TRACE、本型号流程扫新 SN_B（can_start=true×2） | true×2 | 常规 | PASS |
| SD-032 | t2 用 MDL-SD2 流程扫 t1 已扫过的 SN_CROSS：Hub 集中判定拦截（型号全局绑定 MDL-SD1） | can_start=false 且提示已绑 MDL-SD1 | 常规 | PASS |
| SD-033 | 跳过扫码直接开测同样被 Hub 拦：SN_CROSS 用 MDL-SD2 流程开始 → 409 | 409 且提示已绑 MDL-SD1 | 常规 | PASS |
| SD-034 | t1 SN_A 正式测试 PASS + MES 自动上传 SUCCESS（幂等键=report_no） | PASS SUCCESS key=report_no | 常规 | PASS |
| SD-035 | Hub 报告 SN_A mes_status=SUCCESS（真实链路） | 200 SUCCESS | 常规 | PASS |
| SD-036 | MES 不可达→报告 FAILED | FAILED | 常规 | PASS |
| SD-037 | 修复 endpoint 手动重试→SUCCESS attempts=2 | 200 SUCCESS attempts=2 | 常规 | PASS |
| SD-038 | Hub 报告 SN_MESF mes_status=SUCCESS attempts=2（MES 状态事件同步） | SUCCESS attempts=2 | 常规 | PASS |
| SD-039 | SN_TRACE 双终端正式测试 PASS（t2 用同型号流程）+ t2 SN_B PASS | PASS×3 | 常规 | PASS |
| SD-040 | 已合格 SN 复扫被拦截（can_start=false） | false | 常规 | PASS |
| SD-041 | Hub 扫码事件数=终端预检次数（9 事件 / 7 放行 / 2 拦截） | total=9; allowed=7; blocked=2 | 常规 | PASS |
| SD-042 | 跨站同 SN 不同型号：Hub 谱系首绑生效（MDL-SD1 不被 t2 改写） | MDL-SD1 | 常规 | PASS |
| SD-043 | 终端删除报告→Hub 回收站可见 | 200 + 回收站命中 | 常规 | PASS |
| SD-044 | 删除事件经上行链路→Cloud 回收站可见 | 云端回收站命中 | 常规 | PASS |
| SD-045 | 恢复报告→Hub 回到存活列表 | 200 + 存活 | 常规 | PASS |
| SD-046 | 恢复事件→Cloud 报告可查 | 200 | 常规 | PASS |
| SD-047 | 彻底删除→Hub 报告 404 | 200 + 404 | 常规 | PASS |
| SD-048 | purge 事件→Cloud 报告 404 | 404 | 常规 | PASS |
| SD-049 | 上行全量追平（master cursor==latest，pending=0，unsynced=0） | cursor==latest pending0 unsynced0 | 常规 | PASS |
| SD-050 | Cloud 站点总览与 Hub 完全一致（报告/运行/老化轮/烧录/审计） | reports=5; runs=6; aging_cycles=12; flash_records=4; audit_logs=98 | 常规 | PASS |
| SD-051 | 总览基准值正确（存活报告5/运行6/老化12轮/烧录4） | 5/6/12/4 | 常规 | PASS |
| SD-052 | Cloud 看板 KPI 与 Hub 一致（tests/units/yield/fpy） | tests=5; units=5; yield=100.0; fpy=100.0 | 常规 | PASS |
| SD-053 | Cloud 看板扩展块与 Hub 一致（扫码/烧录/老化） | scans.total=9; scans.allowed=7; flash.total=4; aging.cycles=12 | 常规 | PASS |
| SD-054 | Cloud 不提供实时状态（supported=false，心跳不上云） | 200 supported=false | 常规 | PASS |
| SD-055 | Cloud 老化墓碑同步（已删任务不在 by_job，任务数=2） | jobs=2 无已删任务 | 常规 | PASS |
| SD-056 | 云端宕机期间新测试照常到 Hub（存活报告 5→6） | Hub reports=6 | 常规 | PASS |
| SD-057 | 上行失败可见（last_error 非空 + 队列积压） | last_error非空 pending&gt;0 | 常规 | PASS |
| SD-058 | 云端恢复后重试/补传自动追平（pending=0 unsynced=0） | 追平 | 常规 | PASS |
| SD-059 | 宕机期间数据零丢失（Cloud 报告数追到 6=Hub） | 6=6 | 常规 | PASS |
| SD-060 | 新增一次测试→Cloud 报告数恰好 +1 | 6→7 | 常规 | PASS |
| SD-061 | 增量后看板 tests Hub==Cloud（=7） | 7=7 | 常规 | PASS |
| SD-062 | 重复上行幂等（报告数不变，pending=0，无重复） | reports=7 pending0 | 常规 | PASS |
| SD-063 | 主数据 revision 跳过（cursor==latest 稳定，不重复推送） | cursor==latest | 常规 | PASS |
| SD-064 | t2 登录失败留审计（401/422） | 401/422 | 常规 | PASS |
| SD-065 | t2 修改密码并改回（审计动作产生） | 200×2 | 常规 | PASS |
| SD-066 | 账号同步：t2 改 admin 密码后，t1 上同一账号的旧会话失效（401） | 401 | 常规 | PASS |
| SD-067 | 密码改回后 t1 同步到新版本，admin 重新登录成功 | 200 | 常规 | PASS |
| SD-068 | Hub 终端审计总数=两终端审计之和（含登录，逐站光标补传） | 77+39=116 | 常规 | PASS |
| SD-069 | Hub 审计按工站精确（SD-E1/SD-E2 各自相等） | E1=77; E2=39 | 常规 | PASS |
| SD-070 | 登录失败计入 failed（≥1） | failed≥1 | 常规 | PASS |
| SD-071 | Hub SN_TRACE 全链路追溯（双终端报告2+扫码2+烧录2+老化2台6轮） | tests=2; passed=2; scans=2; flash=2; aging_units=2; aging_cycles=6 | 常规 | PASS |
| SD-072 | Hub 追溯报告来自两个工站 | SD-E1+SD-E2 | 常规 | PASS |
| SD-073 | Cloud SN_TRACE 追溯与 Hub 一致（2测/2扫/2烧/2台6轮） | tests=2; scans=2; flash=2; aging_units=2; aging_cycles=6 | 常规 | PASS |
| SD-074 | Cloud 跨站同 SN 首绑型号一致（MDL-SD1） | MDL-SD1 | 常规 | PASS |
| SD-075 | SN_A 放行+拦截扫码双端可追溯（2 事件 1 拦截，Hub==Cloud） | scans2 blocked1 双端 | 常规 | PASS |
| SD-076 | 边界虚拟终端 SD-EB 接入取 token | 201/200 token | 常规 | PASS |
| SD-077 | 边界：老化缺 job.id → 422（非 500） | HTTP 422 且含「缺少老化任务 id」 | 边界 | PASS |
| SD-078 | 边界：老化 seq 非整数 → 422（非 500） | HTTP 422 且含「seq」 | 边界 | PASS |
| SD-079 | 边界：老化 channel_no='abc' → 422（第一轮 BUG-07 不复现） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| SD-080 | 边界：烧录 records=5 → 422（第一轮 BUG-05 不复现） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| SD-081 | 边界：烧录 job.id='abc' → 422（第一轮 BUG-06 不复现） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| SD-082 | 边界：烧录缺 station → 回退设备工站（200，非 500） | 200 ok（回退 SD-EB） | 常规 | PASS |
| SD-083 | 边界：审计 records=5 → 422（第一轮 BUG-04 不复现） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| SD-084 | 边界：扫码 events=5 → 422（第一轮 BUG-02 不复现） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| SD-085 | 边界：扫码 events[0].id='abc' → 422（第一轮 BUG-03 不复现） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| SD-086 | 边界：run.flow_version='abc' → 422（第一轮 BUG-01 不复现） | HTTP 422 且有明确错误信息 | 边界 | PASS |
| SD-087 | 烧录快照 seq 乱序防护：旧 RUNNING 晚到被丢弃（OK 保持） | OK=1 无 RUNNING | 常规 | PASS |
| SD-088 | 老化墓碑：晚到轮次被拒收（dropped≥1，metrics 404） | dropped≥1 + 404 | 常规 | PASS |
| SD-089 | 审计重复批次幂等（重发后 SD-EB 仍 1 条） | count=1 | 常规 | PASS |
| SD-090 | 终态上行追平（边界数据后 pending=0 unsynced=0） | 追平 | 常规 | PASS |
| SD-091 | 终态 Cloud==Hub（报告/运行/老化/烧录/审计/主数据版本 全一致） | reports=7; runs=8; aging_cycles=12; flash_records=4; audit_logs=117; master_rev(会上报部分)=12 | 常规 | PASS |

## sync_master

主数据发布与冲突 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_sync_master.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| SM-001 | 环境健康检查与三端管理员登录 | 组内 6 项断言全部通过 | 常规 | PASS |
| SM-002 | 三端 health 带版本号与服务标识 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-003 | 终端工位编号改为 SM-E1/E2，初始关闭同步与发现 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-004 | Hub 建产品 SM-P1/SM-P2 与工站 SM-E1/E2/SM-MAN | 组内 5 项断言全部通过 | 常规 | PASS |
| SM-005 | 专属接入码 + 两终端配置接入（自动 enroll） | 组内 7 项断言全部通过 | 常规 | PASS |
| SM-006 | sync-now 后两终端产品/工站与 Hub 一致 | 组内 6 项断言全部通过 | 常规 | PASS |
| SM-007 | 纯后台自动下发：Hub 建 SM-AUTO 不点 sync-now，两终端长轮询自动拿到 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-008 | Hub 修改产品名/规格下行到两终端 | 组内 5 项断言全部通过 | 常规 | PASS |
| SM-009 | Hub 修改工站名/产线下行到两终端 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-010 | Hub 删除无引用工站 SM-STDEL 下行到两终端 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-011 | Hub 停用产品 SM-P2 下行；终端新绑定被拒、已有流程扫码仍放行（源码语义） | 组内 5 项断言全部通过 | 边界 | PASS |
| SM-012 | Hub 删除无引用产品 SM-DEL 下行到两终端 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-013 | 产品主数据边界：重复 409 / 空码 422 / 65 位 422 / 删除不存在 404 | 组内 4 项断言全部通过 | 边界 | PASS |
| SM-014 | 通讯项目录 CRUD（目录不进变更日志，终端按流程引用自动补建） | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-015 | Hub 新建流程草稿 F1（v0）终端不可见 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-016 | 发布 F1 v1 + 下发进度 total=2 → synced=2 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-017 | 下发进度 devices 明细：两终端各自 synced 标记 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-018 | 两终端 F1 的 uid/version/enabled 与 Hub 一致 | 组内 6 项断言全部通过 | 常规 | PASS |
| SM-019 | t1 用下发的 F1 实测 PASS，报告自动上行 Hub | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-020 | 修改草稿再发布 F1 v2，两终端版本跟进；t2 实测 PASS | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-021 | 重复发布相同内容：changed=false 版本不增 | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-022 | 未发布草稿流程直接删除：终端始终不可见 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-023 | 草稿保存后放弃：正式版本不受影响；无草稿发布 409 | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-024 | 草稿并发保护 expected_draft_at 不符 409 / 相符 200 | 组内 2 项断言全部通过 | 边界 | PASS |
| SM-025 | 停用 F1 下行：终端 enabled=false，扫码 404 | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-026 | 启用 F1 下行：终端恢复 enabled，扫码放行 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-027 | 自定义通讯项流程 F2 下发：终端自动补建 protocol_configs | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-028 | 删除已发布流程 F2：Hub 列表消失 + 两终端同步移除 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-029 | 手动设备 SM-MAN token + 握手 + 注入一份报告 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-030 | 终端新建本地流程 F3 上行 Hub → 另一终端拉取 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-031 | 同 uid 冲突：终端本地流程 vs Hub 同 uid 流程，服务端为准 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-032 | 冲突列表含本地/远端载荷；非法 action 422；fork 生成冲突副本 | 组内 7 项断言全部通过 | 边界 | PASS |
| SM-033 | 终端删除本地流程 F3 → Hub 删除 → t2 同步移除 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-034 | 终端新建本地产品 SM-LOCAL 上行 Hub → t1 拉取 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-035 | Hub 上传固件 smfw.bin v1 → 两终端自动下载 SHA 一致 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-036 | Hub 与终端固件校验 verify 通过 | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-037 | v1 固件下载响应头 SHA/大小与登记一致 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-038 | 同名重传 v2 新内容 → 两终端当前版本 SHA 更新 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-039 | 烧录流程引用未登记固件发布 422；上传后发布成功并下发 | 组内 4 项断言全部通过 | 边界 | PASS |
| SM-040 | 被引用固件删除 409；删流程后删固件下行到终端 | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-041 | Hub 删除 smfw.bin 下行到两终端 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-042 | 固件边界：空文件/非法名/超长名 422；下载未知固件 404 | 组内 4 项断言全部通过 | 边界 | PASS |
| SM-043 | t1 报告 MES 上传成功 → Hub mes_status 同步 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-044 | t1 删除报告 → Hub 回收站（deleted_by 归属 admin） | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-045 | t1 恢复报告 → Hub 恢复 | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-046 | t1 删除并彻底删除 → Hub 报告消失 | 组内 3 项断言全部通过 | 常规 | PASS |
| SM-047 | Hub 侧删除报告不下行：t2 报告不受影响（文档语义） | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-048 | Hub 回收站链：重复删除 409 / 重复恢复 409 / 未删 purge 409 | 组内 5 项断言全部通过 | 边界 | PASS |
| SM-049 | 终端回收站列表与清空：deleted=true 可见，empty-trash 后彻底消失 | 组内 5 项断言全部通过 | 常规 | PASS |
| SM-050 | v1 report-state action=mes 改写 Hub 报告 MES 状态；旧 seq 丢弃 | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-051 | report-state 边界：未知报告 ignored / 非法 action 422 / 未删 purge ignored | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-052 | 配置文件预置 [hub] 覆盖页面编辑（managed 锁定） | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-053 | managed 键页面编辑 409；未写键页面可改 | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-054 | 预置后同步仍工作：Hub 建 SM-PROV 自动下行 t2 | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-055 | 撤销预置（无 TESTSYSTEM_CONFIG 重启）：url/enabled 不再受管，页面恢复可改 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-056 | 终端重启游标持久化：不全量重拉，主数据保留 | 组内 4 项断言全部通过 | 常规 | PASS |
| SM-057 | Hub 多次变更一次同步按版本序应用到最新 | 组内 1 项断言全部通过 | 常规 | PASS |
| SM-058 | changes 载荷为实体当前内容（非历史快照） | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-059 | changes 边界：since/limit/wait 非法 422；limit=1 分页 has_more | 组内 5 项断言全部通过 | 边界 | PASS |
| SM-060 | 长轮询 wait=0 立即返回；wait=1000 有变更立即返回 | 组内 2 项断言全部通过 | 边界 | PASS |
| SM-061 | 长轮询 wait 期间新变更立即唤醒 | 组内 1 项断言全部通过 | 边界 | PASS |
| SM-062 | v1 push 边界：entity 非法 / key 空 / key 121 / base_revision -1 → 422 | 组内 4 项断言全部通过 | 边界 | PASS |
| SM-063 | v1 push 幂等与版本过期 409 带 remote | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-064 | v1 工站推送 upsert/delete 正常链路 | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-065 | 流程版本规则：同版本不同内容 409；内容变版本号不增 409 | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-066 | Hub 删除被流程引用的产品 → 409 | 组内 1 项断言全部通过 | 边界 | PASS |
| SM-067 | 产品删除后终端引用流程扫码仍放行（源码不校验产品存在）+ 推送被拒记错误 | 组内 5 项断言全部通过 | 边界 | PASS |
| SM-068 | 两终端先后改同一产品：后改者按修改时间胜出并三端收敛；本地比 Hub 旧的推送 409、服务端为准 | 组内 7 项断言全部通过 | 常规 | PASS |
| SM-069 | 冲突条目 local/remote 载荷；fork 把本地改动另存为副本 SM-CONF2-FORK2 | 组内 6 项断言全部通过 | 常规 | PASS |
| SM-070 | 第三产品冲突 discard 处理：冲突清零，Hub 权威不变，不生成副本 | 组内 6 项断言全部通过 | 常规 | PASS |
| SM-071 | Hub 控制台审计：发布/固件/产品/报告操作留痕 | 组内 5 项断言全部通过 | 常规 | PASS |
| SM-072 | 审计按 action/username 过滤精确 | 组内 2 项断言全部通过 | 常规 | PASS |
| SM-073 | 终端审计上行到 Hub（source=terminal 有记录） | 组内 1 项断言全部通过 | 常规 | PASS |
| SM-074 | 审计分页边界 limit 0/501、offset -1 → 422 | 组内 3 项断言全部通过 | 边界 | PASS |
| SM-075 | 长轮询 wait=25 无变更超时返回空 | 组内 1 项断言全部通过 | 边界 | PASS |

## terminal_deep

终端调试、备份与恢复 · [执行步骤与检查逻辑](../blackbox_test/scripts/test_terminal_deep.py)

| 编号 | 操作与场景 | 预期 | 类别 | 结果 |
|---|---|---|---|---|
| TD-001 | PUT settings auto_start=true 持久化 | 200 GET/返回 auto_start=true | 常规 | PASS |
| TD-002 | auto_start 触发方式：scan 本身不建 run（源码确认为前端触发 ProductionPage.vue:375） | scan 200 can_start=true，active=[] 报告 0（后端不自动建 run） | 常规 | PASS |
| TD-003 | 扫码即测（模拟前端 auto_start 行为：scan 通过后立即 POST）全链路 PASS | 201 → PASS + 报告 | 常规 | PASS |
| TD-004 | max_parallel_tests=1：第二个并发 run 被拒（POST 409 / scan 拒绝） | 409 已达最大并行测试数(1/1)；scan can_start=false | 边界 | PASS |
| TD-005 | max_parallel_tests=2：第二个工位并发 run 允许，active 含两条 | 201，两条 RUNNING 都在 active | 边界 | PASS |
| TD-006 | 复测优先级：流程 max_retests=1 覆盖工位策略 5（max_attempts=2） | max_attempts=2（流程级优先，app.py:664-674） | 边界 | PASS |
| TD-007 | 流程未配置 max_retests 跟随工位策略 5（max_attempts=6） | max_attempts=6 | 常规 | PASS |
| TD-008 | 自定义 sn_pattern：匹配 SN 接受、不匹配拒绝 | TDABC123 通过；默认风格 SN 422 | 边界 | PASS |
| TD-009 | 非法正则 / 灾难性回溯正则均 422 | 422 | 边界 | PASS |
| TD-010 | 产品 TD-P-A + 工站 STATION-01 组合唯一带出 fa1（执行台筛选逻辑） | 恰好 1 条且为 fa1 | 常规 | PASS |
| TD-011 | scan 带出绑定产品型号；绑定工站一致可执行 PASS | product_model=TD-P-A，PASS@STATION-01 | 常规 | PASS |
| TD-012 | fa2 绑定 STATION-02：错工站 409，对工站 PASS | 409 / 201→PASS | 边界 | PASS |
| TD-013 | 禁用流程后不再带出（enabled 过滤为空），扫码 404 | 组合匹配 0 条；scan 404 | 边界 | PASS |
| TD-014 | 未绑定组合（P-B+工站3）无流程；已绑 P-B 的 SN 扫 P-A 流程被绑定规则拒绝 | 匹配 0；can_start=false 提示绑定不一致 | 边界 | PASS |
| TD-015 | 绑定冲突 SN 强行 POST 409（绑定不可改写） | 409 | 边界 | PASS |
| TD-016 | 失败后 scan：attempt=2 max_attempts=4（默认策略 3）允许复测 | FAIL → attempt=2/4 可复测 | 常规 | PASS |
| TD-017 | 复测通过：历史 FAIL 留档（FAIL+PASS 两份报告） | PASS；total=2 {FAIL,PASS} | 常规 | PASS |
| TD-018 | PASS 锁：已合格 SN 同流程 scan 拒绝 + POST 409 | can_start=false 已合格；409 | 边界 | PASS |
| TD-019 | 复测次数按 SN+流程独立：换流程 attempt=1 不受影响 | attempt=1 可测 | 边界 | PASS |
| TD-020 | max_retests=0 组：失败一次即禁（max_attempts=1，POST 409） | max_attempts=1 拒绝 | 边界 | PASS |
| TD-021 | 回收站删除释放复测次数（attempt 回 1 可再测）；恢复后重新计入再拒 | 删除后可测 attempt=1；恢复后拒绝 | 边界 | PASS |
| TD-022 | max_retests=1 组：第 2/2 次允许，用完后 scan 拒绝 + POST 409 | 2/2 允许 → 用完拒绝 | 边界 | PASS |
| TD-023 | 策略默认组（未配置流程级）：max_attempts=4 允许复测 | max_attempts=4 | 边界 | PASS |
| TD-024 | 复测累计留档：fail1 SN 两份 FAIL 报告都在 | total=2 全 FAIL | 常规 | PASS |
| TD-025 | extract 正则提数：V=12.34 → 数值 12.34，报告 actual/断言精确 | actual='12.34'，断言 actual=12.34(float) | 常规 | PASS |
| TD-026 | print 提数变量进报告（prints 电压=12.34） | prints[0]={电压:12.34} | 常规 | PASS |
| TD-027 | execute registers（values 映射 [100,200,300]）：${regs.1}=200 路径取值正确 | PASS actual='200' | 常规 | PASS |
| TD-028 | print 对象变量整体 JSON 进报告 | prints=[100, 200, 300] JSON | 常规 | PASS |
| TD-029 | ${last_response} 跨动作/跨步骤传递：步2断言=PASS，步3 print 留存值 | 步2 actual=PASS；步3 prints=PASS | 常规 | PASS |
| TD-030 | subflow 输出 ${subflows.call_x.result}=42、inputs 回传 ${sn} 精确核对 | after 断言 actual=42/42，k=sn 通过 | 常规 | PASS |
| TD-031 | parallel 输出 ${branches.b0.v}=7 / ${branches.b1.v}=9 实际值核对 | after 断言 actual=[7,9,0] 全过 | 常规 | PASS |
| TD-032 | 并行分支上下文深拷贝隔离：主上下文 v 仍为 0 | 主 v=0（control_flow.py:437 deepcopy） | 常规 | PASS |
| TD-033 | condition 按变量走分支：g=1→then(TRUE)，g=0→else(FALSE) | TRUE/then + FALSE/else，各执行对应分支 | 常规 | PASS |
| TD-034 | loop while 计数变量：iteration 1..4 共 4 轮，prints=1/2/3/4，循环后 seen=4 | 4 轮 prints 1..4；after seen=4 | 常规 | PASS |
| TD-035 | simulator latency 400ms + timeout_ms 150 + retries 2：超时 FAIL，attempts=3 | FAIL attempts=3 超时文案（executor.py:1229 收尾预算判定） | 边界 | PASS |
| TD-036 | 重试语义：每次失败立即重试（无间隔），prints 按 attempt 1/2/3 累计 | attempts=3 prints attempt=[1,2,3] | 常规 | PASS |
| TD-037 | on_fail=continue：中间失败后续仍执行，报告含全部 3 项 [PASS,FAIL,PASS] | FAIL；items=[PASS,FAIL,PASS] summary 2/1 | 常规 | PASS |
| TD-038 | 交互等待不占测试项时限：timeout_ms=500 等 1.1s 后确认仍 PASS，duration&lt;500 | PASS duration_ms&lt;500（paused_ms 扣除） | 边界 | PASS |
| TD-039 | confirm 超时后 retries 生效：第 1 次弹窗超时，第 2 次及时确认 → PASS attempts=2 | 第二次弹窗确认 PASS attempts=2 | 边界 | PASS |
| TD-040 | 运行后 PUT 修改流程：旧报告 script.version/name 快照不变（详情+下载一致） | 流程 v2；旧报告仍 v1 原名 | 常规 | PASS |
| TD-041 | download JSON 字段齐全（17 个顶层字段） | 含全部顶层字段 | 常规 | PASS |
| TD-042 | 修改后新运行使用新快照（v2 新名） | version=2 name=TD-快照改后 | 常规 | PASS |
| TD-043 | auto_upload=true：运行结束自动上传 SUCCESS，虚拟 MES 收到报文 + Idempotency-Key=report_no | SUCCESS；event/data.report_no/data.sn/幂等键正确 | 常规 | PASS |
| TD-044 | auto_upload=false：报告保持 PENDING，不发送报文 | PENDING received 不增 | 常规 | PASS |
| TD-045 | 自动上传失败链路：不可达→FAILED+失败日志；修复后手动重试 SUCCESS，attempts=2 两条日志 | FAILED→SUCCESS attempts=2 logs=2 | 常规 | PASS |
| TD-046 | repeat_test_guard 关：已合格 SN 可复测，新报告独立上传（幂等键为新 report_no，mes.py 无 guard 逻辑） | 关时可测 max=0 新报文新键；开后拒绝 | 边界 | PASS |
| TD-047 | 重复上传幂等：SUCCESS 报告再传直接返回，不新增报文 | SUCCESS received 不增 | 边界 | PASS |
| TD-048 | breakpoint 启动即暂停首项；debug-active 找回、active 不含 | paused@s1；debug-active=该运行 | 常规 | PASS |
| TD-049 | step 执行当前项后暂停下一项；变量快照含执行后的 voltage=12.3 | s1 PASS paused@s2 variables.voltage=12.3 | 常规 | PASS |
| TD-050 | continue 跑到结束 PASS；调试不产生正式报告（report_id=null 报告数 0） | PASS report=null 报告 0 finished=true | 常规 | PASS |
| TD-051 | 调试不消耗复测次数：调试后正式 scan attempt=1 可测 | attempt=1 | 边界 | PASS |
| TD-052 | only 只执行目标：s2 PASS，s1/s3 保持 PENDING+说明，target_done=true | s2 PASS 其余 PENDING | 常规 | PASS |
| TD-053 | from 从目标执行到末尾：s1 跳过 PENDING，s2/s3 PASS | s1 PENDING s2/s3 PASS | 常规 | PASS |
| TD-054 | stop 中止调试：FAIL error 含中止，无报告 | FAIL 中止 report=null | 常规 | PASS |
| TD-055 | 对已结束调试发命令 409 | 409 | 边界 | PASS |
| TD-056 | input send_data 模板替换：填 20 后实际下发 AT+CAL=20（TCP 记录器核对字节），报告 actual='20' | PASS；记录器收到 AT+CAL=20；actual='20' | 常规 | PASS |
| TD-057 | confirm timeout_ms=1 极小超时 → FAIL 超时文案 | FAIL 人工确认超时 | 边界 | PASS |
| TD-058 | abort 终止：运行 FAIL error=操作员终止了测试，正式报告留档（后续项未执行） | FAIL + 报告 FAIL + 后续项未执行 | 常规 | PASS |
| TD-059 | confirm message 模板渲染实测值：弹窗文案=电压 12.3 V 请确认 | message 含渲染后的 12.3 | 常规 | PASS |
| TD-060 | v2 并行一处 abort 全运行终止：两弹窗、FAIL、控制节点 INTERRUPTED、无残留交互 | 2 弹窗→abort→FAIL INTERRUPTED | 边界 | PASS |
| TD-061 | CSV 组合筛选 sn+status=FAIL：BOM+中文表头+行数与列表一致 | BOM/中文/行数一致 | 常规 | PASS |
| TD-062 | CSV 工站筛选与列表 total 一致 | 行数=total+1 | 常规 | PASS |
| TD-063 | CSV 全量导出行数=报告总数+表头；中文流程名不乱码 | 全量一致；含中文流程名 | 常规 | PASS |
| TD-064 | download JSON 与详情一致（report_no/sn/items 数） | report_no/sn/items 一致 | 常规 | PASS |
| TD-065 | 运行中强杀进程→重启：run 标 FAIL error=服务重启导致测试中断（database.recover_interrupted_runs） | FAIL + 中断文案 | 常规 | PASS |
| TD-066 | 中断运行无完整报告（report_id=null 报告数 0），未完成项标 FAIL 可重测提示 | 无报告；两项 FAIL 服务重启文案 | 常规 | PASS |
| TD-067 | 重启后工位释放（active=[]），中断 SN 不消耗次数可重测（attempt=1） | active=[] attempt=1 可测 | 边界 | PASS |
| TD-068 | 中断 SN 重测全链路 PASS | 201→PASS | 常规 | PASS |
| TD-069 | API 创建备份 201 + 下载 zip（含数据库与 manifest） | 201；zip 魔数 PK | 常规 | PASS |
| TD-070 | 备份后新增 1 份报告与 1 个账号（制造恢复差异） | 登录 200；total=T0+1 | 常规 | PASS |
| TD-071 | 服务运行中执行 --restore 被拒（提示先停止服务） | 非 0 退出 + 正在运行 | 边界 | PASS |
| TD-072 | 损坏 zip 恢复被拒（不是有效的 zip），原数据未动 | 非 0 + 损坏提示；db 仍在 | 边界 | PASS |
| TD-073 | CLI --restore 成功：restore-previous/&lt;时间&gt;/ 保存旧库 | rc=0；restore-previous 含旧 db | 常规 | PASS |
| TD-074 | 恢复后数据回到备份点：报告数=T0，备份后账号消失 | total=T0；tdafter 不存在 | 常规 | PASS |
| TD-075 | 备份后建立的会话 Cookie 恢复后失效（401） | 401 | 边界 | PASS |
| TD-076 | 恢复后服务正常：admin 可登录、设置可读（默认策略回备份点） | settings 可读 max_retests=3 | 常规 | PASS |
