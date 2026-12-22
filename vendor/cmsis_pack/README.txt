CMSIS 器件支持包（Device Family Pack）——本目录随 Windows 发布包分发。

pyOCD 只内置了少量常见 Cortex-M 器件（STM32F1/F4/F7/H7、LPC1768 等），其余型号
（如 STM32G4 系列）必须靠厂商的 CMSIS DFP 包才能识别 target。放在这里的 .pack 文件
由 pyocd 后端在烧录前自动加载：通道「目标器件」直接填包里的器件名即可（大小写不敏感），
不需要联网下载，也不需要再配「CMSIS Pack 路径」。

目录内容：
- Keil.STM32G4xx_DFP.2.2.0.pack —— ST 官方 STM32G4 系列 DFP（Keil 包服务器分发），
  含 STM32G431/441/471/473/474/483/484/491/499/A1 等全部器件与对应 Flash 算法。
  典型器件名：STM32G431VBTx（Carvera A1S 打刀电机板）、STM32G431CBTx、STM32G474RETx。
  许可：Apache-2.0 + BSD-3-Clause（许可全文在包内 LICENSE* 文件），可随软件分发。

要加别的型号：从 https://www.keil.com/pack/ 下载对应的 .pack（或在装有 pyocd 的
环境里执行 pyocd pack find <型号> 查包名）放进本目录即可，后端会一起加载。
同一个目录里放多个 .pack 没问题，烧录时只注册与「目标器件」名一致的那一个。
