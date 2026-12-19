@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
if "%EMBED_MODEL_DIR%"=="" (
    echo [错误] 先设置 bge-m3 模型目录，例如：
    echo    set EMBED_MODEL_DIR=D:\models\bge-m3
    pause
    exit /b 1
)
if "%PYTHON%"=="" set "PYTHON=python"
if "%PORT%"=="" set "PORT=8895"
if "%DEVICE%"=="" set "DEVICE=cuda:0"
if "%MODEL_NAME%"=="" set "MODEL_NAME=bge-m3"
if "%MAX_LEN%"=="" set "MAX_LEN=8192"
if "%MAX_BATCH%"=="" set "MAX_BATCH=16"
if "%MAX_BATCH_TOKENS%"=="" set "MAX_BATCH_TOKENS=8192"
set PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
"%PYTHON%" "%~dp0serve_embed.py" --model-dir "%EMBED_MODEL_DIR%" --model-name "%MODEL_NAME%" --host 127.0.0.1 --port %PORT% --device %DEVICE% --max-len %MAX_LEN% --max-batch %MAX_BATCH% --max-batch-tokens %MAX_BATCH_TOKENS%
pause
