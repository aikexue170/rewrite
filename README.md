# 薯饼路由器 🥞

> **让云端大模型写出来的小说 / 角色扮演，先过一遍本地「改文模型」，把 AI 味洗掉，再把正文交给酒馆。**
>
> 酒馆里能同时看到：云端模型的**原生思维链** + 改文模型的**改文思维链**。

[![GitHub stars](https://img.shields.io/github/stars/aikexue170/rewrite?style=flat-square)](https://github.com/aikexue170/rewrite/stargazers)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](TECHNICAL.md)
[![SillyTavern](https://img.shields.io/badge/SillyTavern-Chat%20Completion-orange?style=flat-square)](TECHNICAL.md)
[![Hugging Face](https://img.shields.io/badge/%F0%9F%A4%97-Hugging%20Face-yellow?style=flat-square)](https://huggingface.co/beileng)

---

## 这是什么

SillyTavern（或任何 OpenAI 兼容客户端）连上它，请求会被这样处理：

```
SillyTavern ──▶ 薯饼路由器 ──▶ 云端模型（DeepSeek / Kimi / GLM / OpenRouter…）
                    │              │ 原生思维链 → 实时显示
                    │              │ 正文 → 扣下，不显示
                    │
                    ├──▶ 正文切分：默认正则预设适配（可选 locate2 0.8B 模型定位）
                    ├──▶ jevnovel 0.8B  逐句打分，拼成「原句【0.23】」
                    └──▶ rewrite4-flash 改文模型  整篇改文 + 改文思维链

最终回到酒馆：云端原生思维链 → 〔rewrite4思维链〕 → 改文思维链 → 改写后的正文
```

一句话：**云端负责写，本地改文模型负责把「不像人写的」改掉，你在酒馆里只用看最终正文。**

---

## 核心特性（与公益站功能同步的单机全功能版）

- **三套 OpenAI 兼容免鉴权入口**：
  - `/v1`：**酒馆托管**（云端写作 + 正文切分 + JEV 打分 + 本地改文）。`/v1/models` 暴露 `云端模型/rewrite4-flash/中温`、`低温`、`高温` 组合名，同时继续兼容直接填裸云端模型名（自动走默认中温）。
  - `/core/v1`：**原文改写**（只发纯正文，本机自动做 JEV 打分并拼接 `INSTRUCTION.txt`，支持指定 `rewrite4-flash/低温|中温|高温`）。
  - `/rw/v1`：**裸改写模型**（Prompt 原样直发本地改文节点，适合完全自定义提示词的高阶玩家）。
- **三档温度预设（低温 / 中温 / 高温）**：
  - `rewrite4-flash/低温`：`temperature=0.88, min_p=0.08`（稳重克制，紧贴原文）
  - `rewrite4-flash/中温`：`temperature=1.00, min_p=0.08`（默认推荐，文采与稳定平衡）
  - `rewrite4-flash/高温`：`temperature=1.08, min_p=0.07`（更放飞、改动幅度更大）
  - 全部档位均不限 `top_p=1.0` / `top_k=-1`、关闭重复惩罚 `repetition_penalty=1.0`。
- **默认正则切分 + 可选 locate 模型定位**：
  - 默认走内置正则 + `preset_specs` 预设适配：零显存、零延迟，状态栏、HTML 面板、MVU 变量更新块、`<SUOT>` 选项原样保留。
  - 可选开启 `tools/serve_locate.py`（支持 CPU 运行，且不可用时自动回退正则）。
- **零构建内置网页工作台**：
  - `/` **改写台**：粘贴文本直接改写、切换三档温度、**智能防抢滚轮**（输出中往上翻阅不会被拉回底部 + 悬浮「回到底部 ↓」）、**「高级」设置弹窗**（在线自定义系统提示词、开关 JEV 逐句打分、一键复原默认），自带 SQLite 历史记录。
  - `/keys` **设置 / API**：可视化配置与测试云端 API（写入 `config.local.json` 热生效）、切换正则/Locate、一键复制三套接入地址。
  - `/admin/logs` **运行状态 & 请求日志**：实时查看节点 / JEV / 切分状态与完整请求追踪日志。
- **失败不炸车**：改文模型未启动时自动透传云端原文（CoT 注明原因，不再插入多余横幅）；JEV 未启动时全标 `【NA】` 继续改。

---

## 需要准备的模型（Hugging Face）

改文模型（推荐最新 **rewrite4-flash**，基于 `Qwen4-35B-A3B`）：

| 模型 | 链接 | 说明 |
|---|---|---|
| rewrite4-flash (Q4_K_M GGUF) | [beileng/rewrite4-flash-early-q4km](https://huggingface.co/beileng/rewrite4-flash-early-q4km) | `rewrite4-flash-v18-Q4_K_M.gguf`（31.21 GiB），`llama.cpp` 通用首选。开启 PLE 卸载后 **12G 显存 + 32G 内存即可流畅运行** |
| rewrite4-flash (NVFP4) | [beileng/rewrite4-flash-early-nvfp4](https://huggingface.co/beileng/rewrite4-flash-early-nvfp4) | 43.66 GiB，需 NVIDIA Blackwell（RTX 50 系 / PRO 5000+）+ Linux/WSL2 `vLLM >= 0.35` |

打分模型：

| 模型 | 链接 | 说明 |
|---|---|---|
| jevnovel 3 0.8B FP8 | [jev-novel-3-0.8b-fp8](https://huggingface.co/aikexue170/jev-novel-3-0.8b-fp8) | 逐句判「烂完了」概率，约 2G 显存（显存紧张也可放 CPU：`DEVICE=cpu`） |

### Qwen4-35B-A3B 显存卸载与正常速度参考

`rewrite4-flash` 基于 Qwen4-35B-A3B（256 选 8 MoE + 20.5B PLE 逐层查表），**不需要把全部 31G 塞进显存**：
- **10.73 GiB 的 `per_layer_token_embd`（PLE）** 是纯查表，无矩阵乘法，通过 `-ot "per_layer_token_embd=CPU" --load-mode mmap --lazy-mode on` 卸载到内存几乎零损耗。
- **2.30 GiB 稠密骨架 + 原生 MTP 头（`blk.40.nextn`）必须 100% 留在显存**，因此**永远保持 `-ngl 99`**，显存不够时只通过 `-ncmoe` 卸载路由专家！

| 你的硬件 | 推荐工具 & 关键参数 | 单并发正常预期速度（开 MTP=2） |
|---|---|---|
| **RTX 5090 (32G)** | `llama.cpp` 默认脚本（`NCMOE=0`）或 WSL2 `vLLM` + `--cpu-offload-gb 22 --cpu-offload-params ple` | **220 ~ 320+ tok/s** |
| **RTX 4090 / 3090 (24G)** | `llama.cpp` 默认脚本（`NCMOE=0`，PLE 进内存、全部 MoE 进显存） | **160 ~ 240 tok/s** |
| **RTX 5080 / 5070 Ti / 9070 XT (16G)** | `llama.cpp`，传 `NCMOE=20`（自动附带 `--moe-cache-mib 1536`） | **75 ~ 125 tok/s** |
| **RTX 5070 / 4070 (12G) + 32G DDR5** | `llama.cpp`，传 `NCMOE=32`（JEV 建议放 CPU） | **55 ~ 95 tok/s** |

> **排雷**：如果 RTX 5070/4090 等消费级显卡只跑出 **10~20 tok/s**，**绝不是正常现象**！常见元凶：① `llama.cpp`/`vLLM` 版本太旧（必须升级到 2026-12 最新版）；② 错误调低了 `-ngl` 把 MTP 头踢到 CPU；③ 上下文 `-c` 开太大溢出到 Windows 共享显存。
>
> **关于 `llama.cpp` 下 MTP 负优化的特别说明**：
> - `llama.cpp` 的 `--spec-draft-sampling` 默认是 `greedy`（只猜 `argmax`），而 `rewrite4-flash` 推荐 `temperature=1.0, min_p=0.08` 随机采样，两者冲突会导致接受率腰斩！仓库脚本已默认加上 `--spec-draft-sampling probabilistic --spec-draft-p-min 0` 解决此问题。
> - **不要开启 KV Cache 量化**（如 `-ctk q8_0` / `-ctv q8_0` / `q4_0` 等）：社区实测开启 KV 量化会导致 MTP 接受率暴跌，**保持 KV Cache 默认原始精度（`f16`）**接受率才能正常！
> - 当 `NCMOE > 0`（12G/16G 显存把部分 MoE 卸载到内存）时，一次校验多个 token 会触发 256 选 8 专家的并集访存放大（从内存读取接近 2 倍专家），因此脚本在 `NCMOE > 0` 时默认自动将 `MTP_TOKENS` 降为 `1`；若内存带宽较紧，也可传 `MTP_TOKENS=0` 对比实测。

---

## 5 分钟上手

### 1. 装路由本体

```bash
git clone https://github.com/aikexue170/rewrite.git
cd rewrite
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

> Windows：双击 `setup_windows.bat`，自动建 venv 并装依赖。

### 2. 起本地模型服务

**改文模型**（需最新版 `llama.cpp` 或 `vLLM >= 0.35`）：

```bash
# llama.cpp（Windows/Linux/AMD 通用，脚本已默认开启 PLE 卸载 + MTP=2）
# 24G+ 显存：
GGUF=/path/to/rewrite4-flash-v18-Q4_K_M.gguf PORT=8080 tools/start_rewrite_llama.sh
# 16G 显存：
GGUF=/path/to/rewrite4-flash-v18-Q4_K_M.gguf NCMOE=20 PORT=8080 tools/start_rewrite_llama.sh
# 12G 显存 + 32G 内存：
GGUF=/path/to/rewrite4-flash-v18-Q4_K_M.gguf NCMOE=32 PORT=8080 tools/start_rewrite_llama.sh

# 或 vLLM（Linux/WSL2 + NVIDIA Blackwell）
MODEL_DIR=/path/to/rewrite4-flash-early-nvfp4 PORT=8080 tools/start_rewrite_vllm.sh
```

**jevnovel 打分**（需要单独的 torch 环境）：

```bash
pip install torch --index-url https://download.pytorch.org/whl/cu124   # 按显卡选源
pip install -r tools/requirements-jev.txt
JEV_MODEL_DIR=/path/to/jev-novel-3-0.8b-fp8 PORT=8885 tools/start_jev.sh
```

Windows 对应脚本：`tools/start_rewrite_llama.bat`、`tools/start_jev.bat`、`tools/start_locate.bat`。

### 3. 填配置、启动

```bash
cp config.example.json config.json
# 编辑 config.json（或启动后在网页 http://127.0.0.1:8011/keys 直接填写云端 Key 与 Base URL）
.venv/bin/python main.py
```

启动后：
- 改写台 → **http://127.0.0.1:8011/**
- 设置 / API → **http://127.0.0.1:8011/keys**
- 运行状态与请求日志 → **http://127.0.0.1:8011/admin/logs**
- 酒馆接入 → **http://127.0.0.1:8011/v1**

### 4. 接入酒馆（SillyTavern）

| 项目 | 填什么 |
|---|---|
| 连接类型 | **Chat Completion** |
| Source | **Custom (OpenAI-compatible)** |
| Custom Endpoint | `http://127.0.0.1:8011/v1` |
| API Key | 随便填（单机版不校验） |
| 模型 | 下拉选 `云端模型/rewrite4-flash/中温`（或 `低温` / `高温`；也兼容直接填裸云端名） |

---

## 文档

| 文件 | 内容 |
|---|---|
| [TECHNICAL.md](TECHNICAL.md) | 部署细节、配置项说明、结构保护原理、常见问题 |
| [SKILL.md](SKILL.md) | 给 AI coding agent 看的全自动部署与性能排雷说明书 |
| [AGENTS.md](AGENTS.md) | AGENTS 规范入口，指向 SKILL.md |
