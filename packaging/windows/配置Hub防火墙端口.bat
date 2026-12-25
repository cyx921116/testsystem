@echo off
rem 在 Windows 防火墙放行 Hub 的 TCP（网页与接口）和 UDP（终端自动发现）端口，默认 8100。
rem 重复运行幂等：先删同名规则再重建，不会出现一堆重复规则。需要管理员权限（自动弹出 UAC 提权）。
rem 仓库里是 UTF-8，build.py 打包时转成 GBK 与 CRLF。
chcp 936 >nul
setlocal
set "PORT=%~1"
if "%PORT%"=="" set "PORT=8100"
set "FWPORT=%PORT%"

net session >nul 2>&1
if errorlevel 1 (
  echo 需要管理员权限，正在请求 UAC 提权窗口继续配置防火墙...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -ArgumentList '%PORT%' -Verb RunAs"
  exit /b 0
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$p = [int]$env:FWPORT;" ^
  "if ($p -lt 1 -or $p -gt 65535) { Write-Output '端口不合法'; exit 1 };" ^
  "try {" ^
  "  Remove-NetFirewallRule -Name 'PilotHub-TCP-Port' -ErrorAction SilentlyContinue;" ^
  "  Remove-NetFirewallRule -Name 'PilotHub-UDP-Port' -ErrorAction SilentlyContinue;" ^
  "  New-NetFirewallRule -Name 'PilotHub-TCP-Port' -DisplayName ('Pilot Hub TCP ' + $p) -Enabled True -Direction Inbound -Protocol TCP -LocalPort $p -Action Allow -Profile Any | Out-Null;" ^
  "  New-NetFirewallRule -Name 'PilotHub-UDP-Port' -DisplayName ('Pilot Hub UDP ' + $p + ' (AutoDiscovery)') -Enabled True -Direction Inbound -Protocol UDP -LocalPort $p -Action Allow -Profile Any | Out-Null;" ^
  "  Write-Output ('防火墙已放行：TCP ' + $p + '（终端同步/浏览器访问）和 UDP ' + $p + '（自动发现），适用所有网络配置文件。')" ^
  "} catch { Write-Output ('配置防火墙失败：' + $_.Exception.Message); exit 1 }"
if errorlevel 1 (
  echo [错误] 防火墙规则写入失败。
) else (
  echo 完成。其他终端电脑现在可以访问本机的 Hub 服务了。
)
pause
