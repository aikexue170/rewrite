@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
if "%RERANK_MODEL_DIR%"=="" (
    echo [错误] 先设置 Qwen3-Reranker-4B 模型目录，例如：
    echo    set RERANK_MODEL_DIR=D:\models\qwen3-reranker-4b
    pause
    exit /b 1
)
if "%PYTHON%"=="" set "PYTHON=python"
if "%PORT%"=="" set "PORT=8896"
if "%DEVICE%"=="" set "DEVICE=cuda:0"
if "%MODEL_NAME%"=="" set "MODEL_NAME=qwen3-reranker-4b"
if "%MAX_LEN%"=="" set "MAX_LEN=32768"
if "%MAX_BATCH%"=="" set "MAX_BATCH=4"
if "%MAX_BATCH_TOKENS%"=="" set "MAX_BATCH_TOKENS=4096"
set PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
"%PYTHON%" "%~dp0serve_rerank.py" --model-dir "%RERANK_MODEL_DIR%" --model-name "%MODEL_NAME%" --host 127.0.0.1 --port %PORT% --device %DEVICE% --max-len %MAX_LEN% --max-batch %MAX_BATCH% --max-batch-tokens %MAX_BATCH_TOKENS%
pause
