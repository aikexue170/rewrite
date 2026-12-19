"""酒馆第三方插件结构标签注册表（单事实源）。

``app/protection.py`` 与 ``app/locate.py`` 共用本模块，避免每适配一个酒馆插件
（Horae、ST《数据库》/记忆表格等）就在两处分别维护多套标签名与正则。

新增插件适配只需在下方 ``PLUGIN_GROUPS`` 中登记标签名（必要时登记带冒号后缀的
``COLON_PREFIX_TAGS``），``protection`` 的整块保留与 ``locate`` 的尾块截断 /
块内跳过 / 残留检测会自动同步生效。
"""
from __future__ import annotations

import re

# 按插件分组声明「整块原样保留、绝不送进改写」的 XML 风格标签名（统一小写）
PLUGIN_GROUPS: dict[str, tuple[str, ...]] = {
    # SillyTavern-Horae（时光记忆）
    "horae": (
        "horae",
        "horaeevent",
        "horaerpg",
        "horaetable",
        "horaesummary",
    ),
    # ST《数据库》/ st-memory-enhancement（记忆表格 / 剧情推进召回）
    "st_database": (
        "tableedit",
        "tablethink",
        "table_update",
        "tableupdate",
        "recall",
        "memory_recall",
        "plot_plan",
    ),
}

# 允许开标签带「:名称」或「：名称」后缀、闭标签可省略后缀的标签名（如 <horaetable:线索表>…</horaetable>）
COLON_PREFIX_TAGS: frozenset[str] = frozenset({"horaetable"})

# 全部受保护插件标签集合（供 protection.py 直接并入 PROTECT_TAGS）
PROTECTED_PLUGIN_TAGS: frozenset[str] = frozenset(
    tag for tags in PLUGIN_GROUPS.values() for tag in tags
)

# 兼容 HTML 注释格式的插件前缀（如 <!--horae ...-->）
PLUGIN_COMMENT_PREFIXES: tuple[str, ...] = ("<!--horae",)


def normalize_tag_name(name: str) -> str:
    """规范化标签名：统一小写，并将 ``horaetable:表名`` 等带冒号后缀的标签归一为基名。"""
    lower = name.lower()
    for prefix in COLON_PREFIX_TAGS:
        if lower.startswith(prefix + ":") or lower.startswith(prefix + "："):
            return prefix
    return lower


def _build_tail_markers() -> tuple[str, ...]:
    """生成 ``locate.trim_tail`` 使用的行首标签前缀（含常见大小写变体）。"""
    markers: list[str] = []
    seen: set[str] = set()

    def add(item: str) -> None:
        if item not in seen:
            seen.add(item)
            markers.append(item)

    for tag in sorted(PROTECTED_PLUGIN_TAGS):
        add(f"\n<{tag}")
        cap = tag[0].upper() + tag[1:]
        add(f"\n<{cap}")
    # 驼峰常见写法（如 <tableEdit> / <tableThink>）
    for camel in ("tableEdit", "tableThink", "tableUpdate"):
        add(f"\n<{camel}")
    for comment in PLUGIN_COMMENT_PREFIXES:
        add(f"\n{comment}")
    return tuple(markers)


def _build_block_regex() -> re.Pattern[str]:
    """匹配完整插件结构块（未闭合时保守匹配到文末），供 ``locate`` 尾截断与块内判定。"""
    plain = sorted(tag for tag in PROTECTED_PLUGIN_TAGS if tag not in COLON_PREFIX_TAGS)
    parts: list[str] = []
    if plain:
        joined = "|".join(re.escape(tag) for tag in plain)
        parts.append(rf"<({joined})\b[^>]*>.*?(?:</\1>|$)")
    for prefix in sorted(COLON_PREFIX_TAGS):
        esc = re.escape(prefix)
        parts.append(rf"<{esc}(?:[:：][^>]*)?>.*?(?:</{esc}(?:[:：][^>]*)?>|$)")
    return re.compile("|".join(parts), re.S | re.I)


def _build_residue_regex() -> re.Pattern[str]:
    """匹配正文中残留的任意插件开/闭标签（大小写不敏感）。"""
    plain = sorted(tag for tag in PROTECTED_PLUGIN_TAGS if tag not in COLON_PREFIX_TAGS)
    close_parts = [re.escape(tag) for tag in plain]
    open_parts = [re.escape(tag) for tag in plain]
    for prefix in sorted(COLON_PREFIX_TAGS):
        esc = re.escape(prefix)
        close_parts.append(rf"{esc}(?:[:：][^>]*)?")
        open_parts.append(esc)
    return re.compile(
        rf"</(?:{'|'.join(close_parts)})>"
        rf"|<(?:{'|'.join(open_parts)})(?:\b|[:：])",
        re.I,
    )


PLUGIN_TAIL_MARKERS: tuple[str, ...] = _build_tail_markers()
PLUGIN_BLOCK_RE: re.Pattern[str] = _build_block_regex()
PLUGIN_TAG_RESIDUE_RE: re.Pattern[str] = _build_residue_regex()


def inside_plugin_block(text: str, begin: int, end: int) -> bool:
    """定位区间 ``[begin, end)`` 整体落在某个受保护插件块内部时返回 True。"""
    for match in PLUGIN_BLOCK_RE.finditer(text):
        if match.start() <= begin and end <= match.end():
            return True
    return False
