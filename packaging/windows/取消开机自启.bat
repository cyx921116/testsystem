@echo off
rem 仓库里是 UTF-8，build.py 打包时转成 GBK（原因见「启动.bat」）
chcp 936 >nul
setlocal
rem 删除「安装开机自启.bat」放在当前用户“启动”文件夹里的快捷方式。
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'Pilot 生产测试系统.lnk';" ^
  "try {" ^
  "  if (Test-Path -LiteralPath $shortcut) { Remove-Item -LiteralPath $shortcut; Write-Output '已删除开机自启快捷方式。' } else { Write-Output '没有安装开机自启，不需要处理。' }" ^
  "} catch { Write-Output ('删除快捷方式失败：' + $_.Exception.Message); exit 1 }"
if errorlevel 1 (
  echo [错误] 取消开机自启失败，原因见上面。也可以手动操作：按 Win+R 输入 shell:startup 回车，删除里面的快捷方式。
)
pause
