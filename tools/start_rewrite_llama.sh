#!/bin/bash
# 用 llama.cpp 的 llama-server 起改文模型 rewrite4-flash（Qwen4-35B-A3B，需 2026-12 最新版 llama.cpp）。
#
# 核心机制：
#   Qwen4-35B-A3B 的 Q4_K_M GGUF（31.21 GiB）里，有 10.73 GiB 是 per_layer_token_embd（PLE 查表），
#   通过 -ot "per_layer_token_embd=CPU" 卸载到内存后几乎零算力损耗，且必须保持 -ngl 99 把 2.3 GiB
#   稠密骨架与原生 MTP 头（blk.40.nextn）全部钉在显存里！
#
# 按显存参考用法：
#   - 24G+ 显存（3090/4090/5090，全 MoE 进显存，~160-320 tok/s）：
#       GGUF=/path/to/rewrite4-flash-v18-Q4_K_M.gguf ./tools/start_rewrite_llama.sh
#   - 16G 显存（5070 Ti/5080/9070 XT，~75-125 tok/s）：
#       GGUF=/path/to/rewrite4-flash-v18-Q4_K_M.gguf NCMOE=20 ./tools/start_rewrite_llama.sh
#   - 12G 显存 + 32G 内存（5070/4070，~55-95 tok/s）：
#       GGUF=/path/to/rewrite4-flash-v18-Q4_K_M.gguf NCMOE=32 ./tools/start_rewrite_llama.sh
#
# 可选环境变量：PORT(8080)、ALIAS(rewrite4-flash)、CTX(16384)、NGL(99)、
#              NCMOE(0)、MOE_CACHE_MIB(1536)、MTP_TOKENS(2，设 0 关闭)、EXTRA_ARGS
# 注意：请勿通过 EXTRA_ARGS 开启 KV Cache 量化（如 -ctk/-ctv q8_0/q4_0），实测会导致 MTP 接受率暴跌！
set -e
GGUF="${GGUF:-$HOME/models/rewrite4-flash-v18-Q4_K_M.gguf}"
PORT="${PORT:-8080}"
ALIAS="${ALIAS:-rewrite4-flash}"
CTX="${CTX:-16384}"
NGL="${NGL:-99}"
NCMOE="${NCMOE:-0}"
MOE_CACHE_MIB="${MOE_CACHE_MIB:-1536}"
MTP_TOKENS="${MTP_TOKENS:-}"
if [ -z "$MTP_TOKENS" ]; then
  if [ "$NCMOE" != "0" ]; then
    MTP_TOKENS="1"
  else
    MTP_TOKENS="2"
  fi
fi
LLAMA_SERVER="${LLAMA_SERVER:-llama-server}"

ARGS=(
  -m "$GGUF"
  --host 0.0.0.0
  --port "$PORT"
  -c "$CTX"
  -ngl "$NGL"
  -fa on
  -ot "per_layer_token_embd=CPU"
  --load-mode mmap
  --lazy-mode on
  --jinja
  --alias "$ALIAS"
)

if [ "$NCMOE" != "0" ]; then
  ARGS+=(-ncmoe "$NCMOE" --moe-cache-mib "$MOE_CACHE_MIB")
fi

if [ "$MTP_TOKENS" != "0" ]; then
  ARGS+=(--spec-type draft-mtp --spec-draft-n-max "$MTP_TOKENS" --spec-draft-sampling probabilistic --spec-draft-p-min 0)
fi

# shellcheck disable=SC2086
"$LLAMA_SERVER" "${ARGS[@]}" ${EXTRA_ARGS:-}
