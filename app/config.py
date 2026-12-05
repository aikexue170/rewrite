"""配置加载：config.json + config.local.json 深合并（本地同名键覆盖）。

- `config.json`：基础配置；可从 `config.example.json` 复制。
- `config.local.json`：本机机密与网页设置页保存的覆盖项（权限 600，不进版本库）。
- 两个文件缺失都不报错：按空配置处理，`get()` 一律返回 `default`。
- 取值为点路径：`get("queue.concurrency")`。
- 合并时跳过 `_` 开头的键；加载后递归剥掉所有 `_comment` / `_readme` 注释键。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
LOCAL_PATH = ROOT / "config.local.json"

_cache: dict | None = None


def _read_json(path: Path) -> dict:
    """读 JSON 对象；文件不存在返回 {}，内容坏了直接抛 ValueError。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"配置文件不是合法 JSON：{path}（{exc}）") from exc
    return data if isinstance(data, dict) else {}


def _strip_comments(value):
    """递归剥掉 `_` 开头的注释键（`_comment` / `_readme`），让 get() 拿到纯配置。"""
    if isinstance(value, dict):
        return {key: _strip_comments(item) for key, item in value.items()
                if not key.startswith("_")}
    if isinstance(value, list):
        return [_strip_comments(item) for item in value]
    return value


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load() -> dict:
    """返回合并后的配置（进程内缓存）。"""
    global _cache
    if _cache is None:
        cfg = _strip_comments(_read_json(CONFIG_PATH))
        if LOCAL_PATH.is_file():
            cfg = _deep_merge(cfg, _strip_comments(_read_json(LOCAL_PATH)))
        _cache = cfg
    return _cache


def reload() -> dict:
    """丢弃缓存后重新加载（热改配置 / 测试用）。"""
    global _cache
    _cache = None
    return load()


def save_local(patch: dict) -> dict:
    """将局部配置深合并写入 `config.local.json` 并立即刷新缓存。"""
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 dict")
    current = _read_json(LOCAL_PATH) if LOCAL_PATH.is_file() else {}
    merged = _deep_merge(current, patch)
    tmp = LOCAL_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, LOCAL_PATH)
    try:
        os.chmod(LOCAL_PATH, 0o600)
    except OSError:
        pass
    return reload()


def get(key: str, default: Any = None) -> Any:
    """点路径取值，例如 get("queue.concurrency")；不存在返回 default。"""
    value: Any = load()
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def secret(key: str, default: str = "") -> str:
    """机密字段取值；空值或占位文案（含「在这里」/「你的key」）回退 default。"""
    value = get(key)
    if not value:
        return default
    text = str(value).strip()
    if not text or "在这里" in text or "你的key" in text:
        return default
    return text
