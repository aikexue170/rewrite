"""splitter / sentences 原位偏移回填与三明治插卡跳过测试。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import jev, locate, pipeline, sentences, splitter  # noqa: E402


def test_segment_with_spans_matches_segment_lines_exactly():
    text = (
        "第一章 初见\n\n"
        "“哦。”\n"
        "“到了。”她推开木门，屋里只亮着一盏旧台灯。\n\n"
        "  风从廊下吹过来。  窗帘微微鼓起。\n"
        "“别动。”\n"
        "他低声说了一句，脚步放得很轻，生怕惊扰了什么。\n"
    )
    legacy = sentences.segment_lines(text.split("\n"), stem="")
    with_spans = sentences.segment_with_spans(text, stem="")
    assert [(p, u) for p, u, _ in with_spans] == legacy
    # Every end_offset lands right after a non-whitespace character inside text
    for _, _, end_pos in with_spans:
        assert 0 < end_pos <= len(text)
        assert not text[end_pos - 1].isspace()


def test_build_marked_preserves_blank_lines_short_dialogue_and_headings():
    text = (
        "第一章 初见\n\n"
        "“哦。”\n"
        "“到了。”她推开木门，屋里只亮着一盏旧台灯。\n\n"
        "他嘴角勾起一抹三分凉薄、四分漫不经心的弧度。\n"
    )
    units = splitter.extract_prose_units(text)
    assert len(units) == 2
    marked = splitter.build_marked(text, [0.032, 0.710])
    expected = (
        "第一章 初见\n\n"
        "“哦。”\n"
        "“到了。”她推开木门，屋里只亮着一盏旧台灯。【0.032】\n\n"
        "他嘴角勾起一抹三分凉薄、四分漫不经心的弧度。【0.710】\n"
    )
    assert marked == expected


def test_sandwich_card_excluded_from_jev_and_preserved_verbatim(monkeypatch):
    prose1 = (
        "“哦。”\n"
        "“到了。”她轻轻推开了那扇吱呀作响的旧木门，屋里只亮着一盏昏黄的台灯。"
    )
    card = (
        "\n\n<details>\n"
        "<summary>角色状态</summary>\n"
        "地点：旧屋 | 好感度：60 | 心情：警惕\n"
        "</details>\n\n"
    )
    prose2 = "他嘴角勾起一抹三分凉薄、四分漫不经心的弧度，眼神像手术刀一样精准地剖析着她的灵魂。"
    full = "<think>\n构思剧情\n</think>\n" + prose1 + card + prose2 + "\n```status\n时间：深夜\n```"

    s1 = full.index(prose1)
    e1 = s1 + len(prose1)
    s2 = full.index(prose2)
    e2 = s2 + len(prose2)

    loc_res = locate.LocateResult(status="ok", spans=[(s1, e1), (s2, e2)])
    plan, thinking = locate.build_plan(full, loc_res, min_rewrite_chars=20)
    assert thinking == "构思剧情"
    prose_parts = [p for p in plan.parts if p.kind == "prose"]
    assert len(prose_parts) == 1  # 仍然合并成一段一次送改写
    part = prose_parts[0]
    assert part.text == prose1 + card + prose2
    assert part.prose_spans == [(0, len(prose1)), (len(prose1) + len(card), len(part.text))]

    captured: list[list[str]] = []

    async def fake_score_units(units_text: list[str], **_kw):
        captured.append(list(units_text))
        return [0.041, 0.708][: len(units_text)]

    monkeypatch.setattr(jev, "score_units", fake_score_units)
    marked, n_units, mean = asyncio.run(
        pipeline._mark_text(part.text, prose_spans=part.prose_spans)
    )
    # JEV 一次调用只收到两段纯正文，中间 <details> 卡片完全没进 JEV
    assert len(captured) == 1
    assert n_units == 2
    assert all("<details>" not in u and "好感度" not in u for u in captured[0])
    assert mean == round((0.041 + 0.708) / 2, 4)
    # 原位回填后：短对白换行、双空行、中间卡片一字未动，卡片里没有任何【】标记
    expected_marked = (
        "“哦。”\n"
        "“到了。”她轻轻推开了那扇吱呀作响的旧木门，屋里只亮着一盏昏黄的台灯。【0.041】"
        + card
        + "他嘴角勾起一抹三分凉薄、四分漫不经心的弧度，眼神像手术刀一样精准地剖析着她的灵魂。【0.708】"
    )
    assert marked == expected_marked


def test_clip_spans_and_pure_card_chunk_skips_jev(monkeypatch):
    spans = [(0, 20), (80, 120)]
    assert splitter.clip_spans(spans, 0, 50) == [(0, 20)]
    assert splitter.clip_spans(spans, 25, 75) == []
    assert splitter.clip_spans(spans, 60, 120) == [(20, 60)]

    called = False

    async def fail_if_called(*_a, **_kw):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(jev, "score_units", fail_if_called)
    card_only = "<details>\n状态：正常\n</details>"
    marked, n_units, mean = asyncio.run(pipeline._mark_text(card_only, prose_spans=[]))
    assert not called
    assert marked == card_only
    assert n_units == 0
    assert mean is None
