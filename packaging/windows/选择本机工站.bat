@echo off
rem 一键把本机切换为 001~004 中某个工站：复制对应的预置配置文件到本目录下的 testsystem.conf（与 testsystem 文件夹并列）。
rem 纯文件复制，不需要 Python / sqlite 工具；不会强杀正在运行的测试。
rem 仓库里是 UTF-8，build.py 打包时转成 GBK 与 CRLF。
chcp 936 >nul
setlocal
set "CFG_DIR=%~dp0station-config"
if not exist "%CFG_DIR%\testsystem-001.conf" (
  echo [错误] 没找到工站配置目录：%CFG_DIR%
  echo 请确认「station-config」文件夹与本脚本在同一目录。
  pause
  exit /b 1
)
echo ============================================================
echo  请选择本机所属工站编号（一台 Hub 下各终端工站编号必须不同）：
echo    1 = 001  MAKERA_A1S 整机功能初测工站
echo    2 = 002  MAKERA_A1S 整机精度校准标定工站
echo    3 = 003  MAKERA_A1S 疲劳后复检工站
echo    4 = 004  MAKERA_A1S 待机老化
echo ============================================================
choice /c 1234 /n /m "请输入 1 / 2 / 3 / 4："
set "PICK=%errorlevel%"
set "STATION=001"
if "%PICK%"=="2" set "STATION=002"
if "%PICK%"=="3" set "STATION=003"
if "%PICK%"=="4" set "STATION=004"

copy /y "%CFG_DIR%\testsystem-%STATION%.conf" "%~dp0testsystem.conf" >nul
if errorlevel 1 (
  echo [错误] 复制配置失败：请检查本目录是否可写（配置文件要放在本目录下，与 testsystem 文件夹并列）。
  pause
  exit /b 1
)
echo 已设置本机工站编号为 %STATION%，并预置了 Hub 地址与自动接入（配置文件：本目录下的 testsystem.conf）。
echo 若终端服务正在运行，请关闭它的服务窗口后重新双击「启动.bat」即可生效（也可运行「安装开机自启.bat」让它以后随登录自启）。
pause
