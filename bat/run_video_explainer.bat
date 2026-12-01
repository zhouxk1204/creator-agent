@echo off
setlocal DisableDelayedExpansion
pushd .
call "%~dp0_bootstrap.bat"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto :finish

echo [*] Starting video explainer. With no arguments it reads input\video.mp4 and input\subtitle.srt.
"%PY%" -m creator_agent.video_explainer.cli %*
set "RC=%ERRORLEVEL%"

:finish
popd
echo.
if "%RC%"=="0" (
    echo Done. See the output path above.
) else (
    echo Failed ^(exit code %RC%^). See the message above.
)
echo Press any key to close.
pause >nul
exit /b %RC%
