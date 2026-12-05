#!/bin/bash
# 起 locate2 0.8B 正文定位服务（可选；需要 torch + transformers，与 jev 共用同一环境即可）。
# 用法：LOCATE_MODEL_DIR=/path/to/locate2-bf16 PYTHON=python ./start_locate.sh
set -e
PYTHON="${PYTHON:-python3}"
LOCATE_MODEL_DIR="${LOCATE_MODEL_DIR:?请设置 LOCATE_MODEL_DIR（locate2 0.8B 模型目录）}"
PORT="${PORT:-8894}"
# 16G 显存下改文模型 + JEV 往往已接近上限，因此 locate 默认走 cpu；显存富裕可设 DEVICE=cuda:0
DEVICE="${DEVICE:-cpu}"
MAX_LEN="${MAX_LEN:-8000}"
BATCH="${BATCH:-4}"
WINDOW_MS="${WINDOW_MS:-30}"

PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}" \
"$PYTHON" "$(dirname "$0")/serve_locate.py" \
  --model-dir "$LOCATE_MODEL_DIR" \
  --host 0.0.0.0 \
  --port "$PORT" \
  --device "$DEVICE" \
  --max-len "$MAX_LEN" \
  --batch "$BATCH" \
  --window-ms "$WINDOW_MS"
