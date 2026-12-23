@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
if "%JEV_MODEL_DIR%"=="" (
    echo [错误] 先设置 JEVnovel 4 模型目录（下载自 https://huggingface.co/beileng/jev-novel-4-bf16），例如：
    echo    set JEV_MODEL_DIR=D:\models\jev-novel-4-bf16
    pause
    exit /b 1
)
if "%PYTHON%"=="" set "PYTHON=python"
if "%PORT%"=="" set "PORT=8885"
rem 默认走 cpu（0 显存，304 MB 权重，千字长文 ~0.1s/篇）；显存富裕可设 set DEVICE=cuda:0
if "%DEVICE%"=="" set "DEVICE=cpu"
if "%THREADS%"=="" set "THREADS=6"
if "%THRESHOLD%"=="" set "THRESHOLD=0.073"
"%PYTHON%" "%~dp0serve_jev.py" --model-dir "%JEV_MODEL_DIR%" --host 0.0.0.0 --port %PORT% --device %DEVICE% --threads %THREADS% --threshold %THRESHOLD%
pause
