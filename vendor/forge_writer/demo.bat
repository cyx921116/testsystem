@ECHO OFF
del "Result.log"
FTMcuForgeWriter.exe -q -F7 -open"usercode\FwCode_32K.bin" -act1 -auto -exit
ECHO task has finished, return value is %errorlevel% 
if errorlevel 16711780 goto CLOSE
if errorlevel 16711690 goto ERROR10
if errorlevel 16711689 goto ERROR9
if errorlevel 16711688 goto ERROR8
if errorlevel 16711687 goto ERROR7
if errorlevel 16711686 goto ERROR6
if errorlevel 16711685 goto ERROR5
if errorlevel 16711684 goto ERROR4
if errorlevel 16711683 goto ERROR3
if errorlevel 16711682 goto ERROR2
if errorlevel 16711681 goto ERROR1
if errorlevel 16711680 goto PASS
goto CRC


:ERROR1
ECHO Parameter 1 is illegal.
ECHO Parameter 1 is illegal.>Result.log
goto END

:ERROR2
ECHO Bin file does not exist.
ECHO Bin file does not exist.>Result.log
goto END

:ERROR3
ECHO Bin file does not match chip type.
ECHO Bin file does not match chip type.>Result.log
goto END

:ERROR4
ECHO Parameter 3 is illegal.
ECHO Parameter 3 is illegal.>Result.log
goto END

:ERROR5
ECHO No device.
ECHO No device.>Result.log
goto END

:ERROR6
ECHO Execute step 1 fail.
ECHO Execute step 1 fail.>Result.log
goto END

:ERROR7
ECHO Execute step 2 fail.
ECHO Execute step 2 fail.>Result.log
goto END

:ERROR8
ECHO Execute step 3 fail.
ECHO Execute step 3 fail.>Result.log
goto END

:ERROR9
ECHO Execute step 4 fail.
ECHO Execute step 4 fail.>Result.log
goto END

:ERROR10
ECHO Execute step 5 fail.
ECHO Execute step 5 fail.>Result.log
goto END

:CRC
ECHO act success. Read:%errorlevel%.
ECHO act success. Read:%errorlevel%.>Result.log
goto END

:CLOSE
ECHO App close...
ECHO App close.>Result.log
goto END

:PASS
ECHO Execute:PASS...
ECHO Execute:PASS.>Result.log
goto END

:END