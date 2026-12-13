"""验证与 revnovel 公益站同步的核心特性及冗余清理。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, jev, logs, main, models, nodes, records, rewrite, runtime


@pytest.fixture()
def synced_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.json"
    local_cfg_path = tmp_path / "config.local.json"
    db_path = tmp_path / "var" / "private" / "router.db"
    inst_path = tmp_path / "INSTRUCTION.txt"
    inst_path.write_text("官方默认提示词：\n\n", encoding="utf-8")

    base_cfg = json.loads(
        (Path(__file__).resolve().parent.parent / "config.example.json").read_text(encoding="utf-8")
    )
    base_cfg["rewrite"]["instruction_file"] = str(inst_path)
    base_cfg["rewrite"]["instruction_files"] = {"rewrite4-": str(inst_path)}
    cfg_path.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(config, "LOCAL_PATH", local_cfg_path)
    monkeypatch.setattr(db, "PRIVATE_DIR", db_path.parent)
    monkeypatch.setattr(db, "DB_PATH", db_path)
    runtime.reset_runtime_state(reload_config=True)
    records.init_schema()
    logs.init_schema()
    yield tmp_path
    runtime.reset_runtime_state(reload_config=True)


def test_redundant_maintenance_and_notices_removed(synced_env):
    """确认维护模式、优雅重启与北棱炼丹提示已清理。"""
    client = TestClient(main.create_app())
    assert client.post("/api/admin/maintenance", json={"enabled": True}).status_code == 404
    assert client.post("/api/admin/restart", json={}).status_code == 404

    r_status = client.get("/api/admin/status")
    assert r_status.status_code == 200
    assert "draining" not in r_status.json()

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "炼丹" not in r_home.text
    assert 'id="advancedModal"' in r_home.text
    assert 'id="jumpBottomBtn"' in r_home.text
    assert 'id="defaultInstructionsData"' in r_home.text


def test_temperature_tiers_and_preset_payload(synced_env):
    """验证三档温度模型解析、组合拆分与 _payload 预设参数。"""
    assert models.is_tiered_rewrite_model("rewrite4-flash/低温")
    assert models.is_tiered_rewrite_model("rewrite4-flash/中温")
    assert models.is_tiered_rewrite_model("rewrite4-flash/高温")
    assert not models.is_tiered_rewrite_model("deepseek-v4-pro/rewrite4-flash/中温")

    assert models.parse_combo("deepseek-v4-pro/rewrite4-flash/高温") == (
        "deepseek-v4-pro", "rewrite4-flash/高温"
    )
    assert models.parse_combo("openai/gpt-5/rewrite4-flash/低温") == (
        "openai/gpt-5", "rewrite4-flash/低温"
    )
    assert models.resolve_st_model("deepseek-v4-pro/rewrite4-flash/低温") == (
        "deepseek-v4-pro", "rewrite4-flash/低温"
    )
    # 兼容不带后缀的裸云端模型名
    assert models.resolve_st_model("deepseek-v4-pro") == ("deepseek-v4-pro", None)

    low_body = rewrite._payload("prompt", None, None, model="rewrite4-flash/低温")
    assert low_body["model"] == "rewrite4-flash"
    assert low_body["temperature"] == 0.88
    assert low_body["min_p"] == 0.08
    assert low_body["top_p"] == 1.0
    assert low_body["top_k"] == -1
    assert low_body["repetition_penalty"] == 1.0
    assert low_body["skip_special_tokens"] is False

    high_body = rewrite._payload("prompt", None, None, model="rewrite4-flash/高温")
    assert high_body["model"] == "rewrite4-flash"
    assert high_body["temperature"] == 1.08
    assert high_body["min_p"] == 0.07


def test_tiered_core_api_and_custom_prompt_web_api(synced_env, monkeypatch: pytest.MonkeyPatch):
    """验证 /core/v1 接受温度档位模型名，以及 /api/rewrite 支持自定义提示词与关闭 JEV。"""
    captured: list[dict] = []
    jev_calls = 0

    async def fake_online():
        return [nodes.NodeInfo(
            "local", "http://127.0.0.1:8080/v1",
            ["rewrite4-flash/中温", "rewrite4-flash/低温", "rewrite4-flash/高温", "rewrite4-flash"],
            slots=4,
        )]

    async def fake_score_units(units):
        nonlocal jev_calls
        jev_calls += 1
        return [0.3 for _ in units]

    async def fake_rewrite(prompt, **kwargs):
        captured.append({"prompt": prompt, "model": kwargs.get("model")})
        on_content = kwargs.get("on_content")
        out = "改写完成的正文内容。"
        if on_content:
            await on_content(out)
        return out

    monkeypatch.setattr(nodes, "online_nodes", fake_online)
    monkeypatch.setattr(jev, "score_units", fake_score_units)
    monkeypatch.setattr(rewrite, "stream_rewrite", fake_rewrite)

    client = TestClient(main.create_app())

    # 1. /core/v1 允许带 /高温 温度档位后缀
    body_text = "雨丝斜斜落下，街道一片安静。他推开门走进店里，顺手把湿透的伞靠在墙边，低头看了看表。" * 2
    r_core = client.post("/core/v1/chat/completions", json={
        "model": "rewrite4-flash/高温",
        "stream": False,
        "messages": [{"role": "user", "content": body_text}],
    })
    assert r_core.status_code == 200
    assert captured[-1]["model"] == "rewrite4-flash/高温"
    assert jev_calls == 1

    # 2. 网页 /api/rewrite 自定义提示词 + 关闭 JEV
    r_web = client.post("/api/rewrite", json={
        "model": "rewrite4-flash/低温",
        "text": body_text,
        "instruction": "只改对话节奏，其余尽量不动。",
        "use_jev": False,
    })
    assert r_web.status_code == 200
    assert jev_calls == 1  # 未再次触发 JEV
    assert captured[-1]["model"] == "rewrite4-flash/低温"
    assert captured[-1]["prompt"].startswith("只改对话节奏，其余尽量不动。\n\n")
    assert "【" not in captured[-1]["prompt"]
