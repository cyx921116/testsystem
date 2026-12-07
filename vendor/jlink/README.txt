J-Link 烧录驱动（SEGGER J-Link Software）——本目录随 Windows 发布包分发。

部署工位时：双击运行 JLink_Windows_V1010a_x86_64.exe，按默认选项安装（含 J-Link USB 驱动）。
安装完成后，本系统「固件烧录」的 jlink 后端即可使用（pylink 自动找到安装目录里的 DLL），
J-Link 探针首次插上等 Windows 装完驱动再连。

注意：J-Link 后端的量产校验/安全解锁尚未按芯片封装（见 docs/FIRMWARE_FLASH.md §5.7），
SWD 烧录优先用 pyocd 后端（已内置，无需 SEGGER 软件）。

jlink 的库依赖 pylink-square 已随程序打包；这里的安装器只需要装一次，升级 SEGGER 软件
直接换本目录的安装包并重新执行发布包构建。
