ST-Link 调试探针驱动（STM32 ST-LINK Utility v4.6.0 安装器）——本目录随 Windows 发布包分发。

部署工位时：双击 STM32_ST-LINK_Utility_v4.6.0_setup.exe，按默认选项安装
（安装器包含 ST-Link 的 USB 驱动）。装完后 pyocd 后端即可通过 ST-Link 探针
烧录 STM32 / LPC1768 等 Cortex-M 芯片（pyOCD 库已随程序打包，无需别的软件）。

装完驱动即可；ST-LINK Utility 图形工具本身不是本系统的运行依赖，只是驱动随它分发。
