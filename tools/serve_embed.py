#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bge-m3 向量嵌入服务（OpenAI 兼容 /v1/embeddings，端口 8895）。

只做一件事：POST /v1/embeddings 把单条或批量文本编成 L2 归一化 1024 维稠密向量。

接口
----
POST /v1/embeddings
     入：{"model": "bge-m3", "input": "文本" | ["文本1", "文本2"],
          "encoding_format": "float" | "base64", "dimensions": 1024(可选)}
     出：OpenAI 兼容 {"object": "list", "data": [...], "model": "bge-m3",
          "usage": {"prompt_tokens": N, "total_tokens": N}}

GET  /health      探活：{"ok", "status", "model", "device", "dim", "max_len", "uptime_s"}
GET  /v1/models   模型列表

设计
----
- 单卡串行锁 + 按文本长度排序分批：避免短文本被同批超长文本 pad 爆显存，
  每子批同时受 --max-batch 与 --max-batch-tokens 约束，大批量建索引显存峰值平稳；
- fp16 前向 + CLS 池化 + float32 L2 归一化（与 FlagEmbedding 官方 dense 向量一致）；
- 请求空闲后归还 CUDA 缓存块，防止与 locate2 / vLLM 抢显存。
"""
from __future__ import annotations

import argparse
import array
import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


class Embedder:
    """BGE-M3 模型封装：长度分桶微批 + CLS 池化 + L2 归一化。"""

    def __init__(self, model_dir: str, *, model_name: str = "bge-m3",
                 device: str = "cuda:0", max_len: int = 8192,
                 max_batch: int = 16, max_batch_tokens: int = 8192) -> None:
        import torch
        import torch.nn.functional as F
        from transformers import AutoModel, AutoTokenizer

        self.torch = torch
        self.F = F
        self.model_name = model_name
        self.device = device
        self.max_len = max(64, int(max_len))
        self.max_batch = max(1, int(max_batch))
        self.max_batch_tokens = max(512, int(max_batch_tokens))
        self._lock = threading.Lock()
        self._inflight = 0
        self._inflight_lock = threading.Lock()

        self.tokenizer = AutoTokenizer.from_pretrained(model_dir)
        dtype = torch.float16 if device.startswith("cuda") else torch.float32
        self.model = (AutoModel.from_pretrained(model_dir, dtype=dtype)
                      .to(device).eval())
        self.dim = int(getattr(self.model.config, "hidden_size", 1024))
        self.started = time.time()

    def _plan_batches(self, texts: list[str]) -> list[list[int]]:
        """按字符长度升序分桶，兼顾吞吐与显存峰值上限。"""
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        batches: list[list[int]] = []
        current: list[int] = []
        cur_max_est = 0
        for idx in order:
            # 中文 1 字约 0.8~1.2 token，这里按 1 字符 ≈ 1 token 保守估算
            est = min(self.max_len, max(16, len(texts[idx]) + 8))
            next_max = max(cur_max_est, est)
            if current and (len(current) >= self.max_batch
                            or (len(current) + 1) * next_max > self.max_batch_tokens):
                batches.append(current)
                current = [idx]
                cur_max_est = est
            else:
                current.append(idx)
                cur_max_est = next_max
        if current:
            batches.append(current)
        return batches

    def embed(self, texts: list[str], *,
              dimensions: int | None = None) -> tuple[list[list[float]], int]:
        """批量编码，返回 (与 texts 等长的向量列表, prompt_tokens)。"""
        if not texts:
            return [], 0
        batches = self._plan_batches(texts)
        results: list[list[float] | None] = [None] * len(texts)
        total_tokens = 0

        with self._inflight_lock:
            self._inflight += 1
        try:
            with self._lock:
                for idxs in batches:
                    sub_texts = [texts[i] for i in idxs]
                    enc = self.tokenizer(
                        sub_texts,
                        padding=True,
                        truncation=True,
                        max_length=self.max_len,
                        return_tensors="pt",
                    )
                    total_tokens += int(enc["attention_mask"].sum().item())
                    enc = {k: v.to(self.device) for k, v in enc.items()}
                    with self.torch.inference_mode():
                        out = self.model(**enc)
                        # BGE-M3 官方 dense 向量 = CLS token + L2 归一化
                        vec = out.last_hidden_state[:, 0].float()
                        if dimensions is not None and 0 < dimensions < vec.shape[-1]:
                            vec = vec[:, :dimensions]
                        vec = self.F.normalize(vec, p=2, dim=-1)
                        rows = vec.cpu().tolist()
                    for idx, row in zip(idxs, rows):
                        results[idx] = row
        finally:
            should_clear = False
            with self._inflight_lock:
                self._inflight -= 1
                should_clear = (self._inflight == 0)
            if should_clear and self.device.startswith("cuda"):
                with self._lock:
                    try:
                        self.torch.cuda.empty_cache()
                    except Exception:  # noqa: BLE001
                        pass

        return [row if row is not None else [] for row in results], total_tokens

    def warmup(self) -> None:
        self.embed(["warmup"])

    def health(self) -> dict:
        return {
            "ok": True,
            "status": "ready",
            "model": self.model_name,
            "device": self.device,
            "dim": self.dim,
            "max_len": self.max_len,
            "max_batch": self.max_batch,
            "max_batch_tokens": self.max_batch_tokens,
            "uptime_s": round(time.time() - self.started, 1),
        }


STATE: dict = {}


def _encode_base64(vec: list[float]) -> str:
    buf = array.array("f", vec)
    if sys.byteorder != "little":
        buf.byteswap()
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _normalize_inputs(raw) -> list[str]:
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list) and raw:
        if all(isinstance(item, str) for item in raw):
            return raw
    raise ValueError("input 必须是字符串或非空字符串数组")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_error(self, code: int, message: str,
                    err_type: str = "invalid_request_error") -> None:
        self._send(code, {"error": {"message": message, "type": err_type,
                                    "param": None, "code": None}})

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def do_GET(self):  # noqa: N802
        embedder: Embedder | None = STATE.get("embedder")
        if self.path == "/health":
            if embedder is None:
                self._send(503, {"ok": False, "status": "loading"})
            else:
                self._send(200, embedder.health())
        elif self.path == "/v1/models":
            name = embedder.model_name if embedder is not None else "bge-m3"
            created = int(embedder.started) if embedder is not None else 0
            self._send(200, {
                "object": "list",
                "data": [{"id": name, "object": "model",
                          "created": created, "owned_by": "revnovel"}],
            })
        else:
            self._send_error(404, "not found")

    def do_POST(self):  # noqa: N802
        if self.path not in ("/v1/embeddings", "/embeddings"):
            self._send_error(404, "not found")
            return
        embedder: Embedder | None = STATE.get("embedder")
        if embedder is None:
            self._send_error(503, "model loading", "service_unavailable")
            return
        try:
            body = self._read_json()
            texts = _normalize_inputs(body.get("input"))
        except Exception as exc:  # noqa: BLE001
            self._send_error(400, f"参数错误：{exc}")
            return

        encoding_format = str(body.get("encoding_format") or "float").strip().lower()
        if encoding_format not in ("float", "base64"):
            self._send_error(400, "encoding_format 只支持 float 或 base64")
            return

        dimensions: int | None = None
        if body.get("dimensions") is not None:
            try:
                dimensions = int(body["dimensions"])
            except (TypeError, ValueError):
                self._send_error(400, "dimensions 必须是正整数")
                return
            if dimensions <= 0 or dimensions > embedder.dim:
                self._send_error(400, f"dimensions 必须在 1~{embedder.dim} 之间")
                return

        try:
            vectors, prompt_tokens = embedder.embed(texts, dimensions=dimensions)
        except Exception as exc:  # noqa: BLE001
            self._send_error(500, f"{type(exc).__name__}: {exc}", "server_error")
            return

        data = [
            {
                "object": "embedding",
                "index": idx,
                "embedding": (_encode_base64(vec) if encoding_format == "base64" else vec),
            }
            for idx, vec in enumerate(vectors)
        ]
        model_id = str(body.get("model") or "").strip() or embedder.model_name
        self._send(200, {
            "object": "list",
            "data": data,
            "model": model_id,
            "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
        })


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", required=True, help="bge-m3 模型目录")
    parser.add_argument("--model-name", default="bge-m3", help="对外模型名")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8895)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--max-len", type=int, default=8192, help="单条最大 token 数")
    parser.add_argument("--max-batch", type=int, default=16, help="单次前向最大条数")
    parser.add_argument("--max-batch-tokens", type=int, default=8192,
                        help="单次前向估算总 token 上限（控制显存峰值）")
    args = parser.parse_args()

    model_dir = Path(args.model_dir).resolve()
    print(f"[embed] 加载模型 {model_dir}（device={args.device}）……", flush=True)
    t0 = time.time()
    embedder = Embedder(
        str(model_dir),
        model_name=args.model_name,
        device=args.device,
        max_len=args.max_len,
        max_batch=args.max_batch,
        max_batch_tokens=args.max_batch_tokens,
    )
    print(f"[embed] 权重就绪 {time.time() - t0:.1f}s，预热中……", flush=True)
    embedder.warmup()
    print(f"[embed] 就绪，总用时 {time.time() - t0:.1f}s | "
          f"http://{args.host}:{args.port} | model={embedder.model_name} dim={embedder.dim}",
          flush=True)
    STATE["embedder"] = embedder
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
