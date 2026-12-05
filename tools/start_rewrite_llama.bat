@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set PYTHONUTF8=1
if "%GGUF%"=="" set "GGUF=%USERPROFILE%\models\rewrite4-medium-IQ4_XS.gguf"
if "%PORT%"=="" set "PORT=8080"
if "%ALIAS%"=="" set "ALIAS=rewrite4-medium"
if "%CTX%"=="" set "CTX=32768"
if "%NGL%"=="" set "NGL=99"
if "%LLAMA_SERVER%"=="" set "LLAMA_SERVER=llama-server"
if not exist "!GGUF!" (
    echo [错误] 找不到 GGUF 模型：!GGUF!
    echo 先下载改文 GGUF 模型，然后设置：
    echo    set GGUF=D:\models\rewrite4-medium-IQ4_XS.gguf
    pause
    exit /b 1
)
echo 启动改文模型（llama.cpp）：!GGUF!
echo 端口 !PORT!，模型别名 !ALIAS!，llama-server 需在 PATH 里（或改 LLAMA_SERVER）
"!LLAMA_SERVER!" -m "!GGUF!" --host 0.0.0.0 --port !PORT! -c !CTX! -ngl !NGL! --jinja --alias !ALIAS! %EXTRA_ARGS%
pause
