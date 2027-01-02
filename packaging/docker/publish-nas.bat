@echo off
rem Pilot testsystem Hub - NAS one-click publish wrapper for cmd / PowerShell.
rem Runs packaging\docker\publish-nas.sh with Git Bash (the script needs bash, tar, ssh, scp).
rem Usage examples:
rem   packaging\docker\publish-nas.bat
rem   packaging\docker\publish-nas.bat --target all
rem   packaging\docker\publish-nas.bat --status
rem   packaging\docker\publish-nas.bat --rollback
rem   packaging\docker\publish-nas.bat --dry-run
setlocal
set "SCRIPT=%~dp0publish-nas.sh"
if not exist "%SCRIPT%" (
  echo Cannot find "%SCRIPT%".
  exit /b 1
)
set "BASH_EXE="
for %%G in ("%ProgramFiles%\Git\bin\bash.exe" "%ProgramFiles(x86)%\Git\bin\bash.exe" "D:\Git\bin\bash.exe" "C:\Git\bin\bash.exe" "%LocalAppData%\Programs\Git\bin\bash.exe") do (
  if not defined BASH_EXE if exist %%G set "BASH_EXE=%%~G"
)
if not defined BASH_EXE (
  for /f "delims=" %%B in ('where bash 2^>nul') do (
    if not defined BASH_EXE echo %%B | find /i "\System32\" >nul || set "BASH_EXE=%%B"
  )
)
if not defined BASH_EXE (
  echo Git Bash was not found. Install Git for Windows, or run publish-nas.sh from a bash shell.
  exit /b 1
)
"%BASH_EXE%" "%SCRIPT%" %*
exit /b
