#!/bin/bash
# 用 llama.cpp 的 llama-server 起改文模型（NVIDIA / AMD / CPU 都行）。
# 用法：GGUF=/path/to/rewrite4-medium-IQ4_XS.gguf PORT=8080 ./start_rewrite_llama.sh
# 可选环境变量：ALIAS（默认 rewrite4-medium）、CTX（默认 32768）、NGL（默认 99）
# 想开 MTP 投机解码可传：EXTRA_ARGS="--spec-type draft-mtp --spec-draft-n-max 2"
set -e
GGUF="${GGUF:-$HOME/models/rewrite4-medium-IQ4_XS.gguf}"
PORT="${PORT:-8080}"
ALIAS="${ALIAS:-rewrite4-medium}"
CTX="${CTX:-32768}"
NGL="${NGL:-99}"
LLAMA_SERVER="${LLAMA_SERVER:-llama-server}"

# shellcheck disable=SC2086
"$LLAMA_SERVER" \
  -m "$GGUF" \
  --host 0.0.0.0 \
  --port "$PORT" \
  -c "$CTX" \
  -ngl "$NGL" \
  --jinja \
  --alias "$ALIAS" \
  ${EXTRA_ARGS:-}
