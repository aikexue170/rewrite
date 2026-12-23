"""app/plugin_tags.py、正则回退保护层与 locate3 端到端后处理单测（纯 CPU）。"""
from __future__ import annotations

from app import locate, plugin_tags, protection

STORY = (
    "林晚把口袋翻了个底朝天，钥匙还是没有。楼道里的声控灯灭了一盏，又亮了一盏，"
    "昏黄的光从楼梯扶手一路淌下来，把她影子拉得又细又长。\n\n"
    "“谁啊？”她隔着门问，声音有点哑。\n\n"
    "门外的人没有立刻回答。过了两秒，才传来一个很轻的女声：“是我。你楼上的。”\n\n"
    "林晚愣了一下。她楼上那户空了快半年，中介带人看过两次，都没租出去。"
    "她把手贴在门板上，木头冰凉，能感觉到外面的人也在等，等得很安静。"
    "门缝底下透出一线暖黄的光，光里浮着细小的灰尘，慢慢地打着旋。\n\n"
)


def test_normalize_tag_name_colon_prefixes():
    assert plugin_tags.normalize_tag_name("horaetable:线索表") == "horaetable"
    assert plugin_tags.normalize_tag_name("HoraeTable：任务表") == "horaetable"
    assert plugin_tags.normalize_tag_name("tableEdit") == "tableedit"


def test_locate3_postprocess_and_single_unified_prose_plan():
    head = "<think>\n构思剧情\n</think>\n\n"
    mid = "<details>\n<summary>内心独白</summary>\n她有点紧张。\n</details>"
    tail = "\n\n<horae>\ntime:2026/02/04 20:30\n</horae>"
    part1 = STORY.strip()
    part2 = "门轴吱呀一声响了，楼道里的凉风顺着门缝灌进来，吹得她衣角微微发颤，墙上的老钟正好敲响十下。"
    text = f"{head}{part1}\n\n{mid}\n\n{part2}{tail}"
    s1 = text.index(part1)
    e1 = s1 + len(part1)
    s2 = text.index(part2)
    e2 = s2 + len(part2)
    res = locate.postprocess(text, {
        "locator": "locate3",
        "has_prose": True,
        "prose_spans": [[s1, e1], [s2, e2]],
        "segments": [
            {"label": "OTHER", "char_span": [0, len(head.strip())]},
            {"label": "PROSE", "char_span": [s1, e1]},
            {"label": "CODE_CARD", "char_span": [e1 + 2, s2 - 2]},
            {"label": "PROSE", "char_span": [s2, e2]},
            {"label": "STATUS", "char_span": [e2 + 2, len(text)]},
        ],
        "tokens": 220,
        "seconds": 0.02,
    })
    assert res.ok
    assert res.spans == [(s1, e1), (s2, e2)]
    assert res.begin == s1 and res.end == e2
    plan, thinking = locate.build_plan(text, res, min_rewrite_chars=60)
    assert not plan.skipped
    assert thinking == "构思剧情"
    prose_parts = [p.text for p in plan.parts if p.kind == "prose"]
    # 正文-中间卡片-正文合并为单一连续正文段整体送改写，首尾外围保留
    assert prose_parts == [f"{part1}\n\n{mid}\n\n{part2}"]
    assert any("<horae>" in p.text for p in plan.parts if p.kind == "keep")


def test_locate3_skips_no_prose_summary():
    summary = "【剧情总结】本回合林晚在楼道与邻居交谈，确认了旧屋钥匙的下落。" * 6
    res = locate.postprocess(summary, {
        "locator": "locate3",
        "has_prose": False,
        "prose_spans": [],
        "segments": [{"label": "OTHER", "char_span": [0, len(summary)]}],
        "tokens": 120,
        "seconds": 0.015,
    })
    assert not res.ok
    assert res.status == "no_body"
    assert res.reason == "no_prose"


def test_protection_preserves_horae_and_st_database_blocks():
    blocks = (
        "<horae>\ntime:2026/02/04 20:30\nlocation:酒馆·大厅\n</horae>\n"
        "<horaetable:线索表>\n线索名|状态\n铜徽章|已取得\n</horaetable>\n"
        "<horaetable：任务表>\n任务名|进度\n潜入档案室|待执行\n</horaetable>\n"
        "<tableThink>\n检查是否有新事件。第一句检查时间。第二句检查人物。第三句确认是否新增行。\n</tableThink>\n"
        "<tableEdit>\nINSERT INTO events VALUES (1, '林晚遇邻居');\n</tableEdit>\n"
        "<recall>\nAM0001, AM0012\n</recall>"
    )
    text = STORY + blocks
    plan = protection.plan_reply(text)
    assert not plan.skipped
    prose_text = "".join(p.text for p in plan.parts if p.kind == "prose")
    keep_text = "".join(p.text for p in plan.parts if p.kind == "keep")
    assert "林晚把口袋翻了个底朝天" in prose_text
    for marker in ("<horae>", "铜徽章|已取得", "潜入档案室|待执行",
                   "<tableThink>", "<tableEdit>", "<recall>"):
        assert marker not in prose_text
        assert marker in keep_text
    assert "".join(p.text for p in plan.parts) == text
