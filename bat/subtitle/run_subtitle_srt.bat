@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
title Anime Subtitle Extractor

rem ---------------------------------------------------------------------------
rem Extracts hard subtitles into an SRT file (stages 0-5: index, crop, detect,
rem group, OCR, SRT). Live progress on screen; the task's analysis.log is copied
rem to logs\ when the run ends.
rem
rem Usage:
rem   run_subtitle_srt.bat                                  ^(every *_ocr.mp4 in the materials folder, else demo.mp4^)
rem   run_subtitle_srt.bat "D:\Anime\ep01.mp4"              ^(auto <materials>\ep01_srt^)
rem   run_subtitle_srt.bat "D:\Anime\ep01.mp4" japan        ^(Japanese OCR^)
rem   run_subtitle_srt.bat "D:\Anime\ep01.mp4" japan  out\ep01
rem
rem Args: 1=input video, 2=OCR language ^(japan^|ch^|en^|korean, default ch^),
rem       3=output dir ^(must not exist, default <materials>\<name>_srt^).
rem
rem No argument: the videos are the OCR-sized copies of the current batch, i.e.
rem every *_ocr.mp4 inside the folder recorded in logs\.last_doraemon_materials
rem (the desktop doraemon materials folder); one task per file. When that folder
rem is recorded but holds no *_ocr.mp4, this falls back to demo.mp4.
rem
rem Layout for one video ^(all next to the video, i.e. the materials folder^):
rem   <name>_srt[N]\    task: result.srt, groups\, ocr\, analysis.log ^(N only when
rem                     the plain <name>_srt folder is already taken^)
rem   <name>_crops\     every cropped frame as PNG ^(the frame material to check^)
rem   <name>_cache.jsonl  per-frame OCR readings, reused by the next run
rem
rem Captions in this batch are blue glyphs inside a white outline, so detection is
rem driven by that colour pair ^(--color-check^) instead of by brightness, and the
rem episode-wide style filter is off ^(--no-style-filter^): a real line is never
rem dropped because its box happened to sit a few pixels elsewhere.
rem
rem Re-running: when the crops and the frame index of this video already exist,
rem the script skips decoding and cropping and reuses both, so a retry only
rem re-runs detect + group + OCR. The OCR cache removes the recognition work for
rem frames that were already read. A retry therefore takes a few minutes instead
rem of the ~25-30 min a 10 min episode needs on a normal PC from scratch.
rem
rem Self-provisioning: if uv, PyAV, OpenCV, PaddlePaddle or the CLI entry is
rem missing, this file installs it automatically and then runs. It does not pause
rem on success, so it can run unattended.
rem ---------------------------------------------------------------------------

call "%~dp0..\_bootstrap.bat"
if errorlevel 1 goto :fail

set "LANG=%~2"
if "%LANG%"=="" set "LANG=ch"

rem Default input/output root: the doraemon materials folder from the launcher marker.
set "MAT="
if exist "%REPO_ROOT%\logs\.last_doraemon_materials" (
    set /p MAT=<"%REPO_ROOT%\logs\.last_doraemon_materials"
)
if defined MAT if not exist "%MAT%\." set "MAT="

echo.
echo [1/4] Checking OCR dependencies ^(PyAV + OpenCV + paddlepaddle + paddleocr^)...
rem Module names differ from package names: PyAV imports as "av".
set "OCR_PROBE=import importlib.util as u,sys;sys.exit(0 if all(u.find_spec(m) for m in ('av','cv2','numpy','PIL','paddle','paddleocr')) else 1)"
"%PY%" -c "%OCR_PROBE%" >nul 2>&1
if not errorlevel 1 goto :ocr_gpu

rem -- Missing: install them here, so no manual step is ever needed. --
echo.
echo [*] OCR dependencies are missing - installing them now ^(first run only^).
echo     Needed: PyAV ^(av^) + OpenCV + numpy + Pillow + paddlepaddle + paddleocr.
echo     Several hundred MB are downloaded; needs internet and a few minutes.
echo     Keep this window open.
echo.
where uv >nul 2>&1
if errorlevel 1 if exist "%USERPROFILE%\.local\bin\uv.exe" set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>&1
if not errorlevel 1 goto :uv_ready
echo [*] uv is not installed - installing it now ^(first run only^).
powershell -NoProfile -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
if exist "%USERPROFILE%\.local\bin\uv.exe" set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>&1
if errorlevel 1 goto :ocr_no_uv
:uv_ready

rem Additive install: `uv pip install` only adds what is missing, it never prunes
rem the packages other flows installed (covers, jianying, ...).
set "OCRPKGS=av pillow numpy opencv-python-headless paddleocr"
"%PY%" -c "import importlib.util as u,sys;sys.exit(0 if u.find_spec('paddle') else 1)" >nul 2>&1
if not errorlevel 1 goto :ocr_pkgs_ready

rem Paddle itself is missing. The bundled GPU wheel wins, because installing
rem plain `paddlepaddle` would replace a working GPU build with the CPU one.
set "GPU_WHL="
for %%W in ("%REPO_ROOT%\paddlepaddle_gpu-*.whl") do set "GPU_WHL=%%~fW"
if not exist "%GPU_WHL%" set "GPU_WHL="
if not defined GPU_WHL set "OCRPKGS=%OCRPKGS% paddlepaddle"
if defined GPU_WHL echo [*] uv pip install "%GPU_WHL%"
if defined GPU_WHL uv pip install --python "%PY%" "%GPU_WHL%"

:ocr_pkgs_ready
echo [*] uv pip install %OCRPKGS%
uv pip install --python "%PY%" %OCRPKGS%
set "OCR_RC=%ERRORLEVEL%"
echo.
if not "%OCR_RC%"=="0" goto :ocr_install_failed
"%PY%" -c "%OCR_PROBE%" >nul 2>&1
if errorlevel 1 goto :ocr_verify_failed

:ocr_ok
echo [OK] OCR dependencies installed.
echo.

rem -- GPU build check. `pip install paddlepaddle` gives the CPU wheel, which is
rem    ~4x slower, and it also silently replaces the GPU wheel from last time.
rem    With an NVIDIA card plus a paddlepaddle_gpu-*.whl in the repo root, swap
rem    it in so OCR never drops back to CPU by accident. --
:ocr_gpu
set "GPU_WHL="
for %%W in ("%REPO_ROOT%\paddlepaddle_gpu-*.whl") do set "GPU_WHL=%%~fW"
if not exist "%GPU_WHL%" set "GPU_WHL="
"%PY%" -c "import paddle,sys;sys.exit(0 if paddle.device.is_compiled_with_cuda() else 1)" >nul 2>&1
if not errorlevel 1 goto :ocr_ready
if not defined GPU_WHL goto :ocr_cpu_build
where nvidia-smi >nul 2>&1
if errorlevel 1 goto :ocr_cpu_build

echo [*] CPU-only PaddlePaddle found - switching to the bundled GPU build.
echo     %GPU_WHL%
echo     Local wheel, no download; takes a few minutes.
echo.
uv pip uninstall --python "%PY%" paddlepaddle
uv pip install --python "%PY%" "%GPU_WHL%"
set "OCR_RC=%ERRORLEVEL%"
echo.
if not "%OCR_RC%"=="0" goto :ocr_cpu_build
"%PY%" -c "import paddle,sys;sys.exit(0 if paddle.device.is_compiled_with_cuda() else 1)" >nul 2>&1
if errorlevel 1 goto :ocr_cpu_build
echo [OK] GPU build active - OCR will use the graphics card.
echo.
goto :ocr_ready

:ocr_cpu_build
echo [i] PaddlePaddle is the CPU build - OCR works but is about 4x slower.
echo     No paddlepaddle_gpu-*.whl found in %REPO_ROOT%.
echo     Download one wheel once from https://www.paddlepaddle.org.cn/install/quick
echo     ^(paddlepaddle_gpu-^<ver^>-cp312-cp312-win_amd64.whl^), drop it in the repo
echo     root, and this file installs it automatically on the next run.
echo.

:ocr_ready
set "EXE=%REPO_ROOT%\.venv\Scripts\anime-subtitle-extractor.exe"
if not exist "%EXE%" (
    echo.
    echo [*] CLI entry missing - installing the project entry points now.
    uv pip install --python "%PY%" -e "%REPO_ROOT%"
    if not exist "%EXE%" (
        echo.
        echo [X] CLI entry still missing: %EXE%
        echo     Run: uv sync --extra subtitle-extractor --extra subtitle-ocr
        goto :fail
    )
    echo [OK] CLI entry installed.
)

rem -- Explicit video on the command line: one task, same as before. --
if not "%~1"=="" (
    call :one "%~1" "%~3"
    goto :summary
)

rem -- No argument: the OCR-sized copies of the current materials batch. --
set "TASKS=0"
if not defined MAT goto :no_materials_copy
if not exist "%MAT%\." goto :no_materials_copy
for %%F in ("%MAT%\*_ocr.mp4") do if exist "%%~fF" (
    call :one "%%~fF"
    set /a TASKS+=1
)
if not "%TASKS%"=="0" (
    echo.
    echo Found %TASKS% OCR-sized video^(s^) in %MAT%
    goto :summary
)

:no_materials_copy
rem No OCR-sized copy anywhere: keep the old demo.mp4 default.
call :one "demo.mp4"
goto :summary

rem ---------------------------------------------------------------------------
rem :one  <input video> [<explicit output dir>]
rem
rem One extraction task. Everything for one video sits in the materials folder:
rem   <stem>_crops           every cropped frame, kept for checking and reruns
rem   <stem>_ocr_cache.jsonl OCR readings, so a rerun skips recognition
rem   <stem>_srt             the task (result.srt, groups, ocr, analysis.log)
rem
rem When the crops and the frame index already exist the run reuses them, so a
rem retry only re-runs detect + group + OCR. Each run still writes to a new
rem <stem>_srt[N] folder: no earlier result is ever overwritten.
rem ---------------------------------------------------------------------------
:one
set "INPUT=%~1"
set "EXPLICIT_OUT=%~2"
set "SUBT_TASK="
set "SUBT_CROPS="
set "SUBT_CACHE="
set "SUBT_REUSE="
set "SUBT_MODE="
if not exist "%INPUT%" (
    echo.
    echo [X] Input video not found: %INPUT%
    set /a FAILED+=1
    exit /b 1
)
for %%I in ("%INPUT%") do set "STEM=%%~nI"

rem -- Folder arithmetic lives in scripts\subtitle_task_paths.py, not in cmd:
rem    it numbers the task folder, finds the newest folder that can drive a
rem    crop-reuse run, and keeps crops + OCR cache beside the video batch.
if defined EXPLICIT_OUT goto :one_paths_explicit
"%PY%" "%REPO_ROOT%\scripts\subtitle_task_paths.py" --video "%INPUT%" --material "%MAT%" --output-root "%REPO_ROOT%\output" > "%TEMP%\subtitle_paths.txt" 2>nul
if errorlevel 1 (
    echo.
    echo [X] Could not resolve the task folders: scripts\subtitle_task_paths.py failed.
    set /a FAILED+=1
    exit /b 1
)
for /f "usebackq tokens=1,* delims==" %%A in ("%TEMP%\subtitle_paths.txt") do set "SUBT_%%A=%%B"
if not defined SUBT_TASK (
    echo.
    echo [X] Could not resolve the task folders: scripts\subtitle_task_paths.py printed no TASK.
    set /a FAILED+=1
    exit /b 1
)
goto :one_paths_done

:one_paths_explicit
set "SUBT_TASK=%EXPLICIT_OUT%"
set "SUBT_CROPS=%EXPLICIT_OUT%_crops"
set "SUBT_CACHE=%EXPLICIT_OUT%_cache.jsonl"
set "SUBT_REUSE="
set "SUBT_MODE=full"
if exist "%SUBT_TASK%" (
    echo.
    echo [X] Output already exists: %SUBT_TASK%
    echo     The tool never overwrites a task. Use a new folder, for example:
    echo         %~nx0 "%INPUT%" %LANG% "%EXPLICIT_OUT%2"
    set /a FAILED+=1
    exit /b 1
)

:one_paths_done
if "%SUBT_MODE%"=="reuse" (
    set "MODE=Reuse crops (%SUBT_CROPS%): detect + group + OCR only"
) else (
    set "MODE=Full run: decode + crop + detect + group + OCR"
)

if not exist "%REPO_ROOT%\logs" mkdir "%REPO_ROOT%\logs"
set "N=0"
set "LOG=%REPO_ROOT%\logs\subtitle_%STEM%.log"
:one_picklog
if not exist "%LOG%" goto :one_log_ready
set /a N+=1
set "LOG=%REPO_ROOT%\logs\subtitle_%STEM%_%N%.log"
goto :one_picklog
:one_log_ready

echo.
echo [2/4] Task configuration
echo       input      : %INPUT%
echo       output     : %SUBT_TASK%
echo       crops      : %SUBT_CROPS%
echo       ocr cache  : %SUBT_CACHE%
echo       OCR lang   : %LANG%
echo       log copy   : %LOG%
echo       mode       : %MODE%
echo.

echo [3/4] Running stages 0-5.
echo       One live progress line: frames / total, elapsed, percent.
echo       Do not close this window.
echo.

if defined SUBT_REUSE (
    "%EXE%" --from-crops "%SUBT_REUSE%" --crops-dir "%SUBT_CROPS%" --output "%SUBT_TASK%" --ocr-language "%LANG%" --color-check --no-style-filter --ocr-cache "%SUBT_CACHE%"
) else (
    "%EXE%" --input "%INPUT%" --output "%SUBT_TASK%" --crops-dir "%SUBT_CROPS%" --no-save-frames --ocr-language "%LANG%" --crop-variants none --color-check --no-style-filter --ocr-cache "%SUBT_CACHE%"
)
set "RC=%ERRORLEVEL%"

if exist "%SUBT_TASK%\analysis.log" (
    copy /y "%SUBT_TASK%\analysis.log" "%LOG%" >nul
) else (
    echo [i] analysis.log was not created - the task stopped before decoding.
)

if not "%RC%"=="0" (
    echo.
    echo [X] Extraction failed ^(exit code %RC%^).
    if exist "%SUBT_TASK%\task_status.json" (
        echo     task_status.json:
        type "%SUBT_TASK%\task_status.json"
    )
    echo     Full log: %SUBT_TASK%\analysis.log
    set /a FAILED+=1
    exit /b %RC%
)

echo.
echo [4/4] Reading the result summary...
"%PY%" "%REPO_ROOT%\scripts\subtitle_srt_report.py" "%SUBT_TASK%"
if errorlevel 1 goto :one_failed

echo.
echo Done. SRT: %SUBT_TASK%\result.srt
echo Frames: %SUBT_CROPS%
echo Log copy: %LOG%
echo Audit: open groups\groups.json ^(in_srt + OCR readings per group^).
exit /b 0

:one_failed
set /a FAILED+=1
exit /b 1

:summary
if not defined FAILED set "FAILED=0"
if not "%FAILED%"=="0" goto :fail_rc
echo.
exit /b 0

:fail_rc
echo.
echo [X] %FAILED% task^(s^) failed. See the messages above.
echo.
pause
exit /b 1

:ocr_no_uv
echo [X] uv could not be installed automatically.
echo     Install it once ^(no admin rights needed^), then re-run this file:
echo.
echo         powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 ^| iex"
echo.
goto :fail

:ocr_install_failed
echo [X] Installing the OCR dependencies failed ^(exit code %OCR_RC%^).
echo     Check the network, then run it by hand and re-run this file:
echo         uv pip install --python "%PY%" av paddlepaddle paddleocr
echo.
goto :fail

:ocr_verify_failed
echo [X] Installation finished, but one of av / paddle / paddleocr still cannot be imported.
echo     Run this to see the real error:
echo         "%PY%" -c "import av, paddle, paddleocr"
echo     If it is a version conflict, sync the repo extras by hand ^(this can
echo     drop packages that other flows installed^):
echo         uv sync --extra covers --extra subtitle-extractor --extra subtitle-ocr
echo.
goto :fail

:fail
echo.
pause
exit /b 1
