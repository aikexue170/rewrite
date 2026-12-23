#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""JEV 句子质量打分 HTTP 服务（支持 JEVnovel 4 整篇单次前向，向下兼容 JEVnovel 3）。

端口默认 127.0.0.1:8885，接口：
  GET  /health         -> {"ok": true, "status": "ready", "model_id": ..., "device": ..., "threshold": ..., "uptime_s": ...}
  GET  /v1/models      -> {"data": [{"id": ..., "object": "model"}]}
  POST /v1/score_units -> 入参 {"units": ["句1", "句2", ...]}，返回逐句打分结果
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [jev] %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("jev")


def _load_infer_module(model_dir: Path):
    infer_path = model_dir / "infer.py"
    if not infer_path.is_file():
        raise FileNotFoundError(f"Missing infer.py in {model_dir}")
    spec = importlib.util.spec_from_file_location("jev_infer", str(infer_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load spec from {infer_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["jev_infer"] = mod
    spec.loader.exec_module(mod)
    return mod


class JevEngine:
    def __init__(
        self,
        model_dir: Path,
        device: str,
        threshold: float,
        max_chars: int = 0,
        cpu_threads: int = 6,
    ):
        self.model_dir = model_dir.resolve()
        # Use meaningful model_id (e.g. "jev-novel-4-bf16" when dir is ~/模型/jevnovel4/bf16)
        self.model_id = (
            f"{self.model_dir.parent.name}-{self.model_dir.name}"
            if self.model_dir.name in ("bf16", "fp8")
            else self.model_dir.name
        )
        self.device = str(device)
        self.threshold = float(threshold)
        self.max_chars = int(max_chars)
        self._lock = threading.Lock()
        self.started_at = time.time()

        t0 = time.perf_counter()
        infer_mod = _load_infer_module(self.model_dir)
        # JEVnovel 4 Predictor supports cpu_threads; legacy JEVnovel 3 only takes (model_dir, device)
        try:
            self.predictor = infer_mod.Predictor(
                str(self.model_dir), device=self.device, cpu_threads=cpu_threads
            )
        except TypeError:
            self.predictor = infer_mod.Predictor(str(self.model_dir), device=self.device)
        self.supports_batch = hasattr(self.predictor, "score_units")
        log.info(
            "Loaded %s on %s (batch=%s, threshold=%.3f) in %.2fs",
            self.model_id, self.device, self.supports_batch, self.threshold,
            time.perf_counter() - t0,
        )
        self._warmup()

    def _warmup(self) -> None:
        sample = [
            "夜风微凉，她推开了木门，屋里只亮着一盏旧台灯。",
            "他嘴角勾起一抹三分凉薄、四分漫不经心的弧度，眼神像手术刀一样剖析着她的灵魂。",
        ]
        t0 = time.perf_counter()
        _ = self.score_units(sample)
        t1 = time.perf_counter()
        _ = self.score_units(sample)
        log.info("Warmup done (cold=%.2fs, warm=%.1fms)", t1 - t0, (time.perf_counter() - t1) * 1000.0)

    def _score_legacy_single(self, text: str) -> float | None:
        limit = self.max_chars if self.max_chars > 0 else 300
        if len(text) <= limit:
            try:
                return float(self.predictor.scan(text)["p_bad"])
            except Exception:  # noqa: BLE001
                return None
        values = []
        for i in range(0, len(text), limit):
            try:
                values.append(float(self.predictor.scan(text[i : i + limit])["p_bad"]))
            except Exception:  # noqa: BLE001
                continue
        return max(values) if values else None

    def score_units(self, units: list[str]) -> list[dict[str, Any]]:
        str_units = [str(u) for u in units]
        thr = self.threshold
        items: list[dict[str, Any]] = []
        with self._lock:
            if self.supports_batch:
                rows = self.predictor.score_units(str_units, threshold=thr)
                for i, (text, row) in enumerate(zip(str_units, rows)):
                    p_bad = row.get("p_bad")
                    if p_bad is None:
                        items.append({"i": i, "t": text, "p": {}, "bad": None, "pick": "跳过", "heat": None})
                        continue
                    p = round(min(1.0, max(0.0, float(p_bad))), 4)
                    items.append({
                        "i": i,
                        "t": text,
                        "p": {"可以保留": round(1.0 - p, 4), "需要修改": p},
                        "bad": p,
                        "bad_raw": row.get("p_bad_raw", p),
                        "pick": "需要修改" if p >= thr else "可以保留",
                        "heat": p,
                        "tiers": row.get("tiers", {}),
                    })
            else:
                for i, text in enumerate(str_units):
                    p_bad = self._score_legacy_single(text)
                    if p_bad is None:
                        items.append({"i": i, "t": text, "p": {}, "bad": None, "pick": "跳过", "heat": None})
                        continue
                    p = round(min(1.0, max(0.0, p_bad)), 4)
                    items.append({
                        "i": i,
                        "t": text,
                        "p": {"可以保留": round(1.0 - p, 4), "需要修改": p},
                        "bad": p,
                        "pick": "需要修改" if p >= thr else "可以保留",
                        "heat": p,
                    })
        return items

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "ready",
            "model_id": self.model_id,
            "device": self.device,
            "batch_mode": self.supports_batch,
            "threshold": self.threshold,
            "uptime_s": round(time.time() - self.started_at, 1),
        }


def make_handler(engine: JevEngine):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send(200, engine.health())
            elif path == "/v1/models":
                self._send(200, {"data": [{"id": engine.model_id, "object": "model"}]})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path not in ("/v1/score_units", "/v1/score"):
                self._send(404, {"error": "not found"})
                return
            try:
                body = self._read_json()
            except Exception as exc:  # noqa: BLE001
                self._send(400, {"error": f"bad json: {exc}"})
                return
            units = body.get("units") or body.get("sentences") or []
            if not isinstance(units, list) or not units:
                self._send(400, {"error": "units 不能为空（本服务只打分，不负责切句）"})
                return
            t0 = time.perf_counter()
            try:
                items = engine.score_units(units)
            except Exception as exc:  # noqa: BLE001
                log.exception("Scoring failed")
                self._send(500, {"error": f"inference_error: {exc}"})
                return
            dt = time.perf_counter() - t0
            log.info("POST %s units=%d ms=%.1f", path, len(units), dt * 1000.0)
            self._send(200, {
                "model_id": engine.model_id,
                "sentences": items,
                "items": items,
                "seconds": round(dt, 4),
                "decision_threshold": engine.threshold,
            })

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="JEV 句子质量打分 HTTP 服务")
    parser.add_argument("--model-dir", required=True, help="jev-novel-4-bf16 模型目录（含 infer.py；向下兼容 jevnovel 3）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8885)
    parser.add_argument("--device", default="cpu", help="cpu（默认零显存，~0.1s/篇）或 cuda:0（~15ms/篇）")
    parser.add_argument("--threads", "--cpu-threads", dest="cpu_threads", type=int, default=6)
    parser.add_argument("--max-chars", type=int, default=0, help="仅对旧版单句模型生效；JEV4 设为 0 不截断")
    parser.add_argument("--threshold", type=float, default=0.073)
    args = parser.parse_args()

    engine = JevEngine(
        Path(args.model_dir),
        device=args.device,
        threshold=args.threshold,
        max_chars=args.max_chars,
        cpu_threads=args.cpu_threads,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(engine))
    server.daemon_threads = True

    def _shutdown(signum, _frame):
        log.info("Received signal %d, shutting down...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    log.info("Listening on http://%s:%d", args.host, args.port)
    server.serve_forever()


if __name__ == "__main__":
    main()
