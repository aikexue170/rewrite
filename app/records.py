"""改写历史记录（SQLite，与站点其它模块共用 var/private/site.db）。

- 按登录用户隔离（user_id 来自会话）；正文 input/output **必须留存**（数据飞轮，社区已同意）。
- 默认标题取输入前 60 字（空白折叠后）。
- 每用户上限 `limits.records_max_per_user`（默认 50），save 时超出删最旧。
- list 返回摘要（不含正文），get 才返回正文，避免列表页拖库。
"""
from __future__ import annotations

import json
import re
import secrets
import time
from contextlib import closing

from app import config, db

MAX_TITLE = 60
DEFAULT_TITLE_CHARS = 60
DEFAULT_MAX_PER_USER = 50
UNNAMED = "未命名记录"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rewrite_records (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    title      TEXT NOT NULL,
    task       TEXT NOT NULL,
    input      TEXT NOT NULL,
    output     TEXT NOT NULL,
    meta       TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_user_created
    ON rewrite_records(user_id, created_at DESC);
"""

_SUMMARY_COLS = ("id, title, task, created_at, "
                 "length(input) AS input_chars, length(output) AS output_chars")

_schema_path: str | None = None


def init_schema() -> None:
    """建 rewrite_records 表与索引（幂等）。"""
    global _schema_path
    db.init_schema(_SCHEMA)
    _schema_path = str(db.DB_PATH)


def _ensure_schema() -> None:
    if _schema_path != str(db.DB_PATH):
        init_schema()


def _max_per_user() -> int:
    value = config.get("limits.records_max_per_user", DEFAULT_MAX_PER_USER)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return DEFAULT_MAX_PER_USER


def clean_title(value) -> str:
    """标题清洗：只留可打印字符、去首尾空白、截断 60 字。"""
    text = "".join(ch for ch in str(value or "") if ch.isprintable()).strip()
    return text[:MAX_TITLE]


def default_title(input_text: str) -> str:
    """默认标题 = 输入前 60 字（空白折叠）；空输入给「未命名记录」。"""
    text = re.sub(r"\s+", " ", str(input_text or "")).strip()
    if not text:
        return UNNAMED
    return text[:DEFAULT_TITLE_CHARS]


def _summary(row) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "task": row["task"],
        "created_at": row["created_at"],
        "input_chars": row["input_chars"],
        "output_chars": row["output_chars"],
    }


def _row_summary(conn, user_id: str, record_id: str) -> dict | None:
    row = conn.execute(
        "SELECT " + _SUMMARY_COLS + " FROM rewrite_records"
        " WHERE id = ? AND user_id = ?", (record_id, user_id)).fetchone()
    return _summary(row) if row else None


def save(user_id: str, task: str, input_text: str, output_text: str,
         meta: dict | None = None) -> dict:
    """写入一条记录并返回摘要；超出每用户上限时删最旧。

    meta 为 None 时按 {} 处理。返回摘要字段：
    id / title / task / created_at / input_chars / output_chars。
    """
    _ensure_schema()
    uid = str(user_id)
    record_id = secrets.token_hex(8)
    now = time.time()
    title = default_title(input_text)
    meta_json = json.dumps(meta if isinstance(meta, dict) else {}, ensure_ascii=False)
    with closing(db.connect()) as conn:
        conn.execute(
            "INSERT INTO rewrite_records"
            " (id, user_id, title, task, input, output, meta, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (record_id, uid, title, str(task), str(input_text),
             str(output_text), meta_json, now, now))
        conn.execute(
            "DELETE FROM rewrite_records WHERE user_id = ? AND id NOT IN ("
            " SELECT id FROM rewrite_records WHERE user_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT ?)",
            (uid, uid, _max_per_user()))
        conn.commit()
        return _row_summary(conn, uid, record_id)


def list_for_user(user_id: str, limit: int | None = None) -> list[dict]:
    """用户历史摘要列表，按创建时间倒序；limit 为 None 时返回全部（上限即 50 条）。"""
    _ensure_schema()
    sql = ("SELECT " + _SUMMARY_COLS + " FROM rewrite_records"
           " WHERE user_id = ? ORDER BY created_at DESC, rowid DESC")
    params: list = [str(user_id)]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    with closing(db.connect()) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_summary(row) for row in rows]


def get(user_id: str, record_id: str) -> dict | None:
    """取完整记录（含正文与已解析 meta）；不存在或不属于该用户返回 None。"""
    _ensure_schema()
    with closing(db.connect()) as conn:
        row = conn.execute(
            "SELECT * FROM rewrite_records WHERE id = ? AND user_id = ?",
            (str(record_id), str(user_id))).fetchone()
    if row is None:
        return None
    try:
        meta = json.loads(row["meta"] or "{}")
    except ValueError:
        meta = {}
    return {
        "id": row["id"],
        "title": row["title"],
        "task": row["task"],
        "input": row["input"],
        "output": row["output"],
        "meta": meta if isinstance(meta, dict) else {},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def rename(user_id: str, record_id: str, title: str) -> dict | None:
    """重命名；标题清洗后为空、或记录不存在/不属于该用户时返回 None。"""
    _ensure_schema()
    clean = clean_title(title)
    if not clean:
        return None
    with closing(db.connect()) as conn:
        cur = conn.execute(
            "UPDATE rewrite_records SET title = ?, updated_at = ?"
            " WHERE id = ? AND user_id = ?",
            (clean, time.time(), str(record_id), str(user_id)))
        conn.commit()
        if not cur.rowcount:
            return None
        return _row_summary(conn, str(user_id), str(record_id))


def delete(user_id: str, record_id: str) -> bool:
    """删除记录；返回是否真的删掉了（不属于该用户视为未命中）。"""
    _ensure_schema()
    with closing(db.connect()) as conn:
        cur = conn.execute(
            "DELETE FROM rewrite_records WHERE id = ? AND user_id = ?",
            (str(record_id), str(user_id)))
        conn.commit()
        return bool(cur.rowcount)
