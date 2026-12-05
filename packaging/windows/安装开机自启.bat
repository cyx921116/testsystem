@echo off
rem 仓库里是 UTF-8，build.py 打包时转成 GBK（原因见「启动.bat」）
chcp 936 >nul
setlocal
set "LAUNCHER=%~dp0启动.bat"
if not exist "%LAUNCHER%" (
  echo [错误] 没找到 %LAUNCHER%：请把本脚本和「启动.bat」放在同一个目录。
  pause
  exit /b 1
)
rem 在当前用户的“启动”文件夹里放一个快捷方式：每次登录 Windows 后自动运行「启动.bat」。不需要管理员权限。
rem PowerShell 一句出错就停（ErrorActionPreference=Stop 加 try/catch），最后确认快捷方式真的写进去了：
rem 不这样写的话，中间某句出错后它还会往下走、照常打印“已创建”，退出码也是 0，批处理按退出码发现不了。
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "try {" ^
  "  $startup = [Environment]::GetFolderPath('Startup');" ^
  "  if (-not $startup) { throw '找不到当前用户的“启动”文件夹' };" ^
  "  $shortcut = Join-Path $startup 'Pilot 生产测试系统.lnk';" ^
  "  $shell = New-Object -ComObject WScript.Shell;" ^
  "  $link = $shell.CreateShortcut($shortcut);" ^
  "  $link.TargetPath = $env:LAUNCHER;" ^
  "  $link.WorkingDirectory = [IO.Path]::GetDirectoryName($env:LAUNCHER);" ^
  "  $link.Save();" ^
  "  if (-not (Test-Path -LiteralPath $shortcut)) { throw '快捷方式没有写进启动文件夹' };" ^
  "  Write-Output ('已创建开机自启快捷方式：' + $shortcut)" ^
  "} catch { Write-Output ('创建快捷方式失败：' + $_.Exception.Message); exit 1 }"
if errorlevel 1 (
  echo.
  echo [错误] 开机自启没有设置成功，原因见上面。也可以手动操作：
  echo        按 Win+R 输入 shell:startup 回车，把「启动.bat」的快捷方式放进打开的文件夹。
  pause
  exit /b 1
)
echo.
echo 已设置开机自启：当前 Windows 用户每次登录后自动启动服务（会弹出一个服务窗口，关闭它即停止服务）。
想取消时运行「取消开机自启.bat」。
pause
