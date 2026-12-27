@echo off
rem 仓库里本文件是 UTF-8；build.py 打包时会转成 GBK（中文 Windows 的 cmd 编码）。cmd 在 chcp 65001 下读含中文的
rem 批处理会算错文件位置（把半行当成命令执行），所以不能用 UTF-8 加 65001 的写法。
chcp 936 >nul
setlocal
cd /d "%~dp0"
if not exist "testsystem\testsystem.exe" (
  echo [错误] 没找到 testsystem\testsystem.exe：请确认压缩包完整解压，本脚本要和 testsystem 目录放在一起。
  pause
  exit /b 1
)
echo 正在启动 Pilot 生产测试系统。关闭本窗口即停止服务；监听地址见下面“监听地址”一行。
echo 数据目录 data 与配置文件 testsystem.conf 都在本目录下（与 testsystem 文件夹并列），在线升级不会动它们。
echo 需要临时换端口时可以这样：启动.bat --port 9000
echo.
"%~dp0testsystem\testsystem.exe" %*
echo.
echo 服务已停止。
pause
