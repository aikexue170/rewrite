#!/bin/bash
# 起 JEVnovel 4 整篇单次打分服务（ModernBERT 304 MB BF16，默认纯 CPU 零显存；向下兼容 JEVnovel 3）。
# 权重下载：https://huggingface.co/beileng/jev-novel-4-bf16
# 用法：JEV_MODEL_DIR=/path/to/jev-novel-4-bf16 PYTHON=python ./start_jev.sh
set -e
PYTHON="${PYTHON:-python3}"
JEV_MODEL_DIR="${JEV_MODEL_DIR:?请设置 JEV_MODEL_DIR（beileng/jev-novel-4-bf16 模型目录，含 infer.py）}"
PORT="${PORT:-8885}"
# 默认走 cpu（0 显存，内存约 467 MB，千字长文中位 ~0.1s/篇）；显存富裕可设 DEVICE=cuda:0（约 0.6 GiB，~15ms/篇）
DEVICE="${DEVICE:-cpu}"
THREADS="${THREADS:-6}"
THRESHOLD="${THRESHOLD:-0.073}"

"$PYTHON" "$(dirname "$0")/serve_jev.py" \
  --model-dir "$JEV_MODEL_DIR" \
  --host 0.0.0.0 \
  --port "$PORT" \
  --device "$DEVICE" \
  --threads "$THREADS" \
  --threshold "$THRESHOLD"
