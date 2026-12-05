#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""locate2 正文定位服务（Qwen3.5-0.8B，端口 8894）。

只做一件事：给一条完整回复，找出真正正文的第一句和最后一句（逐字引文）。

接口
----
POST /v1/locate  {"text": "<完整回复>"}
     -> {"gens": ["<begin>…</begin><end>…</end>"], "split": false,
         "tokens": 1234, "seconds": 0.21}
    回复超过 --max-len token 时在段落边界切成两半，返回两个 gen：
      gens[0] 用来取 begin（头半），gens[-1] 用来取 end（尾半），split=true。
     引文解析、吸附、修尾都在站点侧（app/locate.py），本服务不解析。

GET /health      探活：{"ok", "status", "model", "device", "max_len", "uptime_s"}
GET /v1/models   模型名（给监控用）

设计
----
- 单卡微批：HTTP 线程只把 prompt 放进队列，GPU 前向只由 worker 线程做，
  默认攒 30ms / 最多 8 条（可用 --window-ms / --batch 调）。
- 生成固定贪心（do_sample=False）、max_new_tokens=96、enable_thinking=False。
- 权重默认用 bf16（1.7G）；fp8 归档需要先 load_fp8.py 还原，见模型目录 README。
"""
from __future__ import annotations

import argparse
import json
import queue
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

SYS = ("你是小说正文定位器。用户会给一条大模型回复（可能混着思考、状态栏、变量块、总结等）。"
       "请找出其中真正的正文——读者要读的小说 / 角色扮演剧情内容，只做定位，不要改写。\n\n"
       "只输出两行，不要解释：\n"
       "<begin>正文第一个字起，逐字引用原文 12~20 个字</begin>\n"
       "<end>正文最后一个字止，逐字引用原文 12~20 个字</end>\n\n"
       "要求：\n"
       "- begin/end 必须逐字来自原文（标点、换行照抄），不许改写、概括、合并；\n"
       "- 不要输出思考 / 状态栏 / 变量块 / 选项 / 总结；\n"
       "- 正文有多段时，从第一段开头一直切到最后一段结尾，中间的内容连着一起，不要只切一段。")

_USER_TMPL = "【完整回复】\n{text}"
_MAX_NEW_TOKENS = 96
_PARA_WINDOW = 600          # 找段落边界时，在中点前后各看这么多字符


class Locator:
    """模型 + 分词 + 微批 + 超长切半。所有 GPU 调用都在 worker 线程里。"""

    def __init__(self, model_dir: str, device: str = "cuda:0",
                 max_len: int = 8000, batch: int = 4, window_ms: float = 30.0) -> None:
        import torch
        from transformers import AutoModelForImageTextToText, AutoTokenizer

        self.torch = torch
        self.device = device
        self.max_len = int(max_len)
        self.batch = max(1, int(batch))
        self.window_s = max(0.0, float(window_ms) / 1000.0)
        self.tokenizer = AutoTokenizer.from_pretrained(model_dir)
        self.tokenizer.padding_side = "left"
        # tokenizers 的 Rust 后端被多线程并发调用会报 "Already borrowed"：
        # 分词/模板渲染统一串行（每次只有毫秒级），模型前向仍按批并发。
        self._tok_lock = threading.Lock()
        if self.tokenizer.pad_token_id is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token
        self.model = (AutoModelForImageTextToText
                      .from_pretrained(model_dir, dtype=torch.bfloat16)
                      .to(device).eval())
        self.started = time.time()
        # 提示词本身的 token 数（不含回复），用来算回复预算
        empty = self._render("")
        self.overhead = self._count(empty)
        self.budget = max(256, self.max_len - self.overhead - 8)
        self._q: queue.Queue = queue.Queue()
        threading.Thread(target=self._worker, name="locate-batch", daemon=True).start()

    # ---------------------------------------------------------------- 分词

    def _render(self, text: str) -> str:
        with self._tok_lock:
            return self.tokenizer.apply_chat_template(
                [{"role": "system", "content": SYS},
                 {"role": "user", "content": _USER_TMPL.format(text=text)}],
                tokenize=False, add_generation_prompt=True, enable_thinking=False)

    def _count(self, text: str) -> int:
        with self._tok_lock:
            return len(self.tokenizer(text, add_special_tokens=False)["input_ids"])

    # ---------------------------------------------------------------- 超长切半

    def _cut_point(self, text: str, char_mid: int) -> int:
        """在中点附近找段落边界（优先空行，其次换行）；找不到就用中点。"""
        lo = max(1, char_mid - _PARA_WINDOW)
        hi = min(len(text) - 1, char_mid + _PARA_WINDOW)
        for sep in ("\n\n", "\n"):
            left = text.rfind(sep, lo, char_mid + 1)
            right = text.find(sep, char_mid, hi)
            hits = [pos + len(sep) for pos in (left, right) if pos >= 0]
            if hits:
                return min(hits, key=lambda pos: abs(pos - char_mid))
        return char_mid

    def _truncate_head(self, text: str) -> str:
        with self._tok_lock:
            enc = self.tokenizer(text, add_special_tokens=False,
                                 return_offsets_mapping=True)
        offsets = enc["offset_mapping"]
        if len(offsets) <= self.budget:
            return text
        return text[:offsets[self.budget - 1][1]]

    def _truncate_tail(self, text: str) -> str:
        with self._tok_lock:
            enc = self.tokenizer(text, add_special_tokens=False,
                                 return_offsets_mapping=True)
        offsets = enc["offset_mapping"]
        if len(offsets) <= self.budget:
            return text
        return text[offsets[-self.budget][0]:]

    def split_reply(self, text: str) -> tuple[list[str], bool]:
        """回复超预算时切成「头半 + 尾半」；返回 (parts, 是否切过)。"""
        with self._tok_lock:
            enc = self.tokenizer(text, add_special_tokens=False,
                                 return_offsets_mapping=True)
        offsets = enc["offset_mapping"]
        if len(offsets) <= self.budget:
            return [text], False
        char_mid = offsets[len(offsets) // 2][0]
        cut = self._cut_point(text, char_mid)
        head, tail = text[:cut], text[cut:]
        return [self._truncate_head(head), self._truncate_tail(tail)], True

    # ---------------------------------------------------------------- 微批

    def submit(self, prompt: str) -> str:
        """给 worker 线程排一条 prompt，阻塞到这一批生成完。"""
        item = {"prompt": prompt, "done": threading.Event(), "gen": "", "err": None}
        self._q.put(item)
        item["done"].wait()
        if item["err"] is not None:
            raise item["err"]
        return item["gen"]

    def _worker(self) -> None:
        while True:
            first = self._q.get()
            batch = [first]
            deadline = time.monotonic() + self.window_s
            while len(batch) < self.batch:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    break
                try:
                    batch.append(self._q.get(timeout=remain))
                except queue.Empty:
                    break
            try:
                gens = self._generate([item["prompt"] for item in batch])
                for item, gen in zip(batch, gens):
                    item["gen"] = gen
            except Exception as exc:  # noqa: BLE001 - 单批失败要回给每个请求
                for item in batch:
                    item["err"] = exc
            finally:
                for item in batch:
                    item["done"].set()
                if self._q.empty():          # 突发结束：把缓存块还给 CUDA
                    try:
                        self.torch.cuda.empty_cache()
                    except Exception:        # noqa: BLE001
                        pass

    def _generate(self, prompts: list[str]) -> list[str]:
        with self._tok_lock:
            enc = self.tokenizer(prompts, return_tensors="pt", padding=True)
        enc = enc.to(self.device)
        with self.torch.no_grad():
            out = self.model.generate(
                **enc, max_new_tokens=_MAX_NEW_TOKENS, do_sample=False,
                pad_token_id=self.tokenizer.pad_token_id,
                eos_token_id=self.tokenizer.eos_token_id)
        new_tokens = out[:, enc["input_ids"].shape[1]:]
        with self._tok_lock:
            return self.tokenizer.batch_decode(new_tokens, skip_special_tokens=True)

    # ---------------------------------------------------------------- 对外

    def locate(self, text: str) -> dict:
        """一条回复 → 一到两个 gen。"""
        started = time.time()
        parts, split = self.split_reply(text)
        gens = [self.submit(self._render(part)) for part in parts]
        return {"gens": gens, "split": split, "tokens": self._count(text),
                "seconds": round(time.time() - started, 3)}

    def health(self) -> dict:
        return {"ok": True, "status": "ready", "model": self.model_dir_name,
                "device": self.device, "max_len": self.max_len,
                "budget": self.budget, "batch": self.batch,
                "window_ms": round(self.window_s * 1000, 1),
                "uptime_s": round(time.time() - self.started, 1)}

    def warmup(self) -> None:
        """首条前向会做 kernel 编译/autotune（约 15~20s），启动时先跑掉。"""
        self.submit(self._render("预热"))


STATE: dict = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 安静一点
        pass

    def _send(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):  # noqa: N802
        locator = STATE.get("locator")
        if self.path == "/health":
            if locator is None:
                self._send(503, {"ok": False, "status": "loading"})
            else:
                self._send(200, locator.health())
        elif self.path == "/v1/models":
            self._send(200, {"data": [{"id": "locate2", "object": "model"}]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if self.path != "/v1/locate":
            self._send(404, {"error": "not found"})
            return
        locator = STATE.get("locator")
        if locator is None:
            self._send(503, {"error": "model loading"})
            return
        try:
            body = self._read_json()
        except Exception as exc:  # noqa: BLE001
            self._send(400, {"error": f"bad json: {exc}"})
            return
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            self._send(400, {"error": "text 不能为空"})
            return
        try:
            result = locator.locate(text)
        except Exception as exc:  # noqa: BLE001 - 生成失败要 500 并带原因
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        self._send(200, result)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", required=True, help="locate2 bf16 目录")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8894)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--max-len", type=int, default=8000, help="单次提示词 token 上限")
    parser.add_argument("--batch", type=int, default=4, help="微批最大条数")
    parser.add_argument("--window-ms", type=float, default=30.0, help="攒批窗口（毫秒）")
    args = parser.parse_args()

    model_dir = Path(args.model_dir).resolve()
    print(f"[locate2] 加载模型 {model_dir}（device={args.device}）……", flush=True)
    t0 = time.time()
    locator = Locator(str(model_dir), args.device, args.max_len, args.batch, args.window_ms)
    locator.model_dir_name = model_dir.name
    print(f"[locate2] 权重就绪 {time.time() - t0:.1f}s，预热中……", flush=True)
    locator.warmup()
    print(f"[locate2] 就绪，总用时 {time.time() - t0:.1f}s | "
          f"http://{args.host}:{args.port} | budget={locator.budget} tokens", flush=True)
    STATE["locator"] = locator
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
