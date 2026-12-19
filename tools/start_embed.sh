#!/bin/bash
# 起可选的 bge-m3 向量嵌入服务（约占 1.5 GB 显存；也可传 DEVICE=cpu 跑 CPU）。
# 用法：EMBED_MODEL_DIR=/path/to/bge-m3 PYTHON=python ./start_embed.sh
set -e
PYTHON="${PYTHON:-python3}"
EMBED_MODEL_DIR="${EMBED_MODEL_DIR:?请设置 EMBED_MODEL_DIR（BAAI/bge-m3 本地目录）}"
PORT="${PORT:-8895}"
DEVICE="${DEVICE:-cuda:0}"
MODEL_NAME="${MODEL_NAME:-bge-m3}"
MAX_LEN="${MAX_LEN:-8192}"
MAX_BATCH="${MAX_BATCH:-16}"
MAX_BATCH_TOKENS="${MAX_BATCH_TOKENS:-8192}"

export PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}"

"$PYTHON" "$(dirname "$0")/serve_embed.py" \
  --model-dir "$EMBED_MODEL_DIR" \
  --model-name "$MODEL_NAME" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --device "$DEVICE" \
  --max-len "$MAX_LEN" \
  --max-batch "$MAX_BATCH" \
  --max-batch-tokens "$MAX_BATCH_TOKENS"
