@echo off
setlocal
title Julice Pi5
set "opts=-T -o ConnectTimeout=15 -o HostKeyAlias=julice-pi5.local -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o BatchMode=yes"
set "target=juara2026pi5@julice-pi5.local"
if not "%~1"=="" set "target=juara2026pi5@%~1"
:check
ssh.exe %opts% -i "%USERPROFILE%\.ssh\julice5_status" %target% status
if errorlevel 1 goto failed
if "%~2"=="once" exit /b 0
choice /c CERQS /m "Check again, Eject USB, Resume USB, Quit, Shut down"
if errorlevel 5 goto shutdown
if errorlevel 4 exit /b
if errorlevel 3 goto resume
if errorlevel 2 goto eject
goto check
:eject
ssh.exe %opts% -i "%USERPROFILE%\.ssh\julice5_status" %target% eject
if errorlevel 1 goto failed
pause
goto check
:resume
ssh.exe %opts% -i "%USERPROFILE%\.ssh\julice5_status" %target% resume
if errorlevel 1 goto failed
goto check
:shutdown
choice /c NY /m "Power down Julice Pi5?"
if not errorlevel 2 goto check
ssh.exe %opts% -i "%USERPROFILE%\.ssh\julice5_status" %target% shutdown
if errorlevel 1 goto failed
pause
exit /b
:failed
echo Could not confirm Pi5. Check that both are on the same Wi-Fi. Do not pull USB.
if not "%~2"=="once" pause
exit /b 1
