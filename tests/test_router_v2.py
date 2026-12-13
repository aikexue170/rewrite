"""薯饼路由器 v2 单用户全量版纯 CPU 测试（不加载任何模型、不发外网请求）。"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import (cloud, config, db, jev, locate, logs, main, models, nodes,
                 pipeline, records, rewrite, runtime)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离配置文件与 SQLite 库，绝不触碰真实配置与真实数据。"""
    cfg_path = tmp_path / "config.json"
    local_path = tmp_path / "config.local.json"
    db_path = tmp_path / "var" / "private" / "site.db"

    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(config, "LOCAL_PATH", local_path)
    monkeypatch.setattr(db, "PRIVATE_DIR", db_path.parent)
    monkeypatch.setattr(db, "DB_PATH", db_path)

    cfg_path.write_text(
        '{"cloud": {"base_url": "https://api.example.com/v1", "api_key": "sk-test-12345678", '
        '"model": "deepseek-v4-pro", "fallback_models": ["deepseek-v4-pro", "deepseek-flash"]}, '
        '"rewrite": {"base_url": "http://127.0.0.1:8080/v1", "model": "rewrite3-shorter-4B"}, '
        '"locate": {"enabled": false, "base_url": "http://127.0.0.1:8894", "fallback_to_regex": true}, '
        '"protection": {"enabled": true, "min_rewrite_chars": 20}}',
        encoding="utf-8",
    )
    runtime.reset_runtime_state(reload_config=True)
    records.init_schema()
    logs.init_schema()
    yield tmp_path
    runtime.reset_runtime_state(reload_config=True)


def test_legacy_single_node_compat(isolated_env):
    """未配置 rewrite_nodes 时，自动兼容旧版 rewrite.base_url + rewrite.model。"""
    cfg_nodes = nodes.configured_nodes()
    assert len(cfg_nodes) == 1
    assert cfg_nodes[0].name == "local"
    assert cfg_nodes[0].base_url == "http://127.0.0.1:8080/v1"
    assert cfg_nodes[0].models == ["rewrite3-shorter-4B"]


def test_st_model_resolution(isolated_env):
    """/v1 沿用现版本云端模型名习惯，同时兼容 OpenRouter 与 cloud/rewrite 组合。"""
    known = ["rewrite3-shorter-4B", "rewrite3-27B"]
    assert models.resolve_st_model("deepseek-v4-pro", known) == ("deepseek-v4-pro", None)
    assert models.resolve_st_model("deepseek/deepseek-r1", known) == ("deepseek/deepseek-r1", None)
    assert models.resolve_st_model("deepseek-v4-pro/rewrite3-27B", known) == (
        "deepseek-v4-pro", "rewrite3-27B"
    )
    assert models.resolve_st_model(None, known) == ("deepseek-v4-pro", None)


def test_pages_no_login_required(isolated_env, monkeypatch: pytest.MonkeyPatch):
    """单用户版全部网页和状态接口免登录直接访问。"""
    async def fake_online():
        return [nodes.NodeInfo("local", "http://127.0.0.1:8080/v1",
                               ["rewrite3-shorter-4B"], slots=4)]

    async def fake_jev_health(timeout=2.0):
        return True, "ok"

    monkeypatch.setattr(nodes, "online_nodes", fake_online)
    monkeypatch.setattr(jev, "health", fake_jev_health)

    client = TestClient(main.create_app())
    for path in ("/", "/keys", "/tutorial", "/admin/logs", "/health",
                 "/api/info", "/api/admin/status"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} failed: {resp.status_code}"

    status_data = client.get("/api/admin/status").json()
    assert status_data["locate"]["enabled"] is False
    assert status_data["locate"]["mode"] == "regex"


def test_default_regex_vs_optional_locate_and_fallback(
    isolated_env, monkeypatch: pytest.MonkeyPatch
):
    """验证：1) 默认走正则；2) 开 locate 走模型；3) locate 故障自动回退正则。"""
    sample_reply = (
        "窗外的雨淅淅沥沥地下了一整夜，老旧的木门在风里吱呀作响，林沉推开椅子站起身，把桌上的油灯拧暗了些。\n\n"
        "<StatusBar>HP: 100</StatusBar>"
    )

    async def fake_stream_cloud(messages, **kwargs):
        return sample_reply, False

    async def fake_score_units(units):
        return [0.25 for _ in units]

    async def fake_online():
        return [nodes.NodeInfo("local", "http://127.0.0.1:8080/v1",
                               ["rewrite3-shorter-4B"], slots=4)]

    async def fake_rewrite(prompt, **kwargs):
        on_content = kwargs.get("on_content")
        text = "雨下了一整夜，林沉起身拧暗了油灯。"
        if on_content:
            await on_content(text)
        return text

    monkeypatch.setattr(cloud, "stream_cloud", fake_stream_cloud)
    monkeypatch.setattr(jev, "score_units", fake_score_units)
    monkeypatch.setattr(nodes, "online_nodes", fake_online)
    monkeypatch.setattr(rewrite, "stream_rewrite", fake_rewrite)

    # 1) 默认正则模式：不调用 locate.locate
    locate_called = {"n": 0}

    async def spy_locate(text, **kwargs):
        locate_called["n"] += 1
        return locate.LocateResult(status="ok", begin=0, end=52)

    monkeypatch.setattr(locate, "locate", spy_locate)

    async def run_once():
        out: list[str] = []

        async def emit(kind: str, piece: str):
            if kind == "content":
                out.append(piece)

        ctx = await main.create_app() if False else None
        from app.context import build_context
        ctx = await build_context(cloud_model="deepseek-v4-pro")
        stats = await pipeline.run(ctx, [{"role": "user", "content": "hi"}], {}, emit)
        return "".join(out), stats, ctx.trace

    body1, stats1, trace1 = asyncio.run(run_once())
    assert locate_called["n"] == 0
    assert trace1.get("locate_mode") == "regex"
    assert "<StatusBar>HP: 100</StatusBar>" in body1
    assert "雨下了一整夜" in body1

    # 2) 开启 locate 模式：调用 locate.locate
    config.save_local({"locate": {"enabled": True, "fallback_to_regex": True}})
    body2, stats2, trace2 = asyncio.run(run_once())
    assert locate_called["n"] == 1
    assert "locate" in trace2
    assert "雨下了一整夜" in body2

    # 3) locate 服务报错 + fallback_to_regex=true：自动回退正则，依然成功改文
    async def err_locate(text, **kwargs):
        return locate.LocateResult(status="error", reason="connection refused")

    monkeypatch.setattr(locate, "locate", err_locate)
    body3, stats3, trace3 = asyncio.run(run_once())
    assert trace3.get("locate_fallback") == "regex"
    assert stats3["rewritten"] >= 1
    assert "<StatusBar>HP: 100</StatusBar>" in body3
    assert "雨下了一整夜" in body3


def test_three_openai_endpoints_and_settings_api(
    isolated_env, monkeypatch: pytest.MonkeyPatch
):
    """验证 /v1、/rw/v1、/core/v1 三套免鉴权接口与设置保存接口。"""
    async def fake_online():
        return [nodes.NodeInfo("local", "http://127.0.0.1:8080/v1",
                               ["rewrite3-shorter-4B"], slots=4)]

    async def fake_cloud_models(api_key=None, base_url=None, model_list=None):
        return ["deepseek-v4-pro", "deepseek-flash"]

    async def fake_score_units(units):
        return [0.2 for _ in units]

    async def fake_rewrite(prompt, **kwargs):
        on_content = kwargs.get("on_content")
        text = "改写完成的正文内容。"
        if on_content:
            await on_content(text)
        return text

    monkeypatch.setattr(nodes, "online_nodes", fake_online)
    monkeypatch.setattr(models, "cloud_models", fake_cloud_models)
    monkeypatch.setattr(jev, "score_units", fake_score_units)
    monkeypatch.setattr(rewrite, "stream_rewrite", fake_rewrite)

    client = TestClient(main.create_app())

    # /v1/models 与公益站同步，暴露「云端模型 × 在线改写模型」组合名
    r_v1 = client.get("/v1/models")
    assert r_v1.status_code == 200
    assert [m["id"] for m in r_v1.json()["data"]] == [
        "deepseek-v4-pro/rewrite3-shorter-4B",
        "deepseek-flash/rewrite3-shorter-4B",
    ]

    # /rw/v1/models 与 /core/v1/models 暴露改写模型
    assert [m["id"] for m in client.get("/rw/v1/models").json()["data"]] == ["rewrite3-shorter-4B"]
    assert [m["id"] for m in client.get("/core/v1/models").json()["data"]] == ["rewrite3-shorter-4B"]

    # /rw/v1/chat/completions 免鉴权
    r_raw = client.post("/rw/v1/chat/completions", json={
        "model": "rewrite3-shorter-4B",
        "messages": [{"role": "user", "content": "测试裸提示词"}],
        "stream": False,
    })
    assert r_raw.status_code == 200
    assert r_raw.json()["choices"][0]["message"]["content"] == "改写完成的正文内容。"

    # /core/v1/chat/completions 免鉴权
    r_core = client.post("/core/v1/chat/completions", json={
        "model": "rewrite3-shorter-4B",
        "messages": [{"role": "user", "content": "这是一段超过二十个字的小说原文内容，用来测试原文直改接口是否正常工作。"}],
        "stream": False,
    })
    assert r_core.status_code == 200
    assert "改写完成的正文内容。" in r_core.json()["choices"][0]["message"]["content"]

    # locate 设置保存接口
    r_loc = client.post("/api/locate-settings", json={
        "enabled": True,
        "base_url": "http://127.0.0.1:8894",
        "fallback_to_regex": True,
    })
    assert r_loc.status_code == 200
    assert r_loc.json()["enabled"] is True
    assert locate.is_enabled() is True
