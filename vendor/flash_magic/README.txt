Flash Magic 13.65（Embedded Systems Academy，NXP LPC 系列串口烧录的官方工具）——本目录整目录随 Windows 发布包分发。

烧录通道后端选 flashmagic、tool_path 留空即自动加载本目录的 fm.exe（免安装绿色版）；
命令行用法与配方见 docs/FIRMWARE_FLASH.md §5.5。LPC1768 实测只在 57600 波特率下
autobaud 可靠；`--hardwareispentry` 需要 DTR/RTS 接线支持（或手动按 ISP 键复位进 ISP）。

来源：本机已安装的 Flash Magic（`C:\Program Files (x86)\Flash Magic`）原样拷贝，
未做修改；升级时用新版安装后重拷本目录并重新执行发布包构建。许可：Flash Magic 对
LPC 系列免费使用（见 FMReleaseNotes.txt 与 https://www.flashmagictool.com/）。
