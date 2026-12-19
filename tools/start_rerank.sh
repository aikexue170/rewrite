#!/bin/bash
# 起可选的 Qwen3-Reranker-4B 重排服务（约占 8 GB 显存，默认支持 32K 上下文全文重排）。
# 用法：RERANK_MODEL_DIR=/path/to/qwen3-reranker-4b PYTHON=python ./start_rerank.sh
set -e
PYTHON="${PYTHON:-python3}"
RERANK_MODEL_DIR="${RERANK_MODEL_DIR:?请设置 RERANK_MODEL_DIR（Qwen/Qwen3-Reranker-4B 本地目录）}"
PORT="${PORT:-8896}"
DEVICE="${DEVICE:-cuda:0}"
MODEL_NAME="${MODEL_NAME:-qwen3-reranker-4b}"
MAX_LEN="${MAX_LEN:-32768}"
MAX_BATCH="${MAX_BATCH:-4}"
MAX_BATCH_TOKENS="${MAX_BATCH_TOKENS:-4096}"

export PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}"

"$PYTHON" "$(dirname "$0")/serve_rerank.py" \
  --model-dir "$RERANK_MODEL_DIR" \
  --model-name "$MODEL_NAME" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --device "$DEVICE" \
  --max-len "$MAX_LEN" \
  --max-batch "$MAX_BATCH" \
  --max-batch-tokens "$MAX_BATCH_TOKENS"
