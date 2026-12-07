CC2530 烧录工具（TI SmartRF Flash Programmer 1.12.8）——本目录随 Windows 发布包分发。

部署工位时：双击 Setup_SmartRF_Flash_Programmer-1.12.8.exe，按默认选项安装
（同时装好 CC Debugger 的 USB 驱动）。

安装完成后，在「固件烧录」页建一条 external_tool 通道，命令模板指向安装目录
（默认 C:\Program Files (x86)\Texas Instruments\SmartRF Tools\Flash Programmer 1.12.8\）
下的烧录程序；${firmware} 会被替换成固件仓里的文件路径。
具体命令行参数以安装目录内的帮助文档（SWRU069）为准。

TI 许可提示：本安装器仅限公司内部工位部署使用，不得对外再分发（TI 软件许可条款）。
