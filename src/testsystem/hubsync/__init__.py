"""终端 → Hub / 云端 的同步客户端包。

- ``client``：urllib 实现的最小 HTTP 客户端（握手、主数据推拉、数据上行）；
- ``outbox``：发件箱——待上行数据与业务写入同事务入队，发送、确认、退避都在这里；
- ``master`` / ``ingest`` / ``hub_settings``：终端侧的主数据双向同步、测试数据打包上行、配置；
- ``manager``：终端的后台同步线程与状态查询。

厂内 Hub 上报云端（``testsystem.hub.uplink``）复用这里的 ``client`` / ``outbox`` 和
``ingest.push_outbox_row``：它对云端来说就是一台“终端”。
"""
