@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
if "%LOCATE_MODEL_DIR%"=="" (
    echo [错误] 先设置 locate3 模型目录（下载自 https://huggingface.co/beileng/locate3-bf16），例如：
    echo    set LOCATE_MODEL_DIR=D:\models\locate3-bf16
    pause
    exit /b 1
)
if "%PYTHON%"=="" set "PYTHON=python"
if "%PORT%"=="" set "PORT=8894"
rem 默认走 cpu（0 显存，瘦身版权重 368 MB）；显存富裕可设 set DEVICE=cuda:0（约 0.8 GiB，~15-25ms/篇）
if "%DEVICE%"=="" set "DEVICE=cpu"
if "%THREADS%"=="" set "THREADS=6"
set "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True"
"%PYTHON%" "%~dp0serve_locate.py" --model-dir "%LOCATE_MODEL_DIR%" --host 0.0.0.0 --port %PORT% --device %DEVICE% --threads %THREADS%
pause
