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
                    └──▶ rewrite 改文模型  整篇改文 + 改文思维链

最终回到酒馆：云端原生思维链 → 〔rewrite3思维链〕 → 改文思维链 → 改写后的正文
```

一句话：**云端负责写，本地改文模型负责把「不像人写的」改掉，你在酒馆里只用看最终正文。**

云端模型的正文不会直接流出来污染屏幕；改文模型也不是外挂提示词——它是在 2 万条人类网文上专门训练过的，会把 AIGC 的八股句式、解释癖、注水描写识别出来再重写。

---

## 新版核心特性（单机全功能版）

- **三套 OpenAI 兼容免鉴权入口**：
  - `/v1`：**酒馆托管**（云端写作 + 正文切分 + JEV 打分 + 本地改文）。模型下拉沿用云端模型名直接透传，同时也兼容多改文模型的 `cloud/rewrite` 组合名。
  - `/core/v1`：**原文改写**（只发原文，本机自动做 JEV 打分并拼接 `INSTRUCTION.txt`）。
  - `/rw/v1`：**裸改写模型**（Prompt 原样直发本地改文节点）。
- **默认正则切分 + 可选 locate 模型定位**：
  - **默认不启用 locate，直接走内置正则 + `preset_specs` 预设适配**：零显存、零延迟，状态栏、HTML 面板、MVU 变量更新块、`<SUOT>` 选项、占位符原样保留。
  - **可选 locate 模型定位**：仓库已内置 `tools/serve_locate.py` 启动脚本。如果你手头有小尺寸的 locate 模型（例如几十 MB 级别，CPU 也能轻松跑）或者 GPU 显存充裕，可以在网页「设置 / API」或 `config.json` 中开启 `locate.enabled = true`（也可以直接让你的 AI coding agent 帮你配好并开启），且支持服务不可用时自动回退正则切分。
- **双思维链同屏 & 并发队列**：云端原生 CoT 与改文 CoT 同屏展示；内置 FIFO 排队队列与多节点/多模型故障切换。
- **零构建内置网页工作台**：
  - `/` **改写台**：直接粘贴文本改写，自带 SQLite 历史记录（查看 / 重命名 / 删除）。
  - `/keys` **设置 / API**：可视化配置与测试云端 API（写入 `config.local.json` 热生效）、一键切换「默认正则 / Locate 模型」、一键复制三套接入地址与 `INSTRUCTION.txt`。
  - `/admin/logs` **运行状态 & 请求日志**：实时查看节点/JEV/切分模式状态、完整请求追踪日志、维护模式与优雅重启。
- **失败不会聊天爆炸**：改文模型挂了自动透传云端原文（多段降级不丢后续段落）；JEV 挂了全标 `【NA】` 继续改；云端挂了直接报错。
- **Windows / Linux 均开箱即用**：自带 `.sh` 与 `.bat` 一键启动脚本（改文模型、JEV、可选 locate、路由器本体）。

---

## 需要准备的模型（Hugging Face）

改文模型（推荐最新 **rewrite4-medium**）：

| 模型 | 链接 | 说明 |
|---|---|---|
| rewrite4-medium (IQ4_XS) | [beileng/rewrite4-medium-iq4xs](https://huggingface.co/beileng/rewrite4-medium-iq4xs) | `rewrite4-medium-IQ4_XS.gguf`（约 13.4G），llama.cpp，16G 显存刚好塞得下（其他精度见 [beileng 主页](https://huggingface.co/beileng)） |

打分模型：

| 模型 | 链接 | 说明 |
|---|---|---|
| jevnovel 3 0.8B FP8 | [jev-novel-3-0.8b-fp8](https://huggingface.co/aikexue170/jev-novel-3-0.8b-fp8) | 逐句判「烂完了」概率，2G 显存就够 |

> **显存建议**：`rewrite4-medium-IQ4_XS.gguf` 约 13.4G，配 jev 0.8B（约 2G），**16G 显存刚好塞得下**（再高显存可按需选 Q4_K_M / Q8_0 / FP8 / BF16，见 [beileng 主页](https://huggingface.co/beileng)）。

---

## 5 分钟上手

### 1. 装路由本体

```bash
git clone https://github.com/aikexue170/rewrite.git
cd rewrite
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

> Windows：双击 `setup_windows.bat`，它会建好 venv 并装依赖。

### 2. 起本地模型服务

**改文模型**（llama.cpp 或 vLLM 二选一）：

```bash
# llama.cpp（AMD/CPU/Windows 都能用；支持 ALIAS / CTX / NGL / EXTRA_ARGS）
GGUF=/path/to/rewrite4-medium-IQ4_XS.gguf PORT=8080 tools/start_rewrite_llama.sh

# 或 vLLM（NVIDIA，>=0.28，适合高显存跑 FP8/BF16）
MODEL_DIR=/path/to/rewrite4-medium-fp8 PORT=8080 tools/start_rewrite_vllm.sh
```

**jevnovel 打分**（需要单独的 torch 环境）：

```bash
pip install torch --index-url https://download.pytorch.org/whl/cu124   # 按显卡选源
pip install -r tools/requirements-jev.txt
JEV_MODEL_DIR=/path/to/jev-0.8B-1007-fp8 PORT=8885 tools/start_jev.sh
```

**（可选）locate 正文定位**（默认不启用，直接走正则/预设切分即可；如果你有小尺寸 locate 模型或 GPU 显存够，可以自己起或直接让 AI agent 帮你开启）：

```bash
# 默认 DEVICE=cpu（适合小尺寸 locate 模型或显存紧张时）；GPU 显存充裕可传 DEVICE=cuda:0
LOCATE_MODEL_DIR=/path/to/locate-model PORT=8894 tools/start_locate.sh
```

> **默认策略**：路由器默认 `locate.enabled = false`（只跑改文模型 + JEV，正文切分走正则 + `preset_specs`）。如需开启 locate，启动上述服务后在网页 `/keys` 或 `config.json` 里把 `locate.enabled` 设为 `true` 即可。

Windows 对应脚本：`tools/start_rewrite_llama.bat`、`tools/start_jev.bat`、`tools/start_locate.bat`。

### 3. 填配置、启动

```bash
cp config.example.json config.json
# 编辑 config.json（或启动后在网页 http://127.0.0.1:8011/keys 直接填写云端 Key 与 Base URL）
.venv/bin/python main.py
```

启动后：

- 改写台 → **http://127.0.0.1:8011/**
- 设置 / API（配置云端、切换正则/locate 模式）→ **http://127.0.0.1:8011/keys**
- 运行状态与请求日志 → **http://127.0.0.1:8011/admin/logs**
- 酒馆接入 → **http://127.0.0.1:8011/v1**

### 4. 接入酒馆（SillyTavern）

| 项目 | 填什么 |
|---|---|
| 连接类型 | **Chat Completion** |
| Source | **Custom (OpenAI-compatible)** |
| Custom Endpoint | `http://127.0.0.1:8011/v1` |
| API Key | 随便填（单机版不校验） |
| 模型 | 下拉直接选云端模型（`deepseek-v4-pro` / `deepseek-flash`…） |

手机/别的电脑连：`http://<你这台电脑的局域网IP>:8011/v1`，记得放行防火墙 8011 端口。

---

## 文档

| 文件 | 内容 |
|---|---|
| [TECHNICAL.md](TECHNICAL.md) | 部署细节、配置项说明、结构保护原理、常见问题、实测数据 |
| [SKILL.md](SKILL.md) | 给 AI coding agent 看的部署说明书 |
| [AGENTS.md](AGENTS.md) | AGENTS 规范入口，指向 SKILL.md |

---

## 常见问题

**要多少显存？**
推荐的 `rewrite4-medium`（IQ4_XS 精度约 13.4G）加上 jev 0.8B（约 2G），**16G 显存刚好塞得下**（默认走正则 + 预设适配，不额外占显存）；显存更高可以换 Q4_K_M / Q8_0 / FP8，显存更紧可以把 jev 放到 CPU（`DEVICE=cpu`）。

**正则切分和 locate 模型怎么选？**
默认 `locate.enabled = false`（不启用 locate），使用内置正则 + `preset_specs` 预设适配，零额外显存占用且覆盖常见酒馆状态栏/变量块/选项；如果你有小尺寸 locate 模型（比如几十 MB 级别）或者 GPU 显存充裕，可以让 AI agent 帮你启动 `tools/start_locate.sh/.bat` 并在 `/keys` 或 `config.json` 里开启 `locate.enabled = true`（同时默认开启 `fallback_to_regex = true`，服务离线会自动回退正则）。

**老版本的 `config.json` 还能用吗？**
兼容。如果没写 `rewrite_nodes`，路由器会自动读取旧版 `rewrite.base_url` + `rewrite.model`；顶层 `host` / `port` 也继续兼容。

---

## 致谢

- 转发骨架 / SSE 思路参考了 [薯饼迭代器](https://github.com/aikexue170)（SillyTavern 分段创作转发）
- 分句规则来自 revnovel_next 的 `jevd/sentences.py`
- 改文模型、jevnovel 与 locate2 由本项目配套训练、发布在 [Hugging Face](https://huggingface.co/aikexue170)
- 基座：Qwen3.5（权重遵循 Qwen 许可）

代码可自用、可二改，转载/分发请保留出处；模型权重请遵循各自基座的许可证。
