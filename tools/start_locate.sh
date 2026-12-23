#!/bin/bash
# 起 locate3 正文定位服务（可选；ModernBERT-base + Line-CRF，需要 torch + transformers >= 4.48 + safetensors）。
# 权重下载：https://huggingface.co/beileng/locate3-bf16
# 用法：LOCATE_MODEL_DIR=/path/to/locate3-bf16 PYTHON=python ./start_locate.sh
set -e
PYTHON="${PYTHON:-python3}"
LOCATE_MODEL_DIR="${LOCATE_MODEL_DIR:?请设置 LOCATE_MODEL_DIR（beileng/locate3-bf16 模型目录）}"
PORT="${PORT:-8894}"
# 默认走 cpu（0 显存，瘦身版权重 368 MB，Zen4/Zen5 AVX512_BF16 约 0.4s/篇）；显存富裕可设 DEVICE=cuda:0（约 0.8 GiB，~15-25ms/篇）
DEVICE="${DEVICE:-cpu}"
THREADS="${THREADS:-6}"

PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}" \
"$PYTHON" "$(dirname "$0")/serve_locate.py" \
  --model-dir "$LOCATE_MODEL_DIR" \
  --host 0.0.0.0 \
  --port "$PORT" \
  --device "$DEVICE" \
  --threads "$THREADS"
