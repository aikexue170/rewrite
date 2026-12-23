"""分句、局部正文抽取与【分数】原位回填。

分句口径与 JEV 训练/评测完全一致（``app/sentences.py``，SENT_RULES=3：丢章节标记 +
<=12 字的短句跨行往后并）。与早期“拆散后重新用单换行拼接”不同，现采用**原位字符偏移回填**：

1. 当上游提供 ``locate3`` 产出的 ``prose_spans``（相对于当前文本的纯正文区间）时，
   只在这些纯正文区间内切句送去 JEV 打分，穿插在正文中间的状态栏、折叠卡片或代码块
   不会进入 JEV，也不会被贴上任何 ``【分数】``；
2. 打完分后直接按每个单元末句在原文中的精确字符下标插入 ``【0.123】``（或 ``【NA】``），
   完整保留原文的真实换行、空行（``\n\n``）、短对白分段、缩进、章节标题与中间卡片。
"""
from __future__ import annotations

from . import sentences


def split_units(text: str) -> list[tuple[int, str]]:
    """把一段正文切成待打分的单元 → [(段落号, 文本), ...]。"""
    return sentences.segment_lines(text.split("\n"), stem="")


def clip_spans(
    spans: list[tuple[int, int]],
    start: int,
    end: int,
) -> list[tuple[int, int]]:
    """将 ``spans`` 裁剪到 ``[start, end)`` 并平移为相对于 ``start`` 的局部区间。"""
    if not spans or end <= start:
        return []
    out: list[tuple[int, int]] = []
    for s, e in spans:
        cs = max(start, int(s))
        ce = min(end, int(e))
        if ce > cs:
            out.append((cs - start, ce - start))
    return out


def extract_prose_units(
    text: str,
    prose_spans: list[tuple[int, int]] | None = None,
) -> list[tuple[str, int]]:
    """抽取待打分单元及其在 ``text`` 中的原位插入下标 → ``[(unit_text, end_offset), ...]``。

    - ``prose_spans is None``：整段 ``text`` 视为纯正文；
    - ``prose_spans == []``：显式无正文区间（例如切片恰好落在中间卡片内），返回空列表；
    - ``prose_spans`` 非空：仅切分各纯正文子区间，跨过中间非正文块，顺序汇成单一列表送 JEV。
    """
    if not text:
        return []
    if prose_spans is None:
        spans = [(0, len(text))]
    else:
        spans = sorted(
            (max(0, min(len(text), int(s))), max(0, min(len(text), int(e))))
            for s, e in prose_spans
        )
        spans = [(s, e) for s, e in spans if e > s]
        if not spans:
            return []

    units: list[tuple[str, int]] = []
    for s, e in spans:
        for _, unit_text, local_end in sentences.segment_with_spans(text[s:e], stem=""):
            units.append((unit_text, s + local_end))
    return units


def inject_scores(
    text: str,
    units: list[tuple[str, int]],
    scores: list[float | None],
) -> str:
    """将分数按 ``end_offset`` 原位插入 ``text``，不改动任何原有换行、空行或中间结构块。"""
    if not units:
        return text
    out: list[str] = []
    cursor = 0
    text_len = len(text)
    for (_, end_pos), score in zip(units, scores):
        pos = max(cursor, min(text_len, int(end_pos)))
        out.append(text[cursor:pos])
        out.append("【NA】" if score is None else f"【{score:.3f}】")
        cursor = pos
    out.append(text[cursor:])
    return "".join(out)


def build_marked(
    text: str,
    scores: list[float | None],
    prose_spans: list[tuple[int, int]] | None = None,
) -> str:
    """把单元分数原位回填回 ``text``，保留原始换行与非正文块。"""
    units = extract_prose_units(text, prose_spans=prose_spans)
    return inject_scores(text, units, scores)


def split_body_chunks(text: str, limit: int) -> list[str]:
    """长正文按段落切片，避免单次改文输入过长（CoT + 正文超 max_tokens）。"""
    if limit <= 0 or len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for para in text.split("\n"):
        if cur and cur_len + len(para) + 1 > limit:
            chunks.append("\n".join(cur))
            cur, cur_len = [], 0
        while len(para) > limit:          # 超长单段硬切
            chunks.append(para[:limit])
            para = para[limit:]
        cur.append(para)
        cur_len += len(para) + 1
    if cur:
        chunks.append("\n".join(cur))
    return [c for c in chunks if c.strip()]
