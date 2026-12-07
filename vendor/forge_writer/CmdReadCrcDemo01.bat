@ECHO OFF
del "Result.log"
FU68xxKeilWriter.exe -F0 -open"E:\Release Tool\KeilWriter\FTMcuKeilWriter V1.0.2\usercode\foc_youyanji.bin" -act2 -auto -exit -ReadCrc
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
ECHO Parameter 1 is illegal.>Result.log
goto END

:ERROR2
ECHO Bin file does not exist.>Result.log
goto END

:ERROR3
ECHO Bin file does not match chip type.>Result.log
goto END

:ERROR4
ECHO Parameter 3 is illegal.>Result.log
goto END

:ERROR5
ECHO No device.>Result.log
goto END

:ERROR6
ECHO Execute step 1 fail.>Result.log
goto END

:ERROR7
ECHO Execute step 2 fail.>Result.log
goto END

:ERROR8
ECHO Execute step 3 fail.>Result.log
goto END

:ERROR9
ECHO Execute step 4 fail.>Result.log
goto END

:ERROR10
ECHO Execute step 5 fail.>Result.log
goto END

:CRC
ECHO act success. Read:%errorlevel%.>Result.log
goto END

:CLOSE
ECHO App close.>Result.log
goto END

:PASS
ECHO Execute:PASS.>Result.log

:END