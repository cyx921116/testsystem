// Pilot 生产测试系统 — 当前架构 C4 模型（Structurizr DSL）
// 证据索引见 system-model.evidence.md；生成日期 2026-12-19；版本 0.12.0
// 视图：SystemLandscape / TerminalContext / TerminalContainers / TerminalComponents / HubContainers / CloudContainers
workspace "Pilot 生产测试系统" "生产测试、SN 追溯、低代码流程编排与 MES 上报系统（当前架构，v0.12.0）" {

    model {
        admin = person "管理员" "全部功能、账号管理、系统设置、报告删除/恢复（auth.py ROLES）"
        engineer = person "工程师" "流程编排、通讯配置、固件烧录、数据同步等按功能授权（users.features）"
        operator = person "操作工" "扫码、执行测试与老化、查看运行与报告"

        mes = softwareSystem "MES 系统" "外部制造执行系统：接收测试报告上传，提供产品/工站主数据（mes.py / mes_master.py，HTTP，地址可配置）" {
            tags "External"
        }
        hardware = softwareSystem "产品硬件 / 仿真器" "被测产品：串口 / TCP / CAN / Modbus / BLE / MQTT / J-Link / Carvera(Makera USB)；默认内置仿真器可无硬件运行（protocols.py）" {
            tags "External"
        }

        // 厂内边界：terminal 与 hub 部署在工厂/产线内（cloud 为可选异地部署）
        terminal = softwareSystem "测试终端 testsystem" "单机工作站：FastAPI + Vue3 SPA + SQLite，单进程运行；扫码→测试→报告→MES 上报（默认 :8000）" {
                spa = container "终端 Web 界面" "Vue 3 + TypeScript 单页应用：执行台、流程大纲树编辑器、报告中心、老化、设置等；构建产物由 FastAPI 托管" "Vue 3 / Vite / CodeMirror"
                api = container "终端服务" "FastAPI 应用：API、权限/审计中间件、测试执行、老化管理、烧录、MES、同步、备份/更新（app.py，约 3956 行）" "Python 3.12 / FastAPI / Uvicorn 单进程" {
                    authc = component "认证与授权" "PBKDF2 密码、签名会话 Cookie、admin/engineer/operator 角色 + 按功能授权" "auth.py"
                    auditc = component "操作日志" "ASGI 中间件记录写请求与越权访问" "audit.py"
                    compilerc = component "流程编译器" "低代码 JSON 校验与 v2 控制流（条件/并行/循环/子流程）编译；Excel 表格导入" "compiler.py / control_compiler.py / flow_table.py"
                    executorc = component "测试执行器" "运行生命周期、v1 顺序执行与 v2 递归执行、断言/重试、报告定稿" "executor.py / control_flow.py"
                    protocolsc = component "通讯适配层" "统一协议适配器 + 二进制编解码 + Carvera 规约 + 串口探测" "protocols.py / data_codec.py / carvera.py / serial_ports.py"
                    agingc = component "老化任务管理器" "任务/通道数据、spawn 子进程拉起/监视/落库、看门狗与重启恢复" "aging.py（AgingManager）"
                    flashc = component "固件烧录" "固件仓、烧录任务与后端：ESP / pyOCD / CC2530 / FlashMagic / Forge" "flasher.py / flash_jobs.py / flashers/*"
                    mesc = component "MES 集成" "报告 HTTP 上传（urllib）、上传日志、产品/工站主数据同步" "mes.py / mes_master.py"
                    syncc = component "Hub 同步管理器" "五个后台线程：主数据推送、长轮询拉取、测试数据上行、心跳、局域网发现；outbox 与业务写入同事务入队" "hubsync/manager.py / outbox.py / master.py / ingest.py"
                    resourcesc = component "通讯资源占用登记" "生产测试/手动控制/老化通道启动前互查串口与设备占用" "comm_resources.py"
                    opsc = component "运维支撑" "备份恢复、后台清理与自动备份、在线更新与优雅停机" "backup.py / maintenance.py / updater.py / server_runtime.py"
                    dbc = component "数据访问层" "SQLite 表结构/迁移/事务（WAL、外键、busy_timeout）" "database.py"
                }
                db = container "终端数据库" "products/scripts/reports/test_runs/aging_*/sync_outbox/audit_logs 等 28+ 表；单进程写库" "SQLite（data/testsystem.db）" {
                    tags "Database"
                }
                agingproc = container "老化通道子进程" "每通道一个 multiprocessing(spawn) 进程，循环执行流程；持流程快照，不连数据库，经管道回报结果；1~64 通道" "aging_worker.py / Python multiprocessing"
                files = container "数据目录文件" "固件仓 firmware/、备份 backups/、日志 logs/、更新包 updates/、同步出站 data/sync-outbox" "文件系统（data/）"
            }

            hub = softwareSystem "主数据服务端 Hub" "同一可执行文件 --hub 启动（默认 :8100，hub-data/）：主数据唯一写入与分发、测试数据汇总、控制台看板；不导入执行器与硬件驱动" {
                console = container "控制台 Web 界面" "生产看板、六个统计页、流程发布与下发、固件/维修/终端/账号管理（第二个 Vite 入口 hub.html）" "Vue 3 / Vite"
                hubapi = container "Hub 服务" "FastAPI：设备 token 握手、自助接入 enroll、UDP 发现应答、apply_change 主数据写入、长轮询通知、上行落库、控制台写接口" "Python / FastAPI（hub/app.py）"
                hubdb = container "Hub 数据库" "主数据 + 变更日志 + 上行测试数据 + 终端注册（hub/schema.py）" "SQLite（hub-data/）" {
                    tags "Database"
                }
                hubfiles = container "制品与固件仓库" "报告 JSON 制品（storage.py）、固件仓库与分发（firmware.py）、更新包仓库（update.py）" "文件系统（hub-data/）"
            }

        cloud = softwareSystem "云端汇总服务（可选）" "同一应用 --cloud 启动（默认 :8200，cloud-data/）：接收各厂 Hub 主动上报，异地只读查看；中心账号库 + 每站点一个库（hub/context.py）" {
            cloudapi = container "云端服务" "复用 Hub 应用：relay 接收主数据转发、ingest 接收测试数据、按站点路由数据源" "Python / FastAPI（hub/app.py + relay.py）"
            clouddb = container "中心库 + 站点库" "中心库：账号/站点注册/接入 token 哈希；站点库：cloud-data/sites/<站点>/hub.db" "SQLite" {
                tags "Database"
            }
        }

        // 人员 → 系统
        admin -> spa "管理账号/设置/报告（浏览器）"
        engineer -> spa "编排流程/配置通讯/烧录（浏览器）"
        operator -> spa "扫码执行测试与老化（浏览器）"
        admin -> console "看板/流程发布/终端管理（浏览器）"

        // 终端内部
        spa -> api "HTTP JSON API（HttpOnly Cookie 会话）"
        api -> db "读写（事务）"
        api -> files "固件/备份/日志/更新包"
        api -> agingproc "spawn 拉起 + 管道消息（结果上行 / stop 下行）"
        agingproc -> hardware "循环执行流程，直接操作设备"
        api -> hardware "测试执行 / 手动控制 / 烧录"
        api -> mes "报告上传 + 主数据同步（HTTP，urllib）"

        // 组件关系
        authc -> dbc "账号/会话/功能授权"
        auditc -> dbc "写请求与越权日志"
        compilerc -> protocolsc "校验通讯项/编解码配置"
        executorc -> protocolsc "发送/接收/设备操作"
        executorc -> dbc "运行/明细/报告落库"
        agingc -> agingproc "拉起/监视/停止"
        agingc -> dbc "任务/通道/轮次落库"
        agingc -> resourcesc "启动前占用检查"
        flashc -> files "固件仓读取"
        flashc -> dbc "烧录记录"
        mesc -> dbc "上传日志/主数据"
        syncc -> dbc "outbox 同事务入队 / 主数据副本落库"
        opsc -> db "备份/恢复"
        opsc -> files "备份 zip / 更新包"
        executorc -> resourcesc "启动前占用检查"

        // 终端 ↔ Hub
        syncc -> hubapi "主数据推送 / 长轮询拉取(~1s) / 运行包上行 / 心跳 / enroll（HTTP + token）"
        hubapi -> hubdb "apply_change 唯一写入 / 上行落库"
        hubapi -> hubfiles "报告制品 / 固件分发"
        console -> hubapi "HTTP JSON API"
        hubapi -> syncc "长轮询应答：主数据变更 / 固件下载任务（终端拉取）"

        // Hub ↔ 云端
        hubapi -> cloudapi "uplink 线程主动上报：主数据按变更日志游标转发 + 测试数据上行（HTTP）"
        cloudapi -> clouddb "relay/ingest 按站点落库"
        admin -> cloudapi "异地只读查看（浏览器，复用控制台）"

        // 部署形态说明（文档证据，非运行时观测）
        // 终端/Hub/云端共用一个 PyInstaller 包，按 --hub / --cloud 命令行区分角色（__init__.py:436）
    }

    views {
        systemLandscape "Landscape" "系统全景：三种角色、终端/Hub/云端三种服务形态、MES 与硬件外部系统" {
            include *
            autoLayout
        }

        systemContext terminal "TerminalContext" "测试终端边界：谁在用、连什么外部系统" {
            include *
            autoLayout
        }

        container terminal "TerminalContainers" "终端容器：SPA / FastAPI 单进程 / SQLite / 老化子进程 / 数据目录" {
            include *
            autoLayout
        }

        component api "TerminalComponents" "终端服务内部组件（均有代码文件对应）" {
            include *
            autoLayout
        }

        container hub "HubContainers" "Hub 容器：控制台 / 服务 / 数据库 / 制品仓库" {
            include *
            autoLayout
        }

        container cloud "CloudContainers" "云端汇总服务（可选部署）：中心库 + 每站点一个库" {
            include *
            autoLayout
        }

        styles {
            element "External" {
                background #999999
                color #ffffff
            }
            element "Database" {
                shape cylinder
            }
            element "Person" {
                shape person
                background #08427b
                color #ffffff
            }
        }
        theme default
    }
}