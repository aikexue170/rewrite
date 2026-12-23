---
name: shubing-router
description: 薯饼路由器（rewrite router）— 把 SillyTavern / OpenAI 兼容请求转给云端模型，再用本地 rewrite4-flash（Qwen4-35B-A3B）改文模型重写正文，并把云端原生思维链 + 改文思维链一起返回。Use this skill when the user wants to deploy, configure, run, or troubleshoot this repository (rewrite4-flash, Qwen4 PLE offload, jevnovel scoring, SillyTavern 改文, de-AIGC proxy, llama.cpp/vLLM 本地服务启动).
---

# 薯饼路由器 · 部署与调优说明书（给 AI Agent）

## 目标

把本仓库跑起来，形成这条链路并验证通过：

```
客户端(酒馆/curl) → 路由:8011 → 云端模型(OpenAI 兼容)
                                  ├─ 正文切分: 默认内置正则 + preset_specs (可选 locate:8894)
                                  ├─ jevnovel 打分:8885
                                  └─ rewrite4-flash 改文:8080 (llama.cpp 或 vLLM)
```

完成后给用户以下地址：
- 网页改写台（支持温度档位、高级自定义提示词、防抢滚轮）：`http://127.0.0.1:8011/`
- 设置与 API 页：`http://127.0.0.1:8011/keys`
- 酒馆 / OpenAI 客户端：`http://127.0.0.1:8011/v1`（API Key 随便填）

---

## 前置检查（严禁跳过）

```bash
python3 --version            # 需要 >= 3.10
git --version
nvidia-smi || rocm-smi       # 检查显存大小（决定是否加 NCMOE）
free -h                      # 检查系统内存（推荐 >= 32GB）
df -h                        # Q4_K_M 需留 >= 35GB，NVFP4 需留 >= 50GB
llama-server --version || vllm --version
```

### ⚠️ 给 AI Agent 的硬性红线（部署前必读）

1. **必须升级推理引擎**：`rewrite4-flash` 基于 **Qwen4-35B-A3B**，**必须使用 2026-12 最新版 `llama.cpp` 或 `vLLM >= 0.35`**，旧版本无法识别 Qwen4 的 PLE/MTP 权重或会严重掉速。
2. **不要被 31 GiB 文件体积吓到**：`rewrite4-flash-v18-Q4_K_M.gguf` 总大小 31.21 GiB，其中 **10.73 GiB 是 `per_layer_token_embd`（PLE 查表，无矩阵乘法）**。通过 `-ot "per_layer_token_embd=CPU" --load-mode mmap --lazy-mode on` 卸载到系统内存几乎无算力损耗，剩下部分仅 ~20.5 GiB。
3. **绝对不要调低 `-ngl`**：稠密骨架（1.78 GiB）+ 原生 MTP 投机解码头 `blk.40.nextn`（0.52 GiB）合计仅 **2.30 GiB**，必须靠 `-ngl 99` 100% 钉在显存。显存不足时**只能用 `-ncmoe <N>` 卸载 MoE 路由专家**！调低 `-ngl` 会把 MTP 头踢到 CPU 导致吐字暴跌且 MTP 负提升。
4. **平台选型**：
   - **Windows 12G/16G/24G 显卡（含 RTX 5070/5080/4090）**：直接用**原生 Windows `llama.cpp` + `Q4_K_M GGUF`**，不要强行上 vLLM。
   - **Linux 或 Windows WSL2 + RTX 5090 (32G) / Blackwell 专业卡**：可用 `vLLM >= 0.35` 跑 `NVFP4`（32G 显存需加 `--cpu-offload-gb 22 --cpu-offload-params ple`）。
5. **`llama.cpp` 开启 MTP 必须加 `--spec-draft-sampling probabilistic --spec-draft-p-min 0`，且严禁开启 KV Cache 量化**：
   - `llama.cpp` 默认 `--spec-draft-sampling greedy`（只猜 argmax），与 `rewrite4-flash` 的 `temp=1.0, min_p=0.08` 随机采样严重冲突，会导致 MTP 负优化；
   - **严禁加 `-ctk` / `-ctv`（如 `q8_0` / `q4_0`）做 KV Cache 量化**，实测 KV 量化会导致 MTP 接受率暴跌，必须保持默认原始精度（`f16`）；
   - 在 `NCMOE > 0`（部分 MoE 卸载到内存）时，256 选 8 MoE 一次校验多 token 会放大 DDR 访存并集，此时应使用 `--spec-draft-n-max 1`（脚本已自动切换）或实测对比 `MTP_TOKENS=0`。
6. **严禁向用户宣称“10~20 tok/s 是正常的”**：请对照下表验收真实速度！

| 硬件档位 | `llama.cpp` 推荐参数（仓库脚本已内置 PLE + MTP=2） | 单并发正常 TPS |
|---|---|---|
| RTX 5090 (32G) | `NCMOE=0`（默认） | 220 ~ 320+ tok/s |
| RTX 4090 / 3090 (24G) | `NCMOE=0`（默认） | 160 ~ 240 tok/s |
| RTX 5080 / 5070 Ti / 9070 XT (16G) | `NCMOE=20`（自动加 `--moe-cache-mib 1536`） | 75 ~ 125 tok/s |
| RTX 5070 / 4070 (12G) + 32G DDR5 | `NCMOE=32`（JEV 建议放 CPU：`DEVICE=cpu`） | 55 ~ 95 tok/s |

*(注：官方服务器 RTX PRO 5000 72G 跑全量 57GB FP8 + MTP=2 单并发实测 170~253 tok/s、峰值 338.9 tok/s；4-bit 带宽减半，消费级卡表现应与上表吻合。)*

---

## 步骤 1：装路由

```bash
git clone https://github.com/aikexue170/rewrite.git
cd rewrite
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.json config.json
```

Windows 直接运行 `setup_windows.bat`。

---

## 步骤 2：下载模型

```bash
pip install -U huggingface_hub

# 改文模型（通用推荐 Q4_K_M GGUF）：
hf download beileng/rewrite4-flash-in-brpo-q4km --local-dir models/rewrite4-flash-q4km
# 或 NVIDIA Blackwell + Linux/WSL2 vLLM 路线：
# hf download beileng/rewrite4-flash-in-brpo-nvfp4 --local-dir models/rewrite4-flash-nvfp4

# 打分模型（目录里必须有 infer.py，serve_jev.py 靠它加载）：
hf download beileng/jev-novel-4-bf16 --local-dir models/jev-novel-4-bf16
```

jev 服务需要单独的 torch 环境：

```bash
pip install torch --index-url https://download.pytorch.org/whl/cu124   # NVIDIA；AMD 用 rocm 源
pip install -r tools/requirements-jev.txt
```

---

## 步骤 3：核对 config.json

`config.example.json` 已经预填好 `rewrite4-flash` 的三档温度预设（`低温 0.88` / `中温 1.00` / `高温 1.08`，`min_p=0.08/0.07`，`top_p=1.0`，`top_k=-1`，`repetition_penalty=1.0`，`max_tokens=10240`，`skip_special_tokens=false`）。

需要向用户收集并填入 `config.json`（或通过 `http://127.0.0.1:8011/keys` 保存到 `config.local.json`）：
- `cloud.base_url`（默认 `https://api.deepseek.com/v1`）
- `cloud.api_key`（**切勿提交到仓库**）

---

## 步骤 4：拉起服务

```bash
# 1) 改文模型（按显存选 NCMOE：24G+ 不传 / 16G 传 NCMOE=20 / 12G 传 NCMOE=32）
GGUF=./models/rewrite4-flash-q4km/rewrite4-flash-v18-Q4_K_M.gguf PORT=8080 tools/start_rewrite_llama.sh
# 或 vLLM：
# MODEL_DIR=./models/rewrite4-flash-nvfp4 PORT=8080 tools/start_rewrite_vllm.sh

# 2) jevnovel 打分（12G 显存建议加 DEVICE=cpu）
JEV_MODEL_DIR=./models/jev-novel-4-bf16 PORT=8885 tools/start_jev.sh

# 3) 路由器本体
.venv/bin/python main.py
```

Windows 对应：`tools\start_rewrite_llama.bat`、`tools\start_jev.bat`、`start_router.bat`。

---

## 步骤 5：端到端验证

```bash
# 1. 健康检查与状态
curl -s http://127.0.0.1:8011/health
curl -s http://127.0.0.1:8011/api/admin/status

# 2. 确认三档温度组合模型已暴露
curl -s http://127.0.0.1:8011/v1/models
curl -s http://127.0.0.1:8011/core/v1/models

# 3. 网页直改验证（不依赖云端 Key）
curl -N -X POST http://127.0.0.1:8011/api/rewrite \
  -H 'Content-Type: application/json' \
  -d '{"model":"rewrite4-flash/中温","text":"雨丝斜斜地落下，像一层薄薄的纱，将整座城市笼罩在一片朦胧之中。空气中弥漫着潮湿的气息，仿佛连时间都在这一刻放慢了脚步。"}'
```

验收通过标准：
1. `/api/admin/status` 中 `rewrite_models` 包含 `rewrite4-flash/中温`、`低温`、`高温`，且 `jev.ok` 为 `true`。
2. `/api/rewrite` 能流式返回 `reasoning` 与 `content`，且实际生成速度符合硬件对应 TPS 预期。

---

## 排错表

| 症状 | 原因 | 处理 |
|---|---|---|
| 吐字只有 10~20 tok/s 或 MTP 负优化 | 调低 `-ngl` / 共享显存溢出 / 未加 `probabilistic` / 开启了 KV 量化 / `NCMOE>0` 时 `n-max` 过大 | 升级 2026-12 最新 `llama.cpp`；保持 `-ngl 99` + `-ot "per_layer_token_embd=CPU"`；开 MTP 必加 `--spec-draft-sampling probabilistic --spec-draft-p-min 0`；**不要开 `-ctk`/`-ctv` KV 量化（保持原始精度）**；`NCMOE > 0` 时用 `MTP_TOKENS=1` 或对比 `MTP_TOKENS=0` |
| 云端 401/403 | `cloud.api_key` 错误 | 让用户重新填写或在 `/keys` 测试保存 |
| 改文 404 / model not found | 节点 `--alias` 与 `presets.*.upstream_model` 不一致 | 确认 llama-server/vLLM 启动参数为 `rewrite4-flash` |
| jev 全标 `【NA】` | jev 未起或地址不对 | 检查 `curl http://127.0.0.1:8885/health` |
| Windows 控制台乱码 | 编码 | 使用仓库自带 `.bat`（已含 `chcp 65001` 与 `PYTHONUTF8=1`） |
