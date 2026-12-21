"""usage 与上游响应元数据透传测试（流式 / 非流式 / 缓存命中率 / 400 回退 / /rw/v1 / /core/v1）。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import (cloud, config, db, jev, logs, main, nodes, records,
                 runtime, webcore)

_REAL_ASYNC_CLIENT = httpx.AsyncClient

CLOUD_MODEL = "deepseek-v4-pro"
REWRITE_MODEL = "rewrite4-flash/中温"
COMBO = f"{CLOUD_MODEL}/{REWRITE_MODEL}"
CLOUD_BODY = (
    "夜色压在旧城区的屋脊上，风从巷口卷进来，把檐下的灯笼吹得轻轻摇晃。"
    "她停在门前，抬起手又放下，最后还是敲了三下。门里没有回应，只有老钟在走。"
)
REWRITTEN_BODY = "夜色压着旧城屋脊，风卷过巷口，灯笼晃个不停；她终究敲了三下门，门里只有老钟走动。"

DEEPSEEK_USAGE = {
    "prompt_tokens": 12000,
    "completion_tokens": 420,
    "total_tokens": 12420,
    "prompt_cache_hit_tokens": 10800,
    "prompt_cache_miss_tokens": 1200,
    "prompt_tokens_details": {"cached_tokens": 10800},
    "completion_tokens_details": {"reasoning_tokens": 180},
    "cost": 0.0042,
}


def _sse_bytes(chunks: list[dict]) -> bytes:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def _parse_sse(text: str) -> tuple[list[dict], bool]:
    items: list[dict] = []
    saw_done = False
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw:
            continue
        if raw == "[DONE]":
            saw_done = True
            continue
        items.append(json.loads(raw))
    return items, saw_done


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.json"
    local_cfg_path = tmp_path / "config.local.json"
    db_path = tmp_path / "var" / "private" / "router.db"
    inst_path = tmp_path / "INSTRUCTION.txt"
    inst_path.write_text("改写指令：\n\n", encoding="utf-8")

    base_cfg = json.loads(
        (Path(__file__).resolve().parent.parent / "config.example.json").read_text(encoding="utf-8")
    )
    base_cfg["cloud"]["base_url"] = "http://cloud.test/v1"
    base_cfg["cloud"]["api_key"] = "sk-cloud-test"
    base_cfg["cloud"]["model"] = CLOUD_MODEL
    base_cfg["cloud"]["models"] = [CLOUD_MODEL]
    base_cfg["rewrite"]["instruction_file"] = str(inst_path)
    base_cfg["rewrite"]["instruction_files"] = {"rewrite4-": str(inst_path)}
    base_cfg["sse"] = {"heartbeat_interval_s": 0.05, "chunk_size": 100000, "chunk_interval_s": 0}
    base_cfg["protection"]["min_rewrite_chars"] = 20
    base_cfg["locate"]["enabled"] = False
    base_cfg["presets"]["enabled"] = False
    cfg_path.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(config, "LOCAL_PATH", local_cfg_path)
    monkeypatch.setattr(db, "PRIVATE_DIR", db_path.parent)
    monkeypatch.setattr(db, "DB_PATH", db_path)
    runtime.reset_runtime_state(reload_config=True)
    records.init_schema()
    logs.init_schema()

    async def _fake_jev(units):
        return [0.25 for _ in units]

    monkeypatch.setattr(jev, "score_units", _fake_jev)

    with TestClient(main.create_app()) as tc:
        yield tc
    runtime.reset_runtime_state(reload_config=True)


def _patch_httpx(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    transport = httpx.MockTransport(handler)

    def _factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return _REAL_ASYNC_CLIENT(*args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)


def _patch_rewrite_node(monkeypatch: pytest.MonkeyPatch, *, online: bool = True) -> None:
    async def _online():
        if not online:
            return []
        return [nodes.NodeInfo(
            name="local",
            base_url="http://nodea.test/v1",
            models=[REWRITE_MODEL],
            slots=4,
        )]

    monkeypatch.setattr(nodes, "online_nodes", _online)


def test_forward_params_preserves_valid_stream_options(client):
    kept = webcore._forward_params({
        "messages": [{"role": "user", "content": "hi"}],
        "model": COMBO,
        "stream": True,
        "stream_options": {"include_usage": True},
    })
    assert kept["stream_options"] == {"include_usage": True}

    dropped = webcore._forward_params({
        "messages": [{"role": "user", "content": "hi"}],
        "model": COMBO,
        "stream": True,
        "stream_options": {},
    })
    assert "stream_options" not in dropped


def test_stream_cloud_retries_without_stream_options_on_400(
        client, monkeypatch: pytest.MonkeyPatch):
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(payload)
        if "stream_options" in payload:
            return httpx.Response(
                400,
                json={"error": {"message": "Unrecognized request argument: stream_options"}},
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_bytes([
                {"choices": [{"index": 0, "delta": {"content": "你好"}}]},
                {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}},
            ]),
        )

    _patch_httpx(monkeypatch, handler)
    meta: dict = {}
    body, _ = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "hi"}],
        api_key="sk-cloud-test",
        base_url="http://cloud.test/v1",
        model=CLOUD_MODEL,
        meta_out=meta,
    ))
    assert body == "你好"
    assert len(seen_payloads) == 2
    assert seen_payloads[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in seen_payloads[1]
    assert meta["usage"] == {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}


def test_v1_stream_and_non_stream_passthrough_usage(
        client: TestClient, monkeypatch: pytest.MonkeyPatch):
    _patch_rewrite_node(monkeypatch, online=True)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "cloud.test" in url:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_bytes([
                    {
                        "system_fingerprint": "fp_deepseek_v4",
                        "service_tier": "default",
                        "provider": "DeepSeek",
                        "choices": [{"index": 0, "delta": {"reasoning_content": "先想一下"}}],
                    },
                    {"choices": [{"index": 0, "delta": {"content": CLOUD_BODY}}]},
                    {"choices": [], "usage": DEEPSEEK_USAGE},
                ]),
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_bytes([
                {"choices": [{"index": 0, "delta": {"reasoning_content": "改写思考"}}]},
                {"choices": [{"index": 0, "delta": {"content": REWRITTEN_BODY}}]},
                {"choices": [], "usage": {"prompt_tokens": 999, "completion_tokens": 99, "total_tokens": 1098}},
            ]),
        )

    _patch_httpx(monkeypatch, handler)

    r_stream = client.post("/v1/chat/completions", json={
        "model": COMBO,
        "stream": True,
        "messages": [{"role": "user", "content": "续写"}],
    })
    assert r_stream.status_code == 200
    chunks, saw_done = _parse_sse(r_stream.text)
    assert saw_done is True
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"] == DEEPSEEK_USAGE
    assert chunks[-1]["system_fingerprint"] == "fp_deepseek_v4"
    assert chunks[-1]["service_tier"] == "default"
    assert chunks[-1]["provider"] == "DeepSeek"

    r_sync = client.post("/v1/chat/completions", json={
        "model": COMBO,
        "stream": False,
        "messages": [{"role": "user", "content": "续写"}],
    })
    assert r_sync.status_code == 200
    sync_body = r_sync.json()
    assert sync_body["usage"] == DEEPSEEK_USAGE
    assert sync_body["system_fingerprint"] == "fp_deepseek_v4"

    # 显式 include_usage=false 不发 SSE usage chunk
    r_no_usage = client.post("/v1/chat/completions", json={
        "model": COMBO,
        "stream": True,
        "stream_options": {"include_usage": False},
        "messages": [{"role": "user", "content": "续写"}],
    })
    assert r_no_usage.status_code == 200
    no_usage_chunks, saw_done = _parse_sse(r_no_usage.text)
    assert saw_done is True
    assert all("usage" not in c for c in no_usage_chunks)


def test_raw_and_core_apis_emit_rewrite_usage(
        client: TestClient, monkeypatch: pytest.MonkeyPatch):
    _patch_rewrite_node(monkeypatch, online=True)
    node_usage = {
        "prompt_tokens": 300,
        "completion_tokens": 120,
        "total_tokens": 420,
        "prompt_tokens_details": {"cached_tokens": 200},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_bytes([
                {"choices": [{"index": 0, "delta": {"reasoning_content": "想"}}]},
                {"choices": [{"index": 0, "delta": {"content": REWRITTEN_BODY}}]},
                {"choices": [], "usage": node_usage},
            ]),
        )

    _patch_httpx(monkeypatch, handler)

    # /rw/v1 流式与非流式
    r_raw_s = client.post("/rw/v1/chat/completions", json={
        "model": REWRITE_MODEL, "stream": True,
        "messages": [{"role": "user", "content": "提示词"}],
    })
    assert r_raw_s.status_code == 200
    raw_chunks, saw_done = _parse_sse(r_raw_s.text)
    assert saw_done is True
    assert raw_chunks[-1]["choices"] == []
    assert raw_chunks[-1]["usage"] == node_usage

    r_raw_j = client.post("/rw/v1/chat/completions", json={
        "model": REWRITE_MODEL, "stream": False,
        "messages": [{"role": "user", "content": "提示词"}],
    })
    assert r_raw_j.status_code == 200
    assert r_raw_j.json()["usage"] == node_usage

    # /core/v1 流式与非流式
    r_core_s = client.post("/core/v1/chat/completions", json={
        "model": REWRITE_MODEL, "stream": True,
        "messages": [{"role": "user", "content": CLOUD_BODY}],
    })
    assert r_core_s.status_code == 200
    core_chunks, saw_done = _parse_sse(r_core_s.text)
    assert saw_done is True
    assert core_chunks[-1]["choices"] == []
    assert core_chunks[-1]["usage"] == node_usage

    r_core_j = client.post("/core/v1/chat/completions", json={
        "model": REWRITE_MODEL, "stream": False,
        "messages": [{"role": "user", "content": CLOUD_BODY}],
    })
    assert r_core_j.status_code == 200
    assert r_core_j.json()["usage"] == node_usage
