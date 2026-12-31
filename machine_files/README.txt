machine_files —— 项目固定的机器文件目录（必须随项目保留）
======================================================

用途：集中存放测试终端执行流程时上传到机器的全部本地源文件。本项目永久保留本目录，
不允许删除或挪走；以后更新 TF 卡文件或聚合固件包时直接替换本目录内对应文件并同步流程中的 MD5/大小断言。

目录结构：
- A1SATC/                       Makera A1S ATC 机型的 TF 卡源目录（映射到机器 /sd）
- A1S/                          Makera A1S QTC（A1S）机型的 TF 卡源目录（映射到机器 /sd）
- firmware-v0.0.14.0.0.10.bin  机器在线升级用的聚合固件包

打包与安装后的位置：
- PyInstaller 按 packaging/testsystem.spec 的 datas 把本目录整体打进程序内置目录
  testsystem/_internal/testsystem/machine_files/（即运行时 sys._MEIPASS/testsystem/machine_files）。
- packaging/build.py 每次组装发布包（更新包就是该发布包 zip）都会调用 verify_bundled_machine_files 强制核对齐全。
- 终端在线更新会替换 testsystem/ 程序目录且不会跳过 _internal/testsystem/machine_files，所以安装后与每次在线更新后包内都有最新机器文件。
- 流程里写相对路径 machine_files/...（如 machine_files/A1SATC/config.txt），由协议层自动解析到该内置目录，
  不依赖现场电脑的盘符（不再写死 E:\ 或 D:\ 绝对路径）。

注意：.gitattributes 对本目录设置 machine_files/** -text，禁止 git 换行符归一化，确保 CI 和克隆出来的文件 MD5、字节数与入库时完全一致。
