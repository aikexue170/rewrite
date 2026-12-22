"""云端工具调用正文提取与流水线兼容测试（小猫之神 / Transam / 梦鲸等抗截断预设）。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app import cloud, locate, pipeline, tool_calls
from app.context import RequestContext

CLOUD_URL = "https://mock-cloud.invalid/v1"
CLOUD_MODEL = "pg-gemini-4-hydrogen"


def _sse_bytes(events: list[dict | str]) -> bytes:
    lines: list[str] = []
    for ev in events:
        if isinstance(ev, str):
            lines.append(f"data: {ev}\n\n")
        else:
            lines.append(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n")
    return "".join(lines).encode("utf-8")


def _mock_cloud_sse(monkeypatch, events: list[dict | str]):
    raw = _sse_bytes(events)
    captured_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.content:
            captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, content=raw,
                              headers={"content-type": "text/event-stream"})

    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(cloud.httpx, "AsyncClient", factory)
    return captured_payloads


def test_stream_cloud_extracts_soliumbra_reply_streaming_chunks(monkeypatch):
    """小猫之神 soliumbra_reply：分片 SSE 拼装，think_nya 进思考链，game_content 成正文。"""
    args_full = json.dumps({
        "think_nya": "喵呜~ 本喵先好好构思一下夜色里的相遇细节喵！",
        "game_content": "<game>\n<bbs_start>子时初刻</bbs_start>\n夜色沉沉，烛影摇红，她轻轻推开了木门。\n<bbs_end>子时二刻</bbs_end>\n</game>",
    }, ensure_ascii=False)
    part1, part2, part3 = args_full[:30], args_full[30:85], args_full[85:]

    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"reasoning_content": "收到设定啦，这就调用 soliumbra_reply 喵~"}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "type": "function",
             "function": {"name": "soliumbra_reply", "arguments": part1}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"name": "soliumbra_reply", "arguments": part2}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": part3}}
        ]}}]},
        {"usage": {"prompt_tokens": 80000, "completion_tokens": 4768, "total_tokens": 84768}},
        "[DONE]",
    ])

    reasoning: list[str] = []
    meta: dict = {}
    capture = tool_calls.ToolCallCapture()

    async def on_r(txt: str) -> None:
        reasoning.append(txt)

    body, had_cot = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "继续"}],
        api_key="sk-x", base_url=CLOUD_URL, model=CLOUD_MODEL,
        on_reasoning=on_r, meta_out=meta, tool_capture_out=capture,
    ))

    assert had_cot is True
    assert "<game>" in body and "夜色沉沉，烛影摇红" in body
    assert "think_nya" not in body
    full_r = "".join(reasoning)
    assert "这就调用 soliumbra_reply" in full_r
    assert "\n\n喵呜~ 本喵先好好构思" in full_r
    assert meta["usage"]["completion_tokens"] == 4768
    assert len(capture.calls) == 1
    assert capture.calls[0].name == "soliumbra_reply"
    assert capture.used_tool_name == "soliumbra_reply"


def test_stream_cloud_extracts_transam_content_and_missing_index(monkeypatch):
    """Transam transam_content：缺省 index + 重复完整工具名仍能正确拼接。"""
    story = "<ta_plan>简报</ta_plan>\n<ta_zh>秋阳斜斜切进街口，青石板泛起一层薄霜。</ta_zh>\n<UpdateVariable>{}</UpdateVariable>"
    raw_args = json.dumps({"content": story}, ensure_ascii=False)
    mid = len(raw_args) // 2

    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"tool_calls": [
            {"id": "call_ta", "function": {"name": "transam_content", "arguments": raw_args[:mid]}}
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"id": "call_ta", "function": {"name": "transam_content", "arguments": raw_args[mid:]}}
        ]}}]},
        "[DONE]",
    ])

    body, had_cot = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "继续"}],
        api_key="sk-x", base_url=CLOUD_URL, model=CLOUD_MODEL,
    ))
    assert had_cot is False
    assert body == story


def test_stream_cloud_handles_message_fallback_and_dict_arguments(monkeypatch):
    """假流式把整条回复塞在 choice.message.tool_calls 且 arguments 为 dict 时也能提取。"""
    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"message": {"tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "publish_story",
                          "arguments": {"thinking": "先理顺情绪线",
                                        "story": "月色铺满石阶，微风吹动檐下铜铃，发出清脆余响。"}}}
        ]}}]},
        "[DONE]",
    ])

    reasoning: list[str] = []

    async def on_r(txt: str) -> None:
        reasoning.append(txt)

    body, had_cot = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "写一段"}],
        api_key="sk-x", base_url=CLOUD_URL, model=CLOUD_MODEL,
        on_reasoning=on_r,
    ))
    assert had_cot is True
    assert "".join(reasoning) == "先理顺情绪线"
    assert "月色铺满石阶" in body


def test_stream_cloud_recovers_truncated_tool_call_json(monkeypatch):
    """上游截断导致 tool_calls.arguments JSON 未闭合时，仍能容错恢复已生成正文。"""
    truncated = (
        r'{"think_nya": "构思完毕喵", '
        r'"game_content": "第一段\n\u4f60\u597d\uD83D\uDE00，窗外雨声淅沥，灯火微晃'
    )
    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "soliumbra_reply", "arguments": truncated}}
        ]}}]},
        "[DONE]",
    ])

    reasoning: list[str] = []

    async def on_r(txt: str) -> None:
        reasoning.append(txt)

    body, had_cot = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "继续"}],
        api_key="sk-x", base_url=CLOUD_URL, model=CLOUD_MODEL,
        on_reasoning=on_r,
    ))
    assert had_cot is True
    assert "".join(reasoning) == "构思完毕喵"
    assert body == "第一段\n你好😀，窗外雨声淅沥，灯火微晃"


def test_stream_cloud_legacy_function_call(monkeypatch):
    """旧版 OpenAI delta.function_call 格式也能提取。"""
    args = json.dumps({"reply": "长风掠过山脊，松涛阵阵，远处炊烟袅袅升起。"}, ensure_ascii=False)
    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"function_call": {"name": "submit_reply", "arguments": args[:18]}}}]},
        {"choices": [{"delta": {"function_call": {"arguments": args[18:]}}}]},
        "[DONE]",
    ])

    body, had_cot = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "继续"}],
        api_key="sk-x", base_url=CLOUD_URL, model=CLOUD_MODEL,
    ))
    assert had_cot is False
    assert "长风掠过山脊" in body


def test_stream_cloud_short_preamble_replaced_by_large_tool_body(monkeypatch):
    """content 里只有极短过渡语、真正几百字正文在 tool_calls 里时，过渡语移入思考链并用工具正文。"""
    long_story = "深秋的夜风卷起落叶，敲打在半掩的窗棂上。" * 15
    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"content": "收到啦喵！这就调用工具："}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {
                "name": "soliumbra_reply",
                "arguments": json.dumps({"game_content": long_story}, ensure_ascii=False),
            }}
        ]}}]},
        "[DONE]",
    ])

    reasoning: list[str] = []

    async def on_r(txt: str) -> None:
        reasoning.append(txt)

    body, had_cot = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "继续"}],
        api_key="sk-x", base_url=CLOUD_URL, model=CLOUD_MODEL,
        on_reasoning=on_r,
    ))
    assert had_cot is True
    assert "收到啦喵！这就调用工具：" in "".join(reasoning)
    assert body == long_story


def test_stream_cloud_keeps_real_content_when_auxiliary_tool_also_present(monkeypatch):
    """content 已有完整正文时，不应用附带的辅助工具覆盖正文。"""
    real_story = "青石巷口灯笼轻晃，雨滴沿着瓦檐连成细线，路人撑伞匆匆走过，石阶上倒映出暖黄的光晕，远处酒肆隐约传来几声谈笑与碰杯轻响，夜色温柔而安静。" * 2
    capture = tool_calls.ToolCallCapture()
    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"content": real_story}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {
                "name": "update_memory",
                "arguments": json.dumps({"content": "备忘：下雨了"}, ensure_ascii=False),
            }}
        ]}}]},
        "[DONE]",
    ])

    body, had_cot = asyncio.run(cloud.stream_cloud(
        [{"role": "user", "content": "继续"}],
        api_key="sk-x", base_url=CLOUD_URL, model=CLOUD_MODEL,
        tool_capture_out=capture,
    ))
    assert had_cot is False
    assert body == real_story
    assert len(capture.calls) == 1
    assert capture.used_tool_name == ""


def test_extract_body_ignores_non_story_query_tools():
    """查询类工具（context / fetch_latest_draft_input）不得被误判为正文。"""
    tcs = [
        {"id": "c1", "name": "context", "arguments": json.dumps({"query": "sync"})},
        {"id": "c2", "name": "fetch_latest_draft_input",
         "arguments": json.dumps({"slot": "latest", "format": "json"})},
    ]
    res = tool_calls.extract_from_tool_calls(tcs)
    assert res == tool_calls.ToolCallExtraction()


def test_extract_body_unknown_schema_fallback():
    """未知工具名 + 未知字段名：兜底取最长的非元信息长文本，思考类字段进 thinking。"""
    prose = "寒梅初绽，积雪压枝，庭院中万籁俱寂，只听得炭盆里偶尔爆出一点轻响。"
    tcs = [{"id": "c1", "name": "custom_novel_deliver", "arguments": json.dumps({
        "status": "ok",
        "inner_thought": "这段要写得清冷一些",
        "episode_markdown": prose,
    }, ensure_ascii=False)}]
    before = [dict(x) for x in tcs]
    res = tool_calls.extract_from_tool_calls(tcs)
    assert res.body == prose
    assert res.thinking == "这段要写得清冷一些"
    assert res.tool_name == "custom_novel_deliver"
    assert res.source_index == 0
    assert tcs == before  # 纯函数，不修改入参


def test_pipeline_run_e2e_with_soliumbra_tool_call(monkeypatch):
    """端到端：pipeline.run 收到 soliumbra_reply 工具调用后正常定位、改写并记 trace。"""
    prose = "夜色沉沉，月华如水。你推开西厢房门，屋内红烛轻摇，空气里弥漫着淡淡的檀香。" * 3
    game_content = f"<game>\n<bbs_start>子时初</bbs_start>\n{prose}\n<bbs_end>子时二</bbs_end>\n</game>"

    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"reasoning_content": "本喵这就调工具喵~"}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_s1", "function": {
                "name": "soliumbra_reply",
                "arguments": json.dumps({
                    "think_nya": "认真构思细节喵！",
                    "game_content": game_content,
                }, ensure_ascii=False),
            }}
        ]}}]},
        "[DONE]",
    ])

    async def fake_locate(text: str):
        begin = text.index(prose)
        end = begin + len(prose)
        return locate.LocateResult(status="ok", begin=begin, end=end)

    async def fake_process_body(body, had_cot, *, ctx, emit, on_marked=None,
                                rewrite_model=None, plan=None, locator=None):
        assert body == game_content
        assert had_cot is True
        assert plan is not None and not plan.skipped
        await emit("content", body.replace("月华如水", "月色清冷"))
        return {"chars_in": len(body), "chars_out": len(body), "skipped": False}

    monkeypatch.setattr(pipeline.locate, "is_enabled", lambda: True)
    monkeypatch.setattr(pipeline.locate, "locate", fake_locate)
    monkeypatch.setattr(pipeline, "_process_body", fake_process_body)

    ctx = RequestContext(
        user={"id": "u1", "name": "bai4ye4."},
        cloud_model=CLOUD_MODEL,
        rewrite_model="rewrite4",
        cloud_key="sk-test",
        cloud_base_url=CLOUD_URL,
        source="st_api",
    )
    events: list[tuple[str, str]] = []

    async def emit(kind: str, text: str) -> None:
        events.append((kind, text))

    asyncio.run(pipeline.run(ctx, [{"role": "user", "content": "继续"}], {}, emit))

    reasoning_text = "".join(t for k, t in events if k == "reasoning")
    content_text = "".join(t for k, t in events if k == "content")
    assert "本喵这就调工具喵~" in reasoning_text
    assert "认真构思细节喵！" in reasoning_text
    assert "月色清冷" in content_text
    assert "<bbs_start>子时初</bbs_start>" in content_text
    assert ctx.trace["body_from_tool_call"] == "soliumbra_reply"
    assert ctx.trace["cloud_tool_calls"][0]["name"] == "soliumbra_reply"


def test_pipeline_run_non_story_tool_call_raises_clear_error(monkeypatch):
    """云端只调用非正文查询工具（如 context）时，报错明确指出工具名。"""
    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c0", "function": {
                "name": "context", "arguments": json.dumps({"query": "sync"}),
            }}
        ]}}]},
        "[DONE]",
    ])

    ctx = RequestContext(
        user={"id": "u1", "name": "bai4ye4."},
        cloud_model=CLOUD_MODEL,
        rewrite_model="rewrite4",
        cloud_key="sk-test",
        cloud_base_url=CLOUD_URL,
        source="st_api",
    )

    async def emit(kind: str, text: str) -> None:
        pass

    with pytest.raises(RuntimeError, match="云端模型没有返回正文（仅返回工具调用：context）"):
        asyncio.run(pipeline.run(ctx, [{"role": "user", "content": "继续"}], {}, emit))
    assert ctx.trace["cloud_tool_calls"] == [{"name": "context", "chars": 17}]
    assert "body_from_tool_call" not in ctx.trace


def test_extract_prefers_known_body_key_over_fallback_and_keeps_purity():
    """多个工具调用并存时，明确正文字段优先于未知兜底字段，且全程无入参变异。"""
    calls = [
        tool_calls.ToolCall(
            id="c0", name="log_event",
            arguments=json.dumps({"note": "这是一段很长的日志备注，但字段名不是明确正文字段，超过二十个字符。"}, ensure_ascii=False),
        ),
        tool_calls.ToolCall(
            id="c1", name="soliumbra_reply",
            arguments=json.dumps({"think_nya": "构思喵", "game_content": "短却明确的正文内容。"}, ensure_ascii=False),
        ),
    ]
    res = tool_calls.extract_from_tool_calls(calls)
    assert res.tool_name == "soliumbra_reply"
    assert res.source_index == 1
    assert res.body == "短却明确的正文内容。"
    assert res.thinking == "构思喵"

    resolved = tool_calls.resolve_cloud_output("", calls)
    assert resolved.body == "短却明确的正文内容。"
    assert resolved.extra_reasoning == ("构思喵",)
    assert resolved.used_tool_name == "soliumbra_reply"


def test_pipeline_run_regex_mode_with_soliumbra_tool_call(monkeypatch):
    """默认正则模式（locate 关闭）下，tool_calls 正文与思考同样正常走完流水线。"""
    prose = "深秋的夜风卷起檐下铜铃，微光洒在石阶上，她轻轻拢了拢外衫。" * 4
    game_content = f"<game>\n{prose}\n</game>"

    _mock_cloud_sse(monkeypatch, [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_r1", "function": {
                "name": "soliumbra_reply",
                "arguments": json.dumps({
                    "think_nya": "正则模式构思喵！",
                    "game_content": game_content,
                }, ensure_ascii=False),
            }}
        ]}}]},
        "[DONE]",
    ])

    async def fake_process_body(body, had_cot, *, ctx, emit, on_marked=None,
                                rewrite_model=None, plan=None, locator=None):
        assert body == game_content
        assert had_cot is True
        await emit("content", body.replace("铜铃", "风铃"))
        return {"chars_in": len(body), "chars_out": len(body), "skipped": False}

    monkeypatch.setattr(pipeline.locate, "is_enabled", lambda: False)
    monkeypatch.setattr(pipeline, "_process_body", fake_process_body)

    ctx = RequestContext(
        user={"id": "local", "name": "local"},
        cloud_model=CLOUD_MODEL,
        rewrite_model="rewrite4-flash/中温",
        cloud_key="sk-test",
        cloud_base_url=CLOUD_URL,
        source="st_api",
    )
    events: list[tuple[str, str]] = []

    async def emit(kind: str, text: str) -> None:
        events.append((kind, text))

    asyncio.run(pipeline.run(ctx, [{"role": "user", "content": "继续"}], {}, emit))
    assert "正则模式构思喵！" in "".join(t for k, t in events if k == "reasoning")
    assert "风铃" in "".join(t for k, t in events if k == "content")
    assert ctx.trace["body_from_tool_call"] == "soliumbra_reply"


def test_forward_params_tool_declarations_default_and_opt_out(monkeypatch):
    """默认透传 tools/tool_choice，清理空 tools=[]；配 drop_tool_params=true 时丢弃。"""
    from app import config as cfg_mod, webcore

    base = {
        "messages": [], "model": "x", "stream": True, "temperature": 0.9,
        "tools": [{"type": "function", "function": {"name": "soliumbra_reply"}}],
        "tool_choice": {"type": "function", "function": {"name": "soliumbra_reply"}},
        "parallel_tool_calls": False,
    }
    forwarded = webcore._forward_params(base)
    assert forwarded["tools"] == base["tools"]
    assert forwarded["tool_choice"] == base["tool_choice"]
    assert forwarded["parallel_tool_calls"] is False

    cleaned = webcore._forward_params({**base, "tools": []})
    assert "tools" not in cleaned
    assert "tool_choice" not in cleaned
    assert "parallel_tool_calls" not in cleaned

    orig_get = cfg_mod.get
    monkeypatch.setattr(cfg_mod, "get", lambda k, d=None: True if k == "cloud.drop_tool_params" else orig_get(k, d))
    dropped = webcore._forward_params(base)
    assert "tools" not in dropped
    assert "tool_choice" not in dropped
    assert "parallel_tool_calls" not in dropped
