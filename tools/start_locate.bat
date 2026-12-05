@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
if "%LOCATE_MODEL_DIR%"=="" (
    echo [错误] 先设置 locate2 模型目录，例如：
    echo    set LOCATE_MODEL_DIR=D:\models\locate2-bf16
    pause
    exit /b 1
)
if "%PYTHON%"=="" set "PYTHON=python"
if "%PORT%"=="" set "PORT=8894"
rem 16G 显存下改文模型 + JEV 往往已接近上限，因此 locate 默认走 cpu；显存富裕可设 set DEVICE=cuda:0
if "%DEVICE%"=="" set "DEVICE=cpu"
if "%MAX_LEN%"=="" set "MAX_LEN=8000"
if "%BATCH%"=="" set "BATCH=4"
if "%WINDOW_MS%"=="" set "WINDOW_MS=30"
set "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True"
"%PYTHON%" "%~dp0serve_locate.py" --model-dir "%LOCATE_MODEL_DIR%" --host 0.0.0.0 --port %PORT% --device %DEVICE% --max-len %MAX_LEN% --batch %BATCH% --window-ms %WINDOW_MS%
pause
