@echo off
rem 给 Hub 配置当前 Windows 用户的开机自启（快捷方式指向常驻启动脚本，最小化窗口运行）。
rem 仓库里是 UTF-8，build.py 打包时转成 GBK 与 CRLF。
chcp 936 >nul
setlocal
set "LAUNCHER=%~dp0启动主服务端常驻.bat"
if not exist "%LAUNCHER%" (
  echo [错误] 没找到 %LAUNCHER%：请确认本脚本与 启动主服务端常驻.bat 放在一起。
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "try {" ^
  "  $startup = [Environment]::GetFolderPath('Startup');" ^
  "  if (-not $startup) { throw '找不到当前用户的启动文件夹' };" ^
  "  $shortcut = Join-Path $startup 'Pilot 主数据服务端（Hub）.lnk';" ^
  "  $shell = New-Object -ComObject WScript.Shell;" ^
  "  $link = $shell.CreateShortcut($shortcut);" ^
  "  $link.TargetPath = $env:LAUNCHER;" ^
  "  $link.WorkingDirectory = [IO.Path]::GetDirectoryName($env:LAUNCHER);" ^
  "  $link.WindowStyle = 7;" ^
  "  $link.Description = 'Pilot Hub 常驻服务（异常自动重启）';" ^
  "  $link.Save();" ^
  "  if (-not (Test-Path -LiteralPath $shortcut)) { throw '快捷方式没有写进启动文件夹' };" ^
  "  Write-Output ('已创建开机自启快捷方式：' + $shortcut)" ^
  "} catch { Write-Output ('创建快捷方式失败：' + $_.Exception.Message); exit 1 }"
if errorlevel 1 (
  echo [错误] Hub 开机自启设置失败。
  pause
  exit /b 1
)
echo.
echo 已设置 Hub 开机自启：当前 Windows 用户登录后自动以最小化窗口启动 Hub（异常自动重启）。
echo 首次部署请确认已运行一次「配置Hub防火墙端口.bat」放行 8100 端口，且 Windows 已设置自动登录（或登录一次）。
set /p "STARTNOW=现在立即启动 Hub 吗？输入 Y 启动，其他键稍后手动启动："
if /i "%STARTNOW%"=="Y" (
  start "Pilot Hub" /min "%~dp0启动主服务端常驻.bat"
  echo 已拉起 Hub 常驻进程（在任务栏最小化窗口中运行）。
)
pause
