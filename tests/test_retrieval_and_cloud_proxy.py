"""本地 Embedding / Rerank、纯云端直通 /cloud/v1 与 CORS 单测（纯 CPU / mock）。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, db, embed, logs, main, nodes, records, rerank, runtime

_REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture()
def router_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.json"
    local_path = tmp_path / "config.local.json"
    db_path = tmp_path / "var" / "private" / "router.db"

    base_cfg = json.loads(
        (Path(__file__).resolve().parent.parent / "config.example.json").read_text(encoding="utf-8")
    )
    base_cfg["cloud"]["base_url"] = "http://cloud.test/v1"
    base_cfg["cloud"]["api_key"] = "sk-local-cloud-secret"
    base_cfg["cloud"]["models"] = ["deepseek-flash", "deepseek-v4-pro"]
    base_cfg["embed"]["enabled"] = True
    base_cfg["embed"]["base_url"] = "http://embed.test:8895"
    base_cfg["rerank"]["enabled"] = True
    base_cfg["rerank"]["base_url"] = "http://rerank.test:8896"
    cfg_path.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(config, "LOCAL_PATH", local_path)
    monkeypatch.setattr(db, "PRIVATE_DIR", db_path.parent)
    monkeypatch.setattr(db, "DB_PATH", db_path)
    runtime.reset_runtime_state(reload_config=True)
    records.init_schema()
    logs.init_schema()
    yield tmp_path
    runtime.reset_runtime_state(reload_config=True)


def _mock_httpx(monkeypatch: pytest.MonkeyPatch, handler):
    transport = httpx.MockTransport(handler)

    def _factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return _REAL_ASYNC_CLIENT(*args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)


def test_cors_preflight_on_v1_and_cloud_v1(router_env):
    client = TestClient(main.create_app())
    for path in ("/v1/models", "/v1/embeddings", "/v1/rerank", "/cloud/v1/chat/completions"):
        resp = client.options(
            path,
            headers={
                "Origin": "http://127.0.0.1:8000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type",
            },
        )
        assert resp.status_code == 204
        assert resp.headers.get("access-control-allow-origin") == "*"


def test_v1_models_exposes_standalone_embed_and_rerank_and_endpoints_work(
        router_env, monkeypatch: pytest.MonkeyPatch):
    async def fake_online():
        return [nodes.NodeInfo(
            "local", "http://127.0.0.1:8080/v1",
            ["rewrite4-flash/中温", "rewrite4-flash/低温"], slots=4,
        )]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "embed.test" and request.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "model": "bge-m3", "dim": 1024})
        if request.url.host == "embed.test" and request.url.path == "/v1/embeddings":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={
                "object": "list",
                "model": body["model"],
                "data": [{"object": "embedding", "index": i, "embedding": [0.1, 0.2]}
                         for i in range(len(body["input"]))],
                "usage": {"prompt_tokens": 6, "total_tokens": 6},
            })
        if request.url.host == "rerank.test" and request.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "model": "qwen3-reranker-4b"})
        if request.url.host == "rerank.test" and request.url.path == "/v1/rerank":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={
                "model": body["model"],
                "results": [
                    {"index": 1, "relevance_score": 0.92, "document": {"text": body["documents"][1]}},
                    {"index": 0, "relevance_score": 0.11, "document": {"text": body["documents"][0]}},
                ],
            })
        return httpx.Response(404)

    monkeypatch.setattr(nodes, "online_nodes", fake_online)
    _mock_httpx(monkeypatch, handler)
    client = TestClient(main.create_app())

    r_models = client.get("/v1/models")
    assert r_models.status_code == 200
    ids = [item["id"] for item in r_models.json()["data"]]
    assert "bge-m3" in ids
    assert "qwen3-reranker-4b" in ids
    assert not any("bge-m3/" in m or "/bge-m3" in m for m in ids)
    assert not any("qwen3-reranker-4b/" in m or "/qwen3-reranker-4b" in m for m in ids)

    r_emb = client.post("/v1/embeddings", json={"model": "bge-m3", "input": ["测试1", "测试2"]})
    assert r_emb.status_code == 200
    assert len(r_emb.json()["data"]) == 2

    r_rr = client.post("/v1/rerank", json={
        "model": "qwen3-reranker-4b",
        "query": "旧档案室",
        "documents": ["无关文本", "城西旧档案室铜徽章"],
        "top_n": 2,
    })
    assert r_rr.status_code == 200
    assert r_rr.json()["results"][0]["index"] == 1

    # 误把嵌入/重排模型发给 chat/completions 时给出清晰 400 提示
    assert client.post("/v1/chat/completions", json={
        "model": "bge-m3", "messages": [{"role": "user", "content": "hi"}],
    }).status_code == 400


def test_cloud_v1_models_and_passthrough_json_and_stream(
        router_env, monkeypatch: pytest.MonkeyPatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers.get("authorization") == "Bearer sk-local-cloud-secret"
        payload = json.loads(request.content.decode("utf-8"))
        seen.append(payload)
        if payload.get("stream"):
            sse_bytes = (
                'data: {"id":"cmpl-s1","choices":[{"delta":{"content":"<recall>AM0001</recall>"}}]}\n\n'
                'data: [DONE]\n\n'
            ).encode("utf-8")
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=sse_bytes)
        return httpx.Response(200, json={
            "id": "cmpl-ns1",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": '{"ok": true}'},
                "finish_reason": "stop",
            }],
        })

    _mock_httpx(monkeypatch, handler)
    client = TestClient(main.create_app())

    r_models = client.get("/cloud/v1/models")
    assert r_models.status_code == 200
    assert [m["id"] for m in r_models.json()["data"]] == ["deepseek-flash", "deepseek-v4-pro"]

    # 非流式：原样透传 response_format / thinking / max_tokens
    r_ns = client.post("/cloud/v1/chat/completions", json={
        "model": "deepseek-flash",
        "stream": False,
        "max_tokens": 512,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": "填表"}],
    })
    assert r_ns.status_code == 200
    assert json.loads(r_ns.json()["choices"][0]["message"]["content"]) == {"ok": True}
    assert seen[0]["response_format"] == {"type": "json_object"}
    assert seen[0]["thinking"] == {"type": "disabled"}
    assert seen[0]["max_tokens"] == 512

    # 流式：原样透传 SSE
    r_s = client.post("/cloud/v1/chat/completions", json={
        "model": "deepseek-flash",
        "stream": True,
        "messages": [{"role": "user", "content": "召回"}],
    })
    assert r_s.status_code == 200
    assert "<recall>AM0001</recall>" in r_s.text

    # 误传改写组合名到 /cloud/v1 → 400 提示
    r_bad = client.post("/cloud/v1/chat/completions", json={
        "model": "deepseek-flash/rewrite4-flash/低温",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r_bad.status_code == 400
    assert "/v1" in r_bad.json()["error"]["message"]
