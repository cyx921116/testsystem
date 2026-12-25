@echo off
rem 常驻运行 Hub：正常退出或已有健康实例在跑（退出码 0）直接结束，不空转重启；异常退出（非 0）5 秒后自动拉起。
rem 仓库里是 UTF-8，build.py 打包时转成 GBK 与 CRLF。
chcp 936 >nul
setlocal
cd /d "%~dp0"
if not exist "%~dp0testsystem\testsystem.exe" (
  echo [错误] 没找到 testsystem\testsystem.exe：请确认本脚本与 testsystem 文件夹在同一个目录。
  pause
  exit /b 1
)
echo ============================================================
echo  Pilot 主数据服务端（Hub）常驻模式
echo  - 异常退出会在 5 秒后自动重新启动
echo  - 正常退出或已有实例运行时自动结束，不会重复占端口
echo  - 停止服务：在本窗口按 Ctrl+C 并选择“是”，或直接关闭本窗口
echo ============================================================
:loop
"%~dp0testsystem\testsystem.exe" --hub %*
set "RC=%errorlevel%"
if "%RC%"=="0" exit /b 0
echo [%date% %time%] Hub 异常退出（代码 %RC%），5 秒后自动重启...
timeout /t 5 /nobreak >nul
goto loop
