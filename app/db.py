"""单库 SQLite（var/private/site.db）连接与建表工具。

约定
----
- 唯一数据库：`var/private/site.db`；目录 0700，库文件 0600。
- `connect()` 每次返回一条新连接：WAL、busy_timeout=5000、`row_factory=sqlite3.Row`。
- 各业务模块自带自己的 DDL，调用 `init_schema(sql)`（幂等 executescript）。
- 连接用完务必 close（业务模块用 `contextlib.closing` / try-finally）。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from app import config

ROOT = config.ROOT
PRIVATE_DIR = ROOT / "var" / "private"
DB_PATH = PRIVATE_DIR / "site.db"


def _ensure_private_dir() -> None:
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(PRIVATE_DIR, 0o700)
    except OSError:
        pass


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def connect() -> sqlite3.Connection:
    """打开私有库连接：建目录（700）、WAL、busy_timeout、Row 工厂。"""
    _ensure_private_dir()
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    _chmod_private(DB_PATH)
    return conn


def init_schema(sql: str) -> None:
    """幂等执行模块自带 DDL（CREATE TABLE/INDEX IF NOT EXISTS …）。"""
    conn = connect()
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    _chmod_private(DB_PATH)
    # WAL 模式会带出 -wal / -shm 副作用文件，尽量一并收紧权限
    for suffix in ("-wal", "-shm"):
        leftover = Path(str(DB_PATH) + suffix)
        if leftover.exists():
            _chmod_private(leftover)
