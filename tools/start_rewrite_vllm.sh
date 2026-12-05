#!/bin/bash
# 用 vLLM 起改文模型（NVIDIA 卡）。需要 vLLM >= 0.28（支持 Qwen3.5 的 MTP 投机解码）。
# 用法：MODEL_DIR=/path/to/rewrite3-shorter-4B-BF16 PORT=8080 ./start_rewrite_vllm.sh
# 可选环境变量：SERVED_NAME、MAX_MODEL_LEN（默认 32768）、GPU_UTIL（默认 0.85）、MTP_TOKENS（默认 2，设 0 关闭）
set -e
MODEL_DIR="${MODEL_DIR:-$HOME/models/rewrite3-shorter-4B-BF16}"
PORT="${PORT:-8080}"
SERVED_NAME="${SERVED_NAME:-rewrite3-shorter-4B}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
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
