#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qwen3-Reranker-4B 重排服务（OpenAI/Cohere 兼容 /v1/rerank，端口 8896）。

只做一件事：POST /v1/rerank 对 (query, documents) 按相关性打分并降序返回。

接口
----
POST /v1/rerank（兼容 /v1/reranks、/rerank）
     入：{"model": "qwen3-reranker-4b", "query": "查询",
          "documents": ["文档1", "文档2"] 或 [{"text": "文档1"}],
          "top_n": 10(可选), "return_documents": true(可选),
          "instruction": "..."(可选)}
     出：{"id": "rerank-...", "model": "qwen3-reranker-4b",
          "results": [{"index": 0, "relevance_score": 0.98, "document": {"text": "..."}}],
          "usage": {"prompt_tokens": N, "total_tokens": N}}

GET  /health      探活：{"ok", "status", "model", "device", "max_len", "uptime_s"}
GET  /v1/models   模型列表

设计
----
- 严格遵循官方 Qwen3-Reranker-4B 模板与打分公式（yes/no 末位 logit softmax 概率）；
- 前向传 ``use_cache=False`` + ``logits_to_keep=1``，避免分配整句 vocab logits 张量；
- 单卡串行锁 + 按长度排序分桶微批（受 --max-batch 与 --max-batch-tokens 约束），
  空闲后自动 ``torch.cuda.empty_cache()`` 归还显存块。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DEFAULT_INSTRUCTION = (
    "Given a web search query, retrieve relevant passages that answer the query"
)
_PREFIX = (
    "<|im_start|>system\n"
    "Judge whether the Document meets the requirements based on the Query and "
    "the Instruct provided. Note that the answer can only be \"yes\" or \"no\"."
    "<|im_end|>\n<|im_start|>user\n"
)
_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"


class Reranker:
    """Qwen3-Reranker-4B 封装：长度分桶微批 + yes/no 概率打分。"""

    def __init__(self, model_dir: str, *, model_name: str = "qwen3-reranker-4b",
                 device: str = "cuda:0", max_len: int = 8192,
                 max_batch: int = 4, max_batch_tokens: int = 4096) -> None:
        import torch
        import torch.nn.functional as F
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        self.F = F
        self.model_name = model_name
        self.device = device
        self.max_len = max(256, int(max_len))
        self.max_batch = max(1, int(max_batch))
        self.max_batch_tokens = max(512, int(max_batch_tokens))
        self._lock = threading.Lock()
        self._inflight = 0
        self._inflight_lock = threading.Lock()

        self.tokenizer = AutoTokenizer.from_pretrained(
            model_dir, padding_side="left")
        if self.tokenizer.pad_token_id is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token

        dtype = torch.bfloat16 if device.startswith("cuda") else torch.float32
        try:
            self.model = (AutoModelForCausalLM.from_pretrained(
                model_dir, dtype=dtype, attn_implementation="sdpa")
                .to(device).eval())
        except Exception:  # noqa: BLE001 - 回退默认注意力实现
            self.model = (AutoModelForCausalLM.from_pretrained(
                model_dir, dtype=dtype).to(device).eval())

        self.token_false_id = self.tokenizer.convert_tokens_to_ids("no")
        self.token_true_id = self.tokenizer.convert_tokens_to_ids("yes")
        self.prefix_tokens = self.tokenizer.encode(_PREFIX, add_special_tokens=False)
        self.suffix_tokens = self.tokenizer.encode(_SUFFIX, add_special_tokens=False)
        self.body_max_len = max(
            64, self.max_len - len(self.prefix_tokens) - len(self.suffix_tokens))
        self._supports_logits_to_keep = True
        self.started = time.time()

    def _format_pair(self, query: str, doc: str, instruction: str | None) -> str:
        inst = (instruction or "").strip() or DEFAULT_INSTRUCTION
        return f"<Instruct>: {inst}\n<Query>: {query}\n<Document>: {doc}"

    def _encode_pairs(self, query: str, documents: list[str],
                      instruction: str | None) -> list[list[int]]:
        pairs = [self._format_pair(query, doc, instruction) for doc in documents]
        enc = self.tokenizer(
            pairs,
            padding=False,
            truncation="longest_first",
            return_attention_mask=False,
            max_length=self.body_max_len,
        )
        return [
            self.prefix_tokens + ids + self.suffix_tokens
            for ids in enc["input_ids"]
        ]

    def _plan_batches(self, token_lists: list[list[int]]) -> list[list[int]]:
        """按实际 token 长度升序分桶，兼顾速度与显存上限。"""
        order = sorted(range(len(token_lists)), key=lambda i: len(token_lists[i]))
        batches: list[list[int]] = []
        current: list[int] = []
        cur_max = 0
        for idx in order:
            length = max(1, len(token_lists[idx]))
            next_max = max(cur_max, length)
            if current and (len(current) >= self.max_batch
                            or (len(current) + 1) * next_max > self.max_batch_tokens):
                batches.append(current)
                current = [idx]
                cur_max = length
            else:
                current.append(idx)
                cur_max = next_max
        if current:
            batches.append(current)
        return batches

    def _forward_last_logits(self, padded: dict):
        if self._supports_logits_to_keep:
            try:
                out = self.model(**padded, use_cache=False, logits_to_keep=1)
                return out.logits[:, -1, :]
            except TypeError:
                self._supports_logits_to_keep = False
        out = self.model(**padded, use_cache=False)
        return out.logits[:, -1, :]

    def score(self, query: str, documents: list[str], *,
              instruction: str | None = None) -> tuple[list[float], int]:
        """给一批文档打相关性分（0~1），返回 (与 documents 等长的分数, prompt_tokens)。"""
        if not documents:
            return [], 0
        with self._inflight_lock:
            self._inflight += 1
        try:
            with self._lock:
                token_lists = self._encode_pairs(query, documents, instruction)
                total_tokens = sum(len(ids) for ids in token_lists)
                batches = self._plan_batches(token_lists)
                scores: list[float] = [0.0] * len(documents)

                for idxs in batches:
                    sub = {"input_ids": [token_lists[i] for i in idxs]}
                    padded = self.tokenizer.pad(
                        sub, padding=True, return_tensors="pt")
                    padded = {k: v.to(self.device) for k, v in padded.items()}
                    with self.torch.inference_mode():
                        last_logits = self._forward_last_logits(padded).float()
                        false_vec = last_logits[:, self.token_false_id]
                        true_vec = last_logits[:, self.token_true_id]
                        pair_logits = self.torch.stack(
                            [false_vec, true_vec], dim=1)
                        probs = self.F.log_softmax(pair_logits, dim=1)[:, 1].exp()
                        batch_scores = probs.cpu().tolist()
                    for idx, val in zip(idxs, batch_scores):
                        scores[idx] = float(val)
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
        return scores, total_tokens

    def warmup(self) -> None:
        self.score("warmup", ["warmup document"])

    def health(self) -> dict:
        return {
            "ok": True,
            "status": "ready",
            "model": self.model_name,
            "device": self.device,
            "max_len": self.max_len,
            "max_batch": self.max_batch,
            "max_batch_tokens": self.max_batch_tokens,
            "uptime_s": round(time.time() - self.started, 1),
        }


STATE: dict = {}


def _normalize_documents(raw) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("documents 必须是非空数组")
    docs: list[str] = []
    for item in raw:
        if isinstance(item, str):
            docs.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            docs.append(item["text"])
        else:
            raise ValueError("documents 元素必须是字符串或 {\"text\": \"...\"} 对象")
    return docs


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
        reranker: Reranker | None = STATE.get("reranker")
        if self.path == "/health":
            if reranker is None:
                self._send(503, {"ok": False, "status": "loading"})
            else:
                self._send(200, reranker.health())
        elif self.path == "/v1/models":
            name = reranker.model_name if reranker is not None else "qwen3-reranker-4b"
            created = int(reranker.started) if reranker is not None else 0
            self._send(200, {
                "object": "list",
                "data": [{"id": name, "object": "model",
                          "created": created, "owned_by": "revnovel"}],
            })
        else:
            self._send_error(404, "not found")

    def do_POST(self):  # noqa: N802
        if self.path not in ("/v1/rerank", "/v1/reranks", "/rerank"):
            self._send_error(404, "not found")
            return
        reranker: Reranker | None = STATE.get("reranker")
        if reranker is None:
            self._send_error(503, "model loading", "service_unavailable")
            return
        try:
            body = self._read_json()
            query = body.get("query")
            if not isinstance(query, str) or not query.strip():
                raise ValueError("query 必须是非空字符串")
            documents = _normalize_documents(body.get("documents"))
        except Exception as exc:  # noqa: BLE001
            self._send_error(400, f"参数错误：{exc}")
            return

        top_n: int | None = None
        if body.get("top_n") is not None:
            raw_top = body["top_n"]
            if isinstance(raw_top, bool) or not isinstance(raw_top, int) or raw_top <= 0:
                self._send_error(400, "top_n 必须是正整数")
                return
            top_n = raw_top

        return_documents = body.get("return_documents", True)
        if not isinstance(return_documents, bool):
            self._send_error(400, "return_documents 必须是布尔值")
            return

        instruction = body.get("instruction")
        if instruction is not None and not isinstance(instruction, str):
            self._send_error(400, "instruction 必须是字符串")
            return

        try:
            scores, prompt_tokens = reranker.score(
                query, documents, instruction=instruction)
        except Exception as exc:  # noqa: BLE001
            self._send_error(500, f"{type(exc).__name__}: {exc}", "server_error")
            return

        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        if top_n is not None:
            order = order[:top_n]
        results = []
        for idx in order:
            entry: dict = {
                "index": idx,
                "relevance_score": round(scores[idx], 6),
            }
            if return_documents:
                entry["document"] = {"text": documents[idx]}
            results.append(entry)

        model_id = str(body.get("model") or "").strip() or reranker.model_name
        self._send(200, {
            "id": f"rerank-{uuid.uuid4().hex[:16]}",
            "model": model_id,
            "results": results,
            "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
        })


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", required=True, help="Qwen3-Reranker-4B 目录")
    parser.add_argument("--model-name", default="qwen3-reranker-4b", help="对外模型名")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8896)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--max-len", type=int, default=8192, help="单对最大 token 数")
    parser.add_argument("--max-batch", type=int, default=4, help="单次前向最大对数")
    parser.add_argument("--max-batch-tokens", type=int, default=4096,
                        help="单次前向总 token 上限（控制显存峰值）")
    args = parser.parse_args()

    model_dir = Path(args.model_dir).resolve()
    print(f"[rerank] 加载模型 {model_dir}（device={args.device}）……", flush=True)
    t0 = time.time()
    reranker = Reranker(
        str(model_dir),
        model_name=args.model_name,
        device=args.device,
        max_len=args.max_len,
        max_batch=args.max_batch,
        max_batch_tokens=args.max_batch_tokens,
    )
    print(f"[rerank] 权重就绪 {time.time() - t0:.1f}s，预热中……", flush=True)
    reranker.warmup()
    print(f"[rerank] 就绪，总用时 {time.time() - t0:.1f}s | "
          f"http://{args.host}:{args.port} | model={reranker.model_name}",
          flush=True)
    STATE["reranker"] = reranker
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
