@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
title Doraemon Real-ESRGAN Batch Benchmark

for %%I in ("%~dp0..\..") do set "ROOT=%%~fI"
set "PY=C:\Users\34696\miniconda3\envs\upscale\python.exe"
set "FFMPEG=C:\to4k\Real-ESRGAN\ffmpeg.exe"
set "SCRIPT=%ROOT%\scripts\upscale_tool.py"
set "SOURCE=%~1"

if not defined SOURCE set /p "SOURCE=Paste or drag a story video here, then press Enter: "
setlocal EnableDelayedExpansion
set "SOURCE=!SOURCE:"=!"
if not defined SOURCE (
    echo [X] No input video selected.
    goto :fail
)
if not exist "!SOURCE!" (
    echo [X] Input not found: "!SOURCE!"
    goto :fail
)
if not exist "!PY!" goto :missing_tools
if not exist "!FFMPEG!" goto :missing_tools
if not exist "!SCRIPT!" goto :missing_tools

set "RUN_DIR=!ROOT!\logs\upscale_bench\run_!RANDOM!_!RANDOM!"
mkdir "!RUN_DIR!" || goto :fail
set "REPORT=!RUN_DIR!\benchmark_report.txt"
set "SAMPLE=!RUN_DIR!\sample.mp4"
>"!REPORT!" echo Source: "!SOURCE!"
>>"!REPORT!" echo Sample: first 10 seconds; batches: 1, 2, 4, 6, 8, 16; started !DATE! !TIME!

echo Creating a 10-second sample without re-encoding...
"!FFMPEG!" -hide_banner -loglevel error -nostdin -n -i "!SOURCE!" -t 10 -map 0:v:0 -map 0:a:0 -c copy "!SAMPLE!" 2>>"!REPORT!"
if errorlevel 1 (
    echo [X] Could not create a sample. Use a video with an audio track.
    type "!REPORT!"
    goto :fail
)

set "FAILED=0"
for %%N in (1 2 4 6 8 16) do call :benchmark %%N
echo.
type "!REPORT!"
echo.
if "!FAILED!"=="1" echo [WARNING] One or more runs failed. Check the report for details.
echo Send this report: "!REPORT!"
pause >nul
exit /b !FAILED!

:benchmark
set "BATCH=%~1"
set "OUT=!RUN_DIR!\batch_!BATCH!"
echo.
echo ===== Testing batch !BATCH! =====
call :timestamp
set "BEGIN=!TICKS!"
"!PY!" "!SCRIPT!" "!SAMPLE!" --output-dir "!OUT!" --batch-size !BATCH!
set "RC=!ERRORLEVEL!"
call :timestamp
set /a "ELAPSED=(TICKS-BEGIN+8640000)%%8640000, SEC=ELAPSED/100, FRAC=100+ELAPSED%%100"
>>"!REPORT!" echo.
>>"!REPORT!" echo ===== batch=!BATCH! exit=!RC! wall=!SEC!.!FRAC:~-2!s =====
if exist "!OUT!\run_log.txt" (
    findstr /L /C:"[GPU]" /C:"[VIDEO INFO]" /C:"[STAGE" /C:"[END]" /C:"[PROGRESS DONE]" /C:"[BATCH" /C:"[VERIFY]" /C:"[WARNING]" /C:"[ERROR]" "!OUT!\run_log.txt" >>"!REPORT!"
)
if not "!RC!"=="0" set "FAILED=1"
exit /b 0

:timestamp
set "CLOCK=!TIME: =0!"
set /a "TICKS=(1!CLOCK:~0,2!-100)*360000+(1!CLOCK:~3,2!-100)*6000+(1!CLOCK:~6,2!-100)*100+1!CLOCK:~9,2!-100"
exit /b 0

:missing_tools
echo [X] Check the Real-ESRGAN dependencies:
echo     Python: "!PY!"
echo     FFmpeg: "!FFMPEG!"
echo     Upscale script: "!SCRIPT!"

:fail
echo.
if defined REPORT echo Report: "!REPORT!"
pause >nul
exit /b 1
