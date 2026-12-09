CC2530 烧录工具（TI SmartRF Flash Programmer）——本目录随 Windows 发布包分发。

目录内容：
- smartrf_flash_programmer/  —— 官方安装目录的完整拷贝（bin/SmartRFProgConsole.exe + DLL、doc/），
  固件烧录的 CC2530 后端（后端名 cc2530）默认就用这里的工具，通道 tool_path 留空即可，无需再安装。
- Setup_SmartRF_Flash_Programmer-1.12.8.exe —— 官方安装器。烧录本身不用它；首次部署工位时跑一次，
  主要是装 CC Debugger 的 USB 驱动（也可以继续用机器上已有的 TI 安装目录，把通道 tool_path 指过去）。

使用：固件烧录页新增通道 → 后端选「CC2530（SmartRF）」→ 选烧录动作（默认 auto）→ 保存；
烧录台/流程选这条通道即可。固件必须是 Intel HEX（.hex / .hem），.bin 请先转换。

TI 许可提示：本工具仅限公司内部工位部署使用，不得对外再分发（TI 软件许可条款）。
