@echo off
rem 取消「安装Hub开机自启.bat」安装的开机自启快捷方式（不会强杀正在运行的 Hub）。
rem 仓库里是 UTF-8，build.py 打包时转成 GBK 与 CRLF。
chcp 936 >nul
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'Pilot 主数据服务端（Hub）.lnk';" ^
  "try {" ^
  "  if (Test-Path -LiteralPath $shortcut) { Remove-Item -LiteralPath $shortcut; Write-Output '已删除 Hub 开机自启快捷方式。' } else { Write-Output '没有找到 Hub 开机自启快捷方式。' }" ^
  "} catch { Write-Output ('删除快捷方式失败：' + $_.Exception.Message); exit 1 }"
if errorlevel 1 (
  echo [错误] 取消失败，原因见上面。
)
echo 提示：本操作只取消下次开机自启；若要立即停止当前正在运行的 Hub，请到任务栏找到「启动主服务端常驻.bat」窗口关闭它。
pause
