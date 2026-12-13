@echo off
chcp 65001 >nul
echo [提示] vLLM 官方不支持原生 Windows（需要 Linux 或 WSL2）。
echo 建议按显卡二选一：
echo   A. Windows 12G/16G/24G 显卡（如 RTX 5070/5080/4090）：直接用原生 llama.cpp + GGUF Q4_K_M，双击 tools\start_rewrite_llama.bat
echo   B. RTX 5090 (32G) / Blackwell 专业卡想跑 NVFP4：在 WSL2 中安装 vLLM ^>= 0.35，然后运行 tools/start_rewrite_vllm.sh
pause
