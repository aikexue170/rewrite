"""请求日志：把每一次生成/改写的入参、中间态和回复落库（bug 溯源 + 数据飞轮）。

与 ``records``（用户自己的历史记录，按用户上限 50 条、只在网页改写时保存）分开：
本模块记**全量请求级流水**，供站长排查线上问题、做数据飞轮分析。

- 表 ``request_logs``：元数据列可查询，``payload`` 为 ``zlib(JSON)`` 完整内容：::

    {
      "request":  {"messages": [...], "params": {...}}   # 或网页路径的 {"text": ...}
      "pipeline": {"locate": {...}, "cloud_body": "...", "cloud_reasoning": "...",
                   "had_cot": true, "marked": [...], "stats": {...}}
      "response": {"content": "...", "reasoning": "..."}
      "extras":   {...}                                  # 原始 API 的 prompt 等
    }

- 配置（config ``logging`` 段）：``enabled``（默认 true）、``retention_days``、``max_rows``。
  两者默认都是 0 = 不清理 / 不限制：请求日志是数据飞轮的原始素材，默认全量保留；
  显式写正数才按天数/条数自动清理。
- 隐私：数据飞轮/隐私披露已覆盖正文留存（见 keys 页披露与 AGENTS.md 铁律二），
  但**只有 admin 能看别人的日志**（``admin.user_ids`` / dev 登录），普通用户只能看自己的历史记录。
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import zlib
from contextlib import closing
from typing import Any

from . import config, db

logger = logging.getLogger(__name__)

_DDL = """
CREATE TABLE IF NOT EXISTS request_logs (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    user_name TEXT,
    source TEXT,
    cloud_model TEXT,
    rewrite_model TEXT,
    locator TEXT,
    locate_status TEXT,
    status TEXT,
    error TEXT,
    duration_s REAL,
    payload BLOB,
    payload_size INTEGER,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_request_logs_created
    ON request_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_request_logs_user
    ON request_logs(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_request_logs_source
    ON request_logs(source, created_at DESC);
"""

# 默认不清理：线上磁盘充足，请求日志是训练数据飞轮的原始素材，删了就找不回来。
# 0 或负数 = 不限制；要恢复自动清理，在 config ``logging`` 段显式写正数天数/条数。
_DEFAULT_RETENTION_DAYS = 0
_DEFAULT_MAX_ROWS = 0
_PURGE_EVERY = 50

_ensured_path = None
_lock = threading.Lock()
_writes_since_purge = 0


def _cfg_bool(key: str, default: bool) -> bool:
    value = config.get(key, default)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _cfg_int(key: str, default: int) -> int:
    value = config.get(key, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def enabled() -> bool:
    return _cfg_bool("logging.enabled", True)


def retention_days() -> float:
    return float(_cfg_int("logging.retention_days", _DEFAULT_RETENTION_DAYS))


def max_rows() -> int:
    return max(0, _cfg_int("logging.max_rows", _DEFAULT_MAX_ROWS))


def _migrate(conn) -> None:
    """旧库升级：preset_id → locator，补 locate_status（幂等）。"""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(request_logs)")}
    if "locator" not in columns and "preset_id" in columns:
        conn.execute("ALTER TABLE request_logs RENAME COLUMN preset_id TO locator")
        columns.discard("preset_id")
        columns.add("locator")
    if "locate_status" not in columns:
        conn.execute("ALTER TABLE request_logs ADD COLUMN locate_status TEXT")
    conn.commit()


def _ensure_schema() -> None:
    global _ensured_path
    if _ensured_path == db.DB_PATH:
        return
    with _lock:
        if _ensured_path == db.DB_PATH:
            return
        db.init_schema(_DDL)
        with closing(db.connect()) as conn:
            _migrate(conn)
        _ensured_path = db.DB_PATH


def init_schema() -> None:
    """启动时幂等建表（也可由 save() 懒初始化）。"""
    _ensure_schema()


def reset_cache() -> None:
    """测试用：配置/表结构变化后强制重新初始化。"""
    global _ensured_path
    with _lock:
        _ensured_path = None


def _compress(payload: dict) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    return zlib.compress(raw, 6)


def _decompress(blob: bytes | None) -> dict:
    if not blob:
        return {}
    try:
        return json.loads(zlib.decompress(bytes(blob)).decode("utf-8"))
    except (zlib.error, ValueError):
        return {"_decode_error": True}


# ---------------------------------------------------------------- 写入


def save(*, user: dict | None, source: str, payload: dict,
         cloud_model: str | None = None, rewrite_model: str | None = None,
         locator: str | None = None, locate_status: str | None = None,
         status: str = "ok", error: str = "",
         duration_s: float = 0.0) -> str | None:
    """保存一条请求日志；关闭日志或写库失败都返回 None（绝不影响主流程）。"""
    if not enabled():
        return None
    try:
        _ensure_schema()
        log_id = secrets.token_hex(8)
        blob = _compress(payload or {})
        now = time.time()
        with closing(db.connect()) as conn:
            conn.execute(
                "INSERT INTO request_logs"
                " (id, user_id, user_name, source, cloud_model, rewrite_model,"
                "  locator, locate_status, status, error, duration_s, payload,"
                "  payload_size, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (log_id,
                 (user or {}).get("id"), (user or {}).get("name"),
                 source, cloud_model, rewrite_model, locator, locate_status, status,
                 (error or "")[:2000], float(duration_s or 0.0), blob,
                 len(blob), now))
            conn.commit()
        _maybe_purge()
        return log_id
    except Exception:                      # noqa: BLE001 - 日志失败不能毁请求
        logger.exception("请求日志写入失败（已忽略）")
        return None


def _maybe_purge() -> None:
    global _writes_since_purge
    if retention_days() <= 0 and max_rows() <= 0:
        return                             # 不限制：不清理，也不起线程
    _writes_since_purge += 1
    if _writes_since_purge < _PURGE_EVERY:
        return
    _writes_since_purge = 0

    def _run() -> None:
        try:
            purge()
        except Exception:                  # noqa: BLE001
            logger.exception("请求日志清理失败（忽略）")

    threading.Thread(target=_run, name="request-log-purge", daemon=True).start()


def purge(*, days: float | None = None, rows: int | None = None) -> dict:
    """按保留天数 + 条数上限清理旧日志，返回删除条数。

    ``days`` / ``rows`` 传 0 或负数表示该项不限制；``None`` 用配置值
    （配置默认也是 0，即什么都不删；后台手动清理时可显式传正数）。
    """
    _ensure_schema()
    keep_days = retention_days() if days is None else float(days)
    keep_rows = max_rows() if rows is None else max(0, int(rows))
    removed = 0
    now = time.time()
    with closing(db.connect()) as conn:
        if keep_days > 0:
            cursor = conn.execute(
                "DELETE FROM request_logs WHERE created_at < ?",
                (now - keep_days * 86400,))
            removed += cursor.rowcount or 0
        if keep_rows > 0:
            cursor = conn.execute(
                "DELETE FROM request_logs WHERE id NOT IN"
                " (SELECT id FROM request_logs ORDER BY created_at DESC LIMIT ?)",
                (keep_rows,))
            removed += cursor.rowcount or 0
        conn.commit()
    return {"removed": removed}


# ---------------------------------------------------------------- 查询


def _row_summary(row) -> dict:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "user_name": row["user_name"],
        "source": row["source"],
        "cloud_model": row["cloud_model"],
        "rewrite_model": row["rewrite_model"],
        "locator": row["locator"],
        "locate_status": row["locate_status"],
        "status": row["status"],
        "error": row["error"],
        "duration_s": row["duration_s"],
        "payload_size": row["payload_size"],
        "created_at": row["created_at"],
    }


def list_recent(*, limit: int = 100, offset: int = 0, user_id: str | None = None,
                source: str | None = None, locator: str | None = None,
                locate_status: str | None = None,
                status: str | None = None) -> dict:
    """列出最近的日志（只返回元数据，不返回 payload）。"""
    _ensure_schema()
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    where: list[str] = []
    args: list[Any] = []
    if user_id:
        where.append("user_id = ?")
        args.append(str(user_id))
    if source:
        where.append("source = ?")
        args.append(str(source))
    if locator:
        where.append("locator = ?")
        args.append(str(locator))
    if locate_status:
        where.append("locate_status = ?")
        args.append(str(locate_status))
    if status:
        where.append("status = ?")
        args.append(str(status))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with closing(db.connect()) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM request_logs{clause}",
                             args).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM request_logs{clause}"
            " ORDER BY created_at DESC LIMIT ? OFFSET ?",
            args + [limit, offset]).fetchall()
    return {"total": int(total), "limit": limit, "offset": offset,
            "items": [_row_summary(row) for row in rows]}


def get(log_id: str) -> dict | None:
    """取一条日志（元数据 + 解压后的 payload）。"""
    _ensure_schema()
    with closing(db.connect()) as conn:
        row = conn.execute("SELECT * FROM request_logs WHERE id = ?",
                           (str(log_id),)).fetchone()
    if row is None:
        return None
    item = _row_summary(row)
    item["payload"] = _decompress(row["payload"])
    return item


def delete(log_id: str) -> bool:
    _ensure_schema()
    with closing(db.connect()) as conn:
        cursor = conn.execute("DELETE FROM request_logs WHERE id = ?",
                              (str(log_id),))
        conn.commit()
    return bool(cursor.rowcount)


def summary() -> dict:
    """页面标题栏用的小结：总数、今天条数、最早/最新时间。"""
    _ensure_schema()
    day_start = time.time() - 86400
    with closing(db.connect()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS recent,"
            " MIN(created_at) AS oldest, MAX(created_at) AS newest"
            " FROM request_logs", (day_start,)).fetchone()
    return {"total": int(row["total"] or 0),
            "last_24h": int(row["recent"] or 0),
            "oldest": row["oldest"], "newest": row["newest"]}
