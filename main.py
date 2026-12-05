"""薯饼路由器启动入口（兼容 `python main.py` 与 `uvicorn main:app`）。"""
from __future__ import annotations

from app.main import app, run_server

__all__ = ["app", "run_server"]


if __name__ == "__main__":
    run_server()
