"""app/plugin_tags.py 与 Horae / ST《数据库》双层保护单测（纯 CPU）。"""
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
BEGIN_QUOTE = "林晚把口袋翻了个底朝天"


def _data(begin: str, end: str) -> dict:
    return {"gens": [f"<begin>{begin}</begin><end>{end}</end>"],
            "split": False, "tokens": 64, "seconds": 0.05}


def test_normalize_tag_name_colon_prefixes():
    assert plugin_tags.normalize_tag_name("horaetable:线索表") == "horaetable"
    assert plugin_tags.normalize_tag_name("HoraeTable：任务表") == "horaetable"
    assert plugin_tags.normalize_tag_name("tableEdit") == "tableedit"


def test_locate_trims_horae_and_st_database_tails():
    horae_tail = (
        "<horae>\ntime:2026/02/04 20:30\nlocation:酒馆·大厅\n</horae>\n"
        "<horaeevent>\nevent:重要|雨夜林默带回铜徽章并与苏晚在酒馆会合。\n</horaeevent>"
    )
    text = STORY + horae_tail
    res = locate.postprocess(text, _data(BEGIN_QUOTE, "雨夜林默带回铜徽章并与苏晚在酒馆会合。"))
    assert res.status == "ok"
    assert "<horae" not in text[res.begin:res.end]
    assert text[res.end:].lstrip().startswith("<horae>")

    db_tail = (
        "<tableThink>\n检查本轮是否有新物品或人物变化。\n</tableThink>\n"
        "<tableEdit>\nINSERT INTO events VALUES (1, '林晚遇邻居');\n</tableEdit>"
    )
    text2 = STORY + db_tail
    res2 = locate.postprocess(text2, _data(BEGIN_QUOTE, "检查本轮是否有新物品或人物变化。"))
    assert res2.status == "ok"
    assert "<tableThink>" not in text2[res2.begin:res2.end]
    assert text2[res2.end:].lstrip().startswith("<tableThink>")


def test_locate_skips_long_horaesummary_and_plot_plan():
    summary_body = (
        "在2026年2月4日晚间，林默前往城西旧档案室调查失踪案卷，在返程巷口遭遇两名身着灰风衣的陌生追踪者拦截。"
        "林默凭借地形绕行三条街成功甩脱尾随，期间大衣袖口被划破，未发生正面冲突。"
        "20时30分，林默迟到半小时抵达酒馆大厅，与等候在吧台的苏晚会合。"
        "林默取出从旧档案室带回的铜徽章交给苏晚查验，指出有人正在暗中阻挠两人接触核心档案。"
        "两人约定于2026年2月5日凌晨两点再度潜入城西旧档案室东侧通道。"
    )
    for tag in ("horaesummary", "plot_plan"):
        text = f"<{tag}>\n{summary_body}\n</{tag}>"
        res = locate.postprocess(text, _data("在2026年2月4日晚间", "旧档案室东侧通道。"))
        assert res.status == "filtered"
        assert res.reason == "tag"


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
    for marker in ("<horae>", "<horaetable:线索表>", "铜徽章|已取得",
                   "<horaetable：任务表>", "<tableThink>", "<tableEdit>", "<recall>"):
        assert marker not in prose_text
        assert marker in keep_text
    assert "".join(p.text for p in plan.parts) == text
