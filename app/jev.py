"""JEV 逐句打分客户端（多租户版）：base_url / 分块参数可显式传入。

从薯饼路由器 `app/jev.py` 移植，批处理逻辑（分批上限 batch_units、分块 chunk_chars）
照抄。差别只在于**不再读全局 CFG**：未显式传参时回退站点配置 ``jev.*``。

调 JEV 服务的 POST /v1/score_units（入：已经切好的单元；出：逐句概率）。
兼容两种服务返回：
  · 0.8B 双头学生（kind=dual）：p = {"可以保留": x, "需要修改": y}，bad=None
  · 27B / 多分类：p 里带 "烂完了" / "不好" / "坏"，或者直接给 bad 字段
统一折算成一个 0~1 的"烂"分数；拿不到分（跳过/超长/出错）返回 None。

异常一律向上抛（``JevError``），由调用方决定降级为全【NA】。
"""
from __future__ import annotations

import logging

import httpx

from . import config

logger = logging.getLogger(__name__)

BAD_KEYS = ("需要修改", "烂完了", "不好", "坏")

_DEFAULT_BASE_URL = ""
_DEFAULT_CHUNK_CHARS = 300
_DEFAULT_BATCH_UNITS = 120
_DEFAULT_TIMEOUT_S = 120.0


class JevError(RuntimeError):
    """JEV 打分服务调用失败。"""


def _config_str(key: str, default: str) -> str:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    if value is None:
        return default
    return str(value)


def _config_int(key: str, default: int) -> int:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _config_float(key: str, default: float) -> float:
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _extract_score(item: dict) -> float | None:
    if not isinstance(item, dict) or item.get("error"):
        return None
    if item.get("pick") == "跳过":
        return None
    value = item.get("bad")
    if isinstance(value, (int, float)):
        return float(value)
    probs = item.get("p") or {}
    for key in BAD_KEYS:
        value = probs.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    heat = item.get("heat")
    if isinstance(heat, (int, float)):
        return float(heat)
    return None


def _split_long(units: list[str], chunk_chars: int) -> tuple[list[str], list[list[int]]]:
    """把超过 chunk_chars 的单元切成小块；返回 (送分块列表, 每个单元对应的块下标)。"""
    pieces: list[str] = []
    unit_pieces: list[list[int]] = []
    for unit in units:
        if chunk_chars <= 0 or len(unit) <= chunk_chars:
            unit_pieces.append([len(pieces)])
            pieces.append(unit)
            continue
        idxs = []
        for i in range(0, len(unit), chunk_chars):
            idxs.append(len(pieces))
            pieces.append(unit[i:i + chunk_chars])
        unit_pieces.append(idxs)
    return pieces, unit_pieces


async def score_units(
    units: list[str],
    *,
    base_url: str | None = None,
    chunk_chars: int | None = None,
    batch_units: int | None = None,
    timeout_s: float | None = None,
) -> list[float | None]:
    """给一批单元打分；失败直接抛异常，由上层决定降级。

    Args:
        units: 已经切好的句子单元（``splitter.split_units`` 的结果）。
        base_url: JEV 服务地址；缺省回退 config ``jev.base_url``。
        chunk_chars: 超长单元按此长度切块；缺省回退 config。
        batch_units: 单批送打分的单元数上限；缺省回退 config。
        timeout_s: 请求超时秒数；缺省回退 config。

    Returns:
        与 ``units`` 等长的列表，元素为 0~1 的"烂"分数或 None。
    """
    if not units:
        return []

    if base_url is None:
        base_url = _config_str("jev.base_url", _DEFAULT_BASE_URL)
    target = str(base_url or "").strip().rstrip("/")
    if not target:
        raise JevError("jev 服务地址未配置")

    if chunk_chars is None:
        chunk_chars = _config_int("jev.chunk_chars", _DEFAULT_CHUNK_CHARS)
    if batch_units is None:
        batch_units = max(1, _config_int("jev.batch_units", _DEFAULT_BATCH_UNITS))
    else:
        batch_units = max(1, int(batch_units))
    if timeout_s is None:
        timeout_s = _config_float("jev.timeout_s", _DEFAULT_TIMEOUT_S)

    pieces, unit_pieces = _split_long(units, int(chunk_chars))
    url = target + "/v1/score_units"
    scores: list[float | None] = [None] * len(pieces)
    timeout = httpx.Timeout(float(timeout_s), connect=10)

    async with httpx.AsyncClient(timeout=timeout) as client:
        for start in range(0, len(pieces), batch_units):
            batch = pieces[start:start + batch_units]
            try:
                resp = await client.post(url, json={"units": batch})
            except httpx.HTTPError as exc:
                raise JevError(f"连不上 jev 服务（{url}）：{exc}") from exc
            if resp.status_code >= 400:
                raise JevError(f"jev 服务返回 {resp.status_code}：{resp.text[:300]}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise JevError(f"jev 服务返回的不是 JSON：{exc}") from exc
            items = data.get("items") or data.get("sentences") or []
            if len(items) != len(batch):
                raise JevError(
                    f"jev 服务返回条数不对：送 {len(batch)} 句，回 {len(items)} 句")
            for offset, item in enumerate(items):
                scores[start + offset] = _extract_score(item)

    result: list[float | None] = []
    for idxs in unit_pieces:
        values = [scores[i] for i in idxs if scores[i] is not None]
        result.append(max(values) if values else None)   # 长单元按块取最烂
    return result


async def health(base_url: str | None = None, timeout: float = 3.0) -> tuple[bool, str]:
    """探测 JEV 服务是否活着（启动横幅用）；不抛异常。"""
    if base_url is None:
        base_url = _config_str("jev.base_url", _DEFAULT_BASE_URL)
    target = str(base_url or "").strip().rstrip("/")
    if not target:
        return False, "jev 服务地址未配置"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(target + "/health")
        if resp.status_code < 400:
            try:
                data = resp.json()
                model_id = data.get("model_id") or "jev"
                device = data.get("device")
                if device:
                    return True, f"{model_id} · {device}"
                return True, str(model_id)
            except Exception:              # noqa: BLE001
                return True, f"{resp.status_code}"
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:               # noqa: BLE001 - 探活不该抛
        return False, str(exc)[:80]
