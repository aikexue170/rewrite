@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set PYTHONUTF8=1
if "%GGUF%"=="" set "GGUF=%USERPROFILE%\models\rewrite4-flash-v18-Q4_K_M.gguf"
if "%PORT%"=="" set "PORT=8080"
if "%ALIAS%"=="" set "ALIAS=rewrite4-flash"
if "%CTX%"=="" set "CTX=16384"
if "%NGL%"=="" set "NGL=99"
if "%NCMOE%"=="" set "NCMOE=0"
if "%MOE_CACHE_MIB%"=="" set "MOE_CACHE_MIB=1536"
if "%MTP_TOKENS%"=="" (
    if not "%NCMOE%"=="0" (
        set "MTP_TOKENS=1"
    ) else (
        set "MTP_TOKENS=2"
    )
)
if "%LLAMA_SERVER%"=="" set "LLAMA_SERVER=llama-server"
if not exist "!GGUF!" (
    echo [错误] 找不到 GGUF 模型：!GGUF!
    echo 请先下载 beileng/rewrite4-flash-in-brpo-q4km，然后设置环境变量：
    echo    set GGUF=D:\models\rewrite4-flash-v18-Q4_K_M.gguf
    echo    ^(16G 显存加 set NCMOE=20；12G 显存加 set NCMOE=32；24G+ 留默认 0^)
    pause
    exit /b 1
)
set "MOE_ARGS="
if not "!NCMOE!"=="0" set "MOE_ARGS=-ncmoe !NCMOE! --moe-cache-mib !MOE_CACHE_MIB!"
set "MTP_ARGS="
if not "!MTP_TOKENS!"=="0" set "MTP_ARGS=--spec-type draft-mtp --spec-draft-n-max !MTP_TOKENS! --spec-draft-sampling probabilistic --spec-draft-p-min 0"
echo 启动改文模型（llama.cpp，Qwen4 PLE 自动卸载到内存）：!GGUF!
echo 端口 !PORT!，模型别名 !ALIAS!，CTX=!CTX!，NGL=!NGL!，NCMOE=!NCMOE!，MTP=!MTP_TOKENS!
"!LLAMA_SERVER!" -m "!GGUF!" --host 0.0.0.0 --port !PORT! -c !CTX! -ngl !NGL! -fa on -ot "per_layer_token_embd=CPU" --load-mode mmap --lazy-mode on --jinja --alias !ALIAS! !MOE_ARGS! !MTP_ARGS! %EXTRA_ARGS%
pause
