#!/usr/bin/env python3
"""locate3 正文定位服务（ModernBERT-base + Line-CRF，端口 8894）。

权重下载：https://huggingface.co/beileng/locate3-bf16

支持纯 CPU（BF16 + 分块局部注意力，0 显存占用，权重 368 MB）与 NVIDIA GPU（BF16，显存约 0.8 GiB）：
  GET  /health     -> {"ok": true, "status": "ready", "model": ..., "device": ..., "max_len": 8192, "uptime_s": ...}
  GET  /v1/models  -> {"data": [{"id": "locate3", "object": "model"}]}
  POST /v1/locate  -> 入参 {"text": "..."}，返回 {"locator": "locate3", "has_prose": bool,
                       "prose_spans": [[s, e], ...], "segments": [...], "tokens": int, "seconds": float}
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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [locate3] %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("locate3")


def _load_infer_module(model_dir: Path):
    infer_path = model_dir / "infer.py"
    if not infer_path.is_file():
        raise FileNotFoundError(
            f"模型目录缺少 infer.py：{model_dir}（请完整下载 beileng/locate3-bf16 仓库）"
        )
    spec = importlib.util.spec_from_file_location("locate3_infer", str(infer_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {infer_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["locate3_infer"] = mod
    spec.loader.exec_module(mod)
    return mod


class Locate3Engine:
    def __init__(self, model_dir: Path, device: str = "cpu", cpu_threads: int = 6):
        self.model_dir = model_dir
        self.model_name = model_dir.name
        self.device = str(device)
        self.infer_mod = _load_infer_module(model_dir)
        t0 = time.perf_counter()
        self.model, self.tokenizer = self.infer_mod.load_model(
            model_dir, device=device, cpu_threads=cpu_threads
        )
        cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
        self.max_len = int(cfg.get("max_position_embeddings", 8192))
        self._lock = threading.Lock()
        self.started_at = time.time()
        log.info(
            "Loaded %s on %s (max_len=%d) in %.2fs",
            self.model_name, self.device, self.max_len, time.perf_counter() - t0,
        )
        self._warmup()

    def _warmup(self) -> None:
        t0 = time.perf_counter()
        sample = (
            "<think>\n预热测试\n</think>\n"
            + ("夜色压在旧城区的屋脊上，风从巷口卷进来，把檐下的灯笼吹得轻轻摇晃。\n" * 16)
            + "```status\n时间: 亥时\n状态: 正常\n```"
        )
        _ = self.predict(sample)
        t1 = time.perf_counter()
        res = self.predict(sample)
        log.info(
            "Warmup done (cold=%.2fs, warm=%.1fms, tokens=%d, spans=%d)",
            t1 - t0, res["seconds"] * 1000.0, res["tokens"], len(res["prose_spans"]),
        )

    def predict(self, text: str) -> dict[str, Any]:
        if not text or not text.strip():
            return {
                "locator": "locate3",
                "has_prose": False,
                "prose_spans": [],
                "segments": [],
                "tokens": 0,
                "seconds": 0.0,
            }
        with self._lock:
            out = self.infer_mod.locate_text(
                self.model, self.tokenizer, text, max_length=self.max_len
            )
        return {
            "locator": "locate3",
            "has_prose": bool(out.get("has_prose", False)),
            "prose_spans": out.get("prose_spans") or [],
            "segments": out.get("segments") or [],
            "tokens": int(out.get("tokens", 0)),
            "seconds": float(out.get("seconds", 0.0)),
        }

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "ready",
            "model": self.model_name,
            "device": self.device,
            "max_len": self.max_len,
            "uptime_s": round(time.time() - self.started_at, 1),
        }


def make_handler(engine: Locate3Engine):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(200, engine.health())
                return
            if path == "/v1/models":
                self._send_json(200, {"data": [{"id": "locate3", "object": "model"}]})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != "/v1/locate":
                self._send_json(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            if length <= 0 or length > 10 * 1024 * 1024:
                self._send_json(400, {"error": "invalid_body_size"})
                return
            raw = self.rfile.read(length)
            try:
                req = json.loads(raw.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, {"error": f"invalid_json: {exc}"})
                return
            text = req.get("text") if isinstance(req, dict) else None
            if not isinstance(text, str):
                self._send_json(400, {"error": "text must be a string"})
                return
            try:
                res = engine.predict(text)
            except Exception as exc:  # noqa: BLE001
                log.exception("Inference failed")
                self._send_json(500, {"error": f"inference_error: {exc}"})
                return
            log.info(
                "POST /v1/locate chars=%d tokens=%d spans=%d has_prose=%s ms=%.1f",
                len(text), res["tokens"], len(res["prose_spans"]),
                res["has_prose"], res["seconds"] * 1000.0,
            )
            self._send_json(200, res)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="locate3 正文定位 HTTP 服务")
    parser.add_argument("--model-dir", required=True, help="locate3-bf16 目录（含 model.safetensors 与 infer.py）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8894)
    parser.add_argument("--device", default="cpu", help="cpu（零显存，权重 368 MB）或 cuda:0（约 0.8 GiB 显存）")
    parser.add_argument("--threads", type=int, default=6, help="CPU 推理线程数（仅 --device cpu 生效）")
    args = parser.parse_args()

    engine = Locate3Engine(Path(args.model_dir), device=args.device, cpu_threads=args.threads)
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
