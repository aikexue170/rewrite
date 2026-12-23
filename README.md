<div align="center">

# 薯饼路由器 🥞

**配合我 Hugging Face 上的改文模型，把酒馆 / 小说里的 AI 八股味自动洗掉。**

[![GitHub stars](https://img.shields.io/github/stars/aikexue170/rewrite?style=flat-square)](https://github.com/aikexue170/rewrite/stargazers)
[![Hugging Face](https://img.shields.io/badge/%F0%9F%A4%97-下载配套模型-yellow?style=flat-square)](https://huggingface.co/beileng)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](TECHNICAL.md)

[能实现什么效果](#装上之后能实现什么效果) · [需要哪些模型](#需要准备哪些模型) · [怎么跑起来](#怎么跑起来) · [酒馆与插件怎么填](#酒馆和记忆插件怎么填) · [详细文档](TECHNICAL.md)

<br>

<img src="web/preview-v3.png" alt="自带网页改写台界面" width="820">

</div>

---

## 装上之后能实现什么效果

玩酒馆（SillyTavern）写长篇 RP 时，DeepSeek / Claude / Gemini 这些大模型**剧情脑洞和逻辑都很强，但文笔常带着一股浓浓的 AI 味**（动不动“喉结滚了滚”“空气仿佛凝固”“一丝不易察觉的笑意”……）。

本仓库就是**专门用来配合我 HF 上的改文模型（`rewrite4-flash`）和打分模型（`jev-novel-4`）跑起来的本地中转站**：

1. **云端模型继续写剧情**——你原本的预设、世界书、人设、上下文记忆全部照旧；
2. **本地打分模型先扫一遍**——给每一句话标出“哪几句 AI 味最重”，指给改文模型看；
3. **本地改文模型把正文重写一遍**——**剧情、人物、事实、台词意思不变，只把文笔洗成自然的人类小说味**；
4. **只改正文，不动你的状态栏和插件**——HTML 卡片、状态栏、MVU 变量、**ST《数据库》**、**Horae** 的标签都会原样留着，不会改崩。

你在酒馆里会按顺序看到：**云端的思考过程 → 改文模型的修改思路 → 洗完后的最终正文**（云端那版带 AI 味的初稿不会直接弹出来碍眼）。

---

## 这个工具能提供什么功能

- **给 SillyTavern 自动洗文笔**：酒馆里直接把 API 地址填成本机地址，照常聊天就行，全程自动完成“云端写 → 打分 → 改文”。
- **自带网页改写台（不用酒馆也能用）**：打开 `http://127.0.0.1:8011/`，直接把别处写好的小说贴进去洗文笔，支持切三档文风温度（稳重 / 均衡 / 放飞）、自己改指令、保存历史记录。
- **内置前端卡 & 主流记忆插件保护**：自动识别并绕开状态栏、HTML 面板、代码块、**Horae** 和 **ST《数据库》** 的结构标签，只把纯小说正文送去改。
- **顺手帮你的数据库 / Horae 搞定后台 API**：
  - 提供专门的 **`/cloud/v1` 纯云端直通地址**，给 ST《数据库》的「填表 / 剧情推进召回 / Agent」或 Horae 的「辅助 API」用——**不改写、不排队**，直接复用你填好的云端 Key，避免填表 JSON 或摘要被误拿去改文。
  - 如果你显卡还有富余，也可以顺手启用内置的 **本地向量（`bge-m3`）** 和 **本地重排（`Qwen3-Reranker-4B` 32K 全文）**，直接喂给 ST《数据库》交火模式或 Horae，不用再额外花钱买向量 API。
- **挂了也不卡死聊天**：本地改文服务忘开或崩了会自动直接把云端原文发给你，不会让对话报错中断。

---

## 需要准备哪些模型

### 必配 3 样东西

| 你要准备的 | 拿来干嘛 | 去哪拿 / 显存需求 |
|---|---|---|
| **1. 云端主笔 API** | 写剧情、控人设（DeepSeek / OpenRouter / Kimi / Gemini / OpenCode Go 等任意 OpenAI 兼容接口） | 用你平时玩酒馆自己的 API Key，不占本地显存 |
| **2. 改文模型**（二选一） | 把初稿洗掉 AI 味 | • **通用首选（llama.cpp）**：[beileng/rewrite4-flash-in-brpo-q4km](https://huggingface.co/beileng/rewrite4-flash-in-brpo-q4km)（31G 文件，脚本自动把查表层卸进内存，**12G 显存 + 32G 内存就能流畅跑**）<br>• **50 系 / 专业卡（vLLM）**：[beileng/rewrite4-flash-in-brpo-nvfp4](https://huggingface.co/beileng/rewrite4-flash-in-brpo-nvfp4)（43.7G，需 Linux/WSL2） |
| **3. 打分模型** | 逐句揪出“AI 味最重”的句子，帮改文模型抓重点 | [beileng/jev-novel-4-bf16](https://huggingface.co/beileng/jev-novel-4-bf16)（**仅 304 MB，默认纯 CPU 零显存 ~0.1 秒整篇一次出分**；也可传 `DEVICE=cuda:0` 走 GPU ~15 ms/篇） |

### 我这台电脑带得动吗？（`rewrite4-flash` 实测速度）

| 你的显卡 | 怎么启动 | 正常出字速度 |
|---|---|---|
| **RTX 5090 (32G)** | 默认脚本（`NCMOE=0`）或 WSL2 vLLM | **220 ~ 320+ 字/秒** |
| **RTX 4090 / 3090 (24G)** | 默认脚本（`NCMOE=0`） | **160 ~ 240 字/秒** |
| **RTX 5080 / 5070 Ti / 9070 XT (16G)** | 传 `NCMOE=20` | **75 ~ 125 字/秒** |
| **RTX 5070 / 4070 (12G) + 32G 内存** | 传 `NCMOE=32`（JEV 默认即纯 CPU 零显存） | **55 ~ 95 字/秒** |

<details>
<summary><strong>如果只跑出 10~20 字/秒？点开看 4 条避坑指南（PLE / MTP / KV 量化）</strong></summary>

1. **必须升级到最新版 `llama.cpp`（或 `vLLM >= 0.35`）**，旧版不认 Qwen4 架构优化。
2. **永远别调低 `-ngl 99`**：脚本已经默认把 10.7G 的 PLE 查表层卸载到内存，核心骨架和 MTP 预测头必须留在显存里；显存不够时**只调 `NCMOE`**（把部分专家挪到内存）。
3. **千万别开 KV Cache 量化**（不要加 `-ctk q8_0` / `-ctv q8_0` / `q4_0`）：开启后会让 MTP 加速直接失效，保持默认 `f16` 即可。
4. **不要把上下文 `-c` 拉太大**导致爆显存溢出到 Windows 共享显存。脚本已内置概率 MTP 采样与自动降档，直接用仓库自带脚本最省心。

</details>

### 可选配件（默认全关闭，有需求再开）

| 可选模型 | 干嘛用 | 显存 | 怎么开 |
|---|---|---|---|
| `BAAI/bge-m3` | 本地向量检索（给 Horae / ST《数据库》交火模式） | ~1.5G | 跑 `tools/start_embed.sh`（Win 用 `.bat`），配置设 `embed.enabled: true` |
| `Qwen/Qwen3-Reranker-4B` | 32K 全文重排（给 Horae / ST《数据库》交火模式） | ~8G | 跑 `tools/start_rerank.sh`（Win 用 `.bat`），配置设 `rerank.enabled: true` |
| [`beileng/locate3-bf16`](https://huggingface.co/beileng/locate3-bf16) | 8k ModernBERT + Line-CRF 行级五分类正文定位，替代正则切正文并拒识纯总结 | 纯 CPU 零显存（权重 368 MB）/ GPU ~0.8G | 跑 `tools/start_locate.sh`（Win 用 `.bat`），配置设 `locate.enabled: true` |

---

## 怎么跑起来

> **最省事的办法：直接让 AI 帮你装！**
> 把本仓库克隆下来，用 Claude Code / Cursor / Codex 打开这个文件夹，发一句：
> **「请先看 `SKILL.md`，帮我检查电脑硬件并把薯饼路由器和配套模型配好启动。」**

### 手动 4 步启动

#### 1. 下载代码并装依赖

```bash
git clone https://github.com/aikexue170/rewrite.git
cd rewrite
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

> Windows 用户直接双击 `setup_windows.bat` 就行。

#### 2. 把两个本地模型跑起来

```bash
# ① 启动改文模型（按你的显存选一行，Windows 双击 tools/start_rewrite_llama.bat）
GGUF=/你的路径/rewrite4-flash-v18-Q4_K_M.gguf PORT=8080 tools/start_rewrite_llama.sh          # 24G+ 显存
GGUF=/你的路径/rewrite4-flash-v18-Q4_K_M.gguf NCMOE=20 PORT=8080 tools/start_rewrite_llama.sh # 16G 显存
GGUF=/你的路径/rewrite4-flash-v18-Q4_K_M.gguf NCMOE=32 PORT=8080 tools/start_rewrite_llama.sh # 12G 显存

# ② 启动打分模型（单独装一次 torch + tools/requirements-jev.txt，Windows 用 start_jev.bat）
JEV_MODEL_DIR=/你的路径/jev-novel-4-bf16 PORT=8885 tools/start_jev.sh
```

#### 3. 启动路由器

```bash
cp config.example.json config.json
.venv/bin/python main.py
```

#### 4. 打开网页填你的云端 Key

浏览器访问 **`http://127.0.0.1:8011/keys`**，填好你的云端 API 地址和 Key 并点保存（自动热生效，不用重启）。
现在就可以在 **`http://127.0.0.1:8011/`** 直接试改一段文本，或者连上酒馆开玩啦！

---

## 酒馆和记忆插件怎么填

本路由器单机运行**不校验密钥**，API Key 栏随便填（如 `sk-local`）即可：

| 你在配哪个地方 | API 地址填这个 | 模型怎么选 |
|---|---|---|
| **SillyTavern 主聊天**（Chat Completion → Custom OpenAI） | `http://127.0.0.1:8011/v1` | 选 `你的云端模型/rewrite4-flash/中温`（也可选 `低温` 更稳 / `高温` 更放飞，或直接填裸云端名） |
| **ST《数据库》填表 / 召回 / Agent**<br>**Horae 辅助 API** | `http://127.0.0.1:8011/cloud/v1` | 只选纯云端模型名（如 `deepseek-flash`）。**不要勾「使用酒馆主 API」**，走这个地址只做透传不改文 |
| **ST《数据库》交火 / Horae 向量嵌入**（可选） | `http://127.0.0.1:8011/v1`<br>（或完整路径 `/v1/embeddings`） | `bge-m3`（需先开本地 `embed` 服务） |
| **ST《数据库》交火 / Horae 语义重排**（可选） | `http://127.0.0.1:8011/v1`<br>（或完整路径 `/v1/rerank`） | `qwen3-reranker-4b`（需先开本地 `rerank` 服务，支持 32K 全文） |
| **类酒馆 / 自写插件只改纯正文** | `http://127.0.0.1:8011/core/v1` | `rewrite4-flash/中温`（只发纯正文，自动打分 + 改写） |

---

## 更多文档

- **[TECHNICAL.md](TECHNICAL.md)**：完整配置项解释、Windows 踩坑、结构保护原理、常见报错排查
- **[SKILL.md](SKILL.md)**：给 AI Agent 看的全自动部署说明书
- **[preset_specs/README.md](preset_specs/README.md)**：特殊酒馆预设自定义切分规则说明
