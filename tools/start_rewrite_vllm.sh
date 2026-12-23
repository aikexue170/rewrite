#!/bin/bash
# 用 vLLM 起改文模型 rewrite4-flash（NVIDIA 卡，需 vLLM >= 0.35 以原生支持 Qwen4 架构与 MTP）。
#
# 用法：
#   - 48G+ 显存跑 NVFP4（Blackwell RTX 50/PRO 系列）：
#       MODEL_DIR=/path/to/rewrite4-flash-in-brpo-nvfp4 PORT=8080 ./tools/start_rewrite_vllm.sh
#   - 32G 显存（RTX 5090）跑 NVFP4（卸载 20.5G PLE 表到内存）：
#       MODEL_DIR=/path/to/rewrite4-flash-in-brpo-nvfp4 EXTRA_ARGS="--cpu-offload-gb 22 --cpu-offload-params ple" ./tools/start_rewrite_vllm.sh
#
# 可选环境变量：SERVED_NAME(rewrite4-flash)、MAX_MODEL_LEN(16384)、GPU_UTIL(0.85)、MTP_TOKENS(2，设 0 关闭)
set -e
MODEL_DIR="${MODEL_DIR:-$HOME/models/rewrite4-flash-in-brpo-nvfp4}"
PORT="${PORT:-8080}"
SERVED_NAME="${SERVED_NAME:-rewrite4-flash}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-16384}"
GPU_UTIL="${GPU_UTIL:-0.85}"
MTP_TOKENS="${MTP_TOKENS:-2}"

ARGS=(
  serve "$MODEL_DIR"
  --served-model-name "$SERVED_NAME"
  --max-model-len "$MAX_MODEL_LEN"
  --gpu-memory-utilization "$GPU_UTIL"
  --host 0.0.0.0
  --port "$PORT"
)

if [ "$MTP_TOKENS" != "0" ]; then
  ARGS+=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":${MTP_TOKENS}}")
fi

# shellcheck disable=SC2086
vllm "${ARGS[@]}" ${EXTRA_ARGS:-}
