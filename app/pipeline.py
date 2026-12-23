"""主流水线（多租户 + 队列 + 节点版）。

从薯饼路由器 `app/pipeline.py` 移植，保留原有全部语义：

  1. 云端模型的原生思维链（实时）
  2. 〔rewrite3思维链〕 标记
  3. 改文模型的思维链（实时）
  4. 改文后的正文（实时）

默认「思维链全部出完，正文再出来」（config ``pipeline.body_after_cot``）：
前端卡的内容会被 protection 切成 正文段 + 结构保留段，如果边改边吐，前一段正文会在
后一段思维链之前冒出来，看起来就是"思维链还没出完，正文先蹦出来了"。所以默认先把
所有段的改文思维链流完，最后再按顺序把正文流出去（SSE 层有打字机节奏）。

云端模型的正文全程不直接展示，只在后台缓冲，等它写完再送进改文模型。
前端卡的结构内容（HTML/代码块/状态栏/变量更新块/占位符/宏）先被 protection 切成
「原样保留」段，只有纯正文段会被送去改文。

多租户改造点：
- 云端 key / 端点 / 模型全部来自 `RequestContext`，不再读全局配置里的 key；
- 每个正文 chunk 改写前走全局 FIFO 队列（`app.queue`），等待期间每
  ``queue.poll_interval_s`` 经 reasoning 播报排队名次；
- 改写节点从 `app.nodes` 注册表按改写模型在线选择，失败换节点重试一次；
- 排队超时 / 节点全离线 / 节点故障一律 CoT 告知 + 透传原文降级（不报错），
  降级原因记在 ``stats["degraded"]``。

除了服务 ST API，还提供 ``rewrite_text()``：直接给一段文本（网页在线体验），不走云端。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Awaitable, Callable

from . import (cloud, config, jev, locate, models, nodes, presets,
               queue, rewrite, splitter, tool_calls)
from .protection import Part, Plan, plan_reply
from .rewrite import load_instruction

logger = logging.getLogger(__name__)

Emit = Callable[[str, str], Awaitable[None]]
MarkedHook = Callable[[str], Awaitable[None]]

_DEFAULT_QUEUE_NOTE = "〔排队中：前面还有 {n} 个请求〕"
_DEFAULT_QUEUE_POLL_S = 10.0
_DEFAULT_MAX_SOURCE_CHARS = 3000
_DEFAULT_INSTRUCTION_FILE = "INSTRUCTION.txt"

_QUEUE_TIMEOUT_NOTE = "\n\n〔排队人数过多，本次直接输出云端原文〕\n"
_OFFLINE_NOTE = "\n\n〔改写模型均不在线，本次透传原文〕\n"
_NODE_FAIL_NOTE = "\n\n〔节点故障，透传原文〕\n"

_NO_CLOUD_KEY_MESSAGE = "该账号未托管云端模型 key，请先到网站上配置"


class _Degraded(Exception):
    """内部信号：这一步没法改写，带降级原因走 fallback 原文。

    Args:
        reason: 记入 ``stats["degraded"]``：queue_timeout / offline / node_fail。
        note: 降级前要经 reasoning 告诉用户的说明（可为空）。
    """

    def __init__(self, reason: str, note: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.note = note


class RewriteUnavailable(RuntimeError):
    """改写没法进行，且入口要求「直接报错、不要透传原文」（/core/v1）。

    只在 ``fallback=False`` 时由 ``_process_body`` 抛出；``reason`` 取值
    ``offline`` / ``queue_timeout`` / ``node_fail`` / ``skipped``。
    """

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


_UNAVAILABLE_MESSAGES = {
    "offline": "改写模型均不在线，请稍后再试",
    "queue_timeout": "排队人数过多（等待超时），请稍后再试",
    "node_fail": "算力节点故障，请稍后再试",
}
_UNAVAILABLE_FALLBACK = "改写模型暂时不可用，请稍后再试"


# ---------------------------------------------------------------- 小工具

def _config_value(key: str, default):
    """config.get 的容错包装（配置坏了也不该拖垮请求）。"""
    try:
        value = config.get(key)
    except Exception:                      # noqa: BLE001
        return default
    return default if value is None else value


def _as_bool(value, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _protection_cfg() -> dict:
    cfg = _config_value("protection", {}) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "min_prose_ratio": _as_float(cfg.get("min_prose_ratio"), 0.15),
        "max_segments": _as_int(cfg.get("max_segments"), 4),
        "min_rewrite_chars": _as_int(cfg.get("min_rewrite_chars"), 60),
    }


def _presets_cfg() -> dict:
    cfg = _config_value("presets", {}) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": _as_bool(cfg.get("enabled"), True),
        "note_in_reasoning": _as_bool(cfg.get("note_in_reasoning"), False),
    }


_REASONING_BODY_STARTS = ("<dream_plot", "<content", "<正文", "<maintext")


def _body_from_reasoning(text: str,
                         spec: presets.PresetSpec | None = None) -> str:
    if not text:
        return ""
    if spec is not None and spec.plain_body_after:
        best = -1
        for anchor in spec.plain_body_after:
            index = text.rfind(anchor)
            if index > best:
                best = index
        if best >= 0:
            candidate = text[best:].strip()
            if candidate:
                return candidate
    best = -1
    for marker in _REASONING_BODY_STARTS:
        index = text.find(marker)
        if index >= 0 and (best < 0 or index < best):
            best = index
    if best < 0:
        return ""
    return text[best:].strip()


def _plan_with_regex_presets(body: str, messages: list[dict] | None, *,
                             protection_on: bool, protection_cfg: dict,
                             ctx) -> tuple[Plan | None, presets.Match | None]:
    """默认正则切分路径：先匹配 ST 预设 spec，未命中或切不出再回退通用 protection。"""
    if not protection_on:
        return locate.whole_plan(body), None
    min_chars = int(protection_cfg["min_rewrite_chars"])
    preset_match = None
    if _presets_cfg()["enabled"]:
        try:
            preset_match = presets.match(messages=messages, text=body,
                                         specs=presets.load_specs())
        except Exception:                  # noqa: BLE001 - 预设匹配失败绝不毁请求
            logger.exception("预设匹配异常，回退通用保护层")
    if preset_match is not None:
        plan = presets.plan_reply(body, preset_match.spec,
                                  protection_cfg=protection_cfg,
                                  min_rewrite_chars=min_chars)
        if plan is not None:
            _trace(ctx, "preset", {
                "id": preset_match.spec.id,
                "name": preset_match.spec.name,
                "channel": preset_match.channel,
                "score": preset_match.score,
            })
            logger.info("预设命中：%s（%s，score=%.0f），可改正文 %d / %d 字符",
                        preset_match.spec.name, preset_match.channel,
                        preset_match.score, plan.prose_chars, len(body))
            return plan, preset_match
        logger.info("预设 %s 已匹配但切不出正文区，回退通用保护层",
                    preset_match.spec.id)
    return plan_reply(body, **protection_cfg), preset_match


def _trace(ctx, key, value) -> None:
    """把请求级追踪信息写进 ctx.trace（任何异常都不能影响主流程）。"""
    try:
        trace = getattr(ctx, "trace", None)
        if trace is not None:
            trace[key] = value
    except Exception:                      # noqa: BLE001
        pass


def _trace_append(ctx, key, value) -> None:
    try:
        trace = getattr(ctx, "trace", None)
        if trace is not None:
            trace.setdefault(key, []).append(value)
    except Exception:                      # noqa: BLE001
        pass


def _accepts_kwarg(fn, name: str) -> bool:
    """兼容旧签名单测桩：仅当目标函数声明了该关键字参数或 **kwargs 时才传入。"""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _merge_usage(acc: dict, incoming: dict) -> dict:
    """合并多分段改写产生的 usage 计数（单段时原样保留全部字段）。"""
    if not acc:
        return dict(incoming)
    merged = dict(acc)
    for key, val in incoming.items():
        prev = merged.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and isinstance(prev, int) and not isinstance(prev, bool):
            merged[key] = prev + val
        elif isinstance(val, float) and isinstance(prev, (int, float)) and not isinstance(prev, bool):
            merged[key] = prev + val
        elif isinstance(val, dict) and isinstance(prev, dict):
            merged[key] = _merge_usage(prev, val)
        else:
            merged[key] = val
    return merged


def _merge_meta(target: dict | None, chunk_meta: dict) -> None:
    if target is None or not chunk_meta:
        return
    if isinstance(chunk_meta.get("usage"), dict) and chunk_meta["usage"]:
        existing = target.get("usage")
        target["usage"] = _merge_usage(
            existing if isinstance(existing, dict) else {},
            chunk_meta["usage"],
        )
    for key, val in chunk_meta.items():
        if key != "usage" and val is not None:
            target[key] = val


def _node_key(node: nodes.NodeInfo) -> str:
    """节点在活动计数里的键（与 nodes 模块保持一致）。"""
    return node.name or node.base_url


def _on_reasoning(emit: Emit) -> Callable[[str], Awaitable[None]]:
    async def _callback(text: str) -> None:
        await emit("reasoning", text)
    return _callback


# ---------------------------------------------------------------- 打分

async def _mark_text(
    text: str,
    prose_spans: list[tuple[int, int]] | None = None,
) -> tuple[str, int, float | None]:
    """给一段正文原位打上【分数】标记；jev 挂了就全标【NA】，不中断流程。

    传入 ``prose_spans`` 时仅抽取纯正文子区间送 JEV 打分，中间穿插的状态栏/卡片
    原样跳过不打分，随后按原文偏移精确回填以完整保留原始换行与分段。
    """
    units_with_pos = splitter.extract_prose_units(text, prose_spans=prose_spans)
    if not units_with_pos:
        if prose_spans is not None:
            return text, 0, None
        return text + "【NA】", 0, None
    units_text = [unit for unit, _ in units_with_pos]
    try:
        scores = await jev.score_units(units_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("jev 打分失败，本段全部按【NA】处理：%s", exc)
        scores = [None] * len(units_text)
    marked = splitter.inject_scores(text, units_with_pos, scores)
    values = [score for score in scores if score is not None]
    mean = round(sum(values) / len(values), 4) if values else None
    return marked, len(units_with_pos), mean


# ---------------------------------------------------------------- 队列

async def _wait_with_notes(q: queue.RewriteQueue, ticket: queue.Ticket,
                           emit: Emit) -> bool:
    """等队列授予，同时按 ``queue.poll_interval_s`` 播报排队名次。

    - 首条播报立即发（有人排在前面时）；
    - 之后每 ``queue.poll_interval_s`` 秒一次，直到授予 / 超时 / ticket 不在队列里；
    - 播报是 side-task，``wait`` 一返回就取消，保证不会把排队消息漏到正文后面。
    """
    interval = max(0.01, _as_float(_config_value("queue.poll_interval_s", None),
                                   _DEFAULT_QUEUE_POLL_S))
    template = _config_value("pipeline.queue_note_template", None) or _DEFAULT_QUEUE_NOTE
    stop = asyncio.Event()

    async def poller() -> None:
        while True:
            position = q.position(ticket)
            if position is None:
                return
            try:
                note = str(template).format(n=position)
            except (KeyError, IndexError, ValueError):
                note = _DEFAULT_QUEUE_NOTE.format(n=position)
            await emit("reasoning", note)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except TimeoutError:
                continue

    task = asyncio.create_task(poller())
    try:
        granted = await q.wait(ticket)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return granted


async def _rewrite_offline() -> bool:
    """改写模型此刻是否全离线（探活有 30s 缓存，开销可忽略）。

    只在「正文定位失败、整条跳过」的分支里用来决定要不要加离线提示；
    探活本身异常时按在线处理，宁可不提示也不误报。
    """
    try:
        return not await models.rewrite_models()
    except Exception:                      # noqa: BLE001 - 判定失败不该拖垮请求
        logger.warning("改写模型探活失败，按在线处理")
        return False


async def _pick_other_node(rewrite_model: str,
                           excluded: set[str]) -> nodes.NodeInfo | None:
    """选一个在线、支持该模型、且不在 excluded 里的节点（剩余槽位最多者）。

    ``nodes.pick_node`` 没有排除参数（P3 联邦前签名固定），这里先问一次
    ``pick_node``（将来 P3/测试替换实现时能直接给出下一个节点），再按
    ``online_nodes`` 过滤做等价实现：「pick_node 排除失败的 name」。
    """
    try:
        picked = await nodes.pick_node(rewrite_model)
    except TypeError:                      # P3 若把签名改成必填 exclude 之类
        picked = None
    if picked is not None and _node_key(picked) not in excluded:
        return picked
    candidates = [node for node in await nodes.online_nodes()
                  if rewrite_model in (node.models or [])
                  and _node_key(node) not in excluded]
    if not candidates:
        return None
    return max(candidates, key=nodes.node_free)


def _format_custom_instruction(raw: str) -> str:
    """规范化用户自定义提示词：末尾补齐空行，确保与正文之间有清晰分隔。"""
    text = raw.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    return text + "\n\n"


async def _rewrite_with_nodes(rewrite_model: str, marked_text: str, emit: Emit,
                              on_content: Callable[[str], Awaitable[None]],
                              instruction_override: str | None = None,
                              *, meta_out: dict | None = None) -> str:
    """选节点流式改写；失败换一个节点重试一次，再失败抛 ``_Degraded("node_fail")``。"""
    if instruction_override is not None:
        prompt = _format_custom_instruction(instruction_override) + marked_text
    else:
        prompt = load_instruction(rewrite_model) + marked_text
    reasoning_cb = _on_reasoning(emit)

    node = await nodes.pick_node(rewrite_model)
    if node is None:
        raise _Degraded("offline", _OFFLINE_NOTE)

    def _call_kwargs() -> tuple[dict, dict]:
        chunk_meta: dict = {}
        kw: dict = {}
        if meta_out is not None and _accepts_kwarg(rewrite.stream_rewrite, "meta_out"):
            kw["meta_out"] = chunk_meta
        return kw, chunk_meta

    nodes.node_begin(node)
    try:
        try:
            extra_kw, chunk_meta = _call_kwargs()
            result = await rewrite.stream_rewrite(
                prompt, base_url=node.base_url, model=rewrite_model,
                on_reasoning=reasoning_cb, on_content=on_content, **extra_kw)
            _merge_meta(meta_out, chunk_meta)
            return result
        except Exception as exc:  # noqa: BLE001 - 节点失败要换节点重试
            logger.warning("节点 %s 改写失败：%s", node.name, exc)
            other = await _pick_other_node(rewrite_model, {_node_key(node)})
            if other is None:
                raise _Degraded("node_fail", _NODE_FAIL_NOTE) from exc
            await emit("reasoning",
                       f"\n\n〔算力节点切换：{node.name} → {other.name}〕\n")
            nodes.node_begin(other)
            try:
                extra_kw, chunk_meta = _call_kwargs()
                result = await rewrite.stream_rewrite(
                    prompt, base_url=other.base_url, model=rewrite_model,
                    on_reasoning=reasoning_cb, on_content=on_content, **extra_kw)
                _merge_meta(meta_out, chunk_meta)
                return result
            except Exception as exc2:  # noqa: BLE001 - 换节点也失败 → 降级
                logger.warning("节点 %s 改写失败：%s", other.name, exc2)
                raise _Degraded("node_fail", _NODE_FAIL_NOTE) from exc2
            finally:
                nodes.node_end(other)
    finally:
        nodes.node_end(node)


async def _rewrite_with_queue(marked_text: str, rewrite_model: str | None,
                              emit: Emit,
                              on_content: Callable[[str], Awaitable[None]],
                              stats: dict,
                              instruction_override: str | None = None,
                              *, meta_out: dict | None = None) -> str:
    """一个正文 chunk 的改写：解析模型 → 排队 → 选节点/重试 → 流式改写。"""
    model = rewrite_model
    if not model:
        available = await models.rewrite_models()
        model = available[0] if available else None
        if not model:                       # 没得选，连队都不用排
            raise _Degraded("offline", _OFFLINE_NOTE)

    q = queue.get_queue()
    ticket = q.new_ticket()
    granted_immediately = bool(ticket.granted)
    started = time.monotonic()
    try:
        granted = await _wait_with_notes(q, ticket, emit)
        # 有槽位直接授予时没有排队，记为 0；真正等过才计量。
        waited = 0.0 if granted_immediately else max(0.0, time.monotonic() - started)
        stats["queued_seconds"] += waited
        if not granted:
            raise _Degraded("queue_timeout", _QUEUE_TIMEOUT_NOTE)
        return await _rewrite_with_nodes(
            model, marked_text, emit, on_content,
            instruction_override=instruction_override,
            meta_out=meta_out)
    finally:
        q.release(ticket)


# ---------------------------------------------------------------- 正文处理

def _chunk_offsets(core: str, chunks: list[str]) -> list[int]:
    """每个 chunk 在 core 里的起始下标（降级透传时从失败 chunk 起按原文续上）。"""
    offsets: list[int] = []
    cursor = 0
    for chunk in chunks:
        index = core.find(chunk, cursor)
        if index < 0:                      # splitter 只切不造字，理论上不会发生
            index = cursor
        offsets.append(index)
        cursor = index + len(chunk)
    return offsets


async def _process_body(body: str, had_cot: bool, *, ctx, emit: Emit,
                        on_marked: MarkedHook | None = None,
                        rewrite_model: str | None = None,
                        plan: Plan | None = None,
                        locator: locate.LocateResult | None = None,
                        fallback_override: bool | None = None) -> dict:
    """把一段「云端输出」处理后流式发出去（改文 / 跳过 / 降级都在这里）。

    ``plan`` 是已经切好的正文/保留段（ST 路径由 ``app/locate.py`` 产出，
    网页 / core 用 ``locate.whole_plan``）；不传时退回通用保护层。
    ``locator`` 只用于把定位状态写进日志。
    """
    pcfg = _config_value("pipeline", {}) or {}
    if not isinstance(pcfg, dict):
        pcfg = {}
    header = str(pcfg.get("rewrite_cot_header") or "").strip()
    fallback = _as_bool(pcfg.get("fallback_to_original"), True)
    if fallback_override is not None:      # /core/v1：失败必须报错，不许透传原文
        fallback = bool(fallback_override)
    max_chars = _as_int(pcfg.get("max_source_chars"), _DEFAULT_MAX_SOURCE_CHARS)
    pcfg_protection = _config_value("protection", {}) or {}
    if not isinstance(pcfg_protection, dict):
        pcfg_protection = {}
    protection_on = _as_bool(pcfg_protection.get("enabled"), True)
    note = _as_bool(pcfg_protection.get("note_in_reasoning"), True)
    min_chars = int(_protection_cfg()["min_rewrite_chars"])
    # true = 思维链全部出完再吐正文（默认）；false = 每段改完就吐
    defer_body = _as_bool(pcfg.get("body_after_cot"), True)

    stats = {"chars_in": len(body), "chars_out": 0, "seconds": 0.0,
             "skipped": False, "reason": "", "rewritten": 0,
             "queued_seconds": 0.0, "degraded": None, "locate": None}
    started = time.time()
    header_sent = False
    out_chunks: list[str] = []          # 缓冲模式的正文片段（含结构保留段）
    out_chars = 0
    pending_keep: list[str] = []        # 立即模式下，正文开始前先压住的结构段
    content_started = False
    emitted_content = False

    async def flush_pending_keep() -> None:
        nonlocal out_chars, content_started, emitted_content
        while pending_keep:
            text = pending_keep.pop(0)
            await emit("content", text)
            emitted_content = True
            out_chars += len(text)
        content_started = True

    async def add_content(text: str, is_keep: bool = False) -> None:
        """收集/发送正文片段。缓冲模式先存着，最后统一吐。"""
        nonlocal out_chars, content_started
        if not text:
            return
        if defer_body:
            out_chunks.append(text)
            out_chars += len(text)
            return
        if is_keep and not content_started:
            pending_keep.append(text)
            return
        if not content_started:
            await flush_pending_keep()
        out_chars += len(text)
        await emit("content", text)

    if locator is not None:
        detail = locator.trace()
        stats["locate"] = detail
        _trace(ctx, "locate", detail)
        logger.info("正文定位：%s（%s），可改正文 %d / %d 字符",
                    locator.status, locator.reason or "-",
                    plan.prose_chars if plan is not None else 0, len(body))
    if plan is None:
        plan = plan_reply(body, **_protection_cfg()) if protection_on else None

    if plan is not None and plan.skipped:
        # 文案不再说「检测到前端结构」：定位失败 / 正文太短都走这里，
        # 真实原因（定位服务不可用、未定位到正文…）只进思维链与日志。
        logger.info("跳过改文（正文定位）：%s", plan.reason)
        if not fallback:
            raise RewriteUnavailable(
                f"文本里没有可改写的正文段（{plan.reason}），请检查后重试",
                "skipped")
        offline = await _rewrite_offline()
        if note:
            # 不把 plan.reason 抛给用户：算力整体下线时，先撞上的一定是定位失败，
            # 说「定位服务不可用」会把「rewrite 不在线」这个真实原因盖掉。
            if offline:
                await emit("reasoning", _OFFLINE_NOTE)
            else:
                await emit("reasoning",
                           "\n\n〔本次未改写：没找到可改写的正文，原样输出原文〕\n")
        await emit("stage", "rewrite:skip")
        if offline:
            stats["notice"] = "offline"
        await emit("content", body)
        stats.update(skipped=True, reason=plan.reason,
                     chars_out=len(body),
                     seconds=round(time.time() - started, 2))
        _trace(ctx, "stats", dict(stats))
        return stats

    parts: list[Part] = plan.parts if plan is not None else [Part("prose", body)]
    _trace(ctx, "parts", [{"kind": part.kind, "chars": len(part.text),
                           "head": part.text.strip()[:120]} for part in parts])
    logger.info("正文 %d 字符（原生思维链：%s），可改正文 %d 字符，切分：%s",
                len(body), "有" if had_cot else "无",
                sum(len(part.text.strip()) for part in parts if part.kind == "prose"),
                "+".join("正文" if part.kind == "prose" else "保留" for part in parts))

    for index, part in enumerate(parts):
        if part.kind == "keep":
            await add_content(part.text, is_keep=True)
            continue

        text = part.text
        lead = text[:len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()):]
        core = text.strip()
        if len(core) < min_chars:
            await add_content(text)
            continue

        chunks: list[str] | None = None
        chunk_offsets: list[int] = []
        chunk_index = 0
        try:
            if not header_sent:
                if header:
                    await emit("reasoning",
                               ("\n\n" if had_cot else "") + header + "\n\n")
                header_sent = True
            elif header:
                await emit("reasoning", "\n\n")

            custom_instruction = getattr(ctx, "custom_instruction", None)
            use_jev = bool(getattr(ctx, "use_jev", True))
            if custom_instruction is not None:
                _trace(ctx, "custom_instruction", True)
            if not use_jev:
                _trace(ctx, "use_jev", False)
            chunks = splitter.split_body_chunks(core, max_chars)
            chunk_offsets = _chunk_offsets(core, chunks)
            lead_len = len(lead)
            await add_content(lead)
            for chunk_index, chunk in enumerate(chunks):
                if chunk_index > 0:
                    await add_content("\n\n")
                if use_jev:
                    chunk_spans = (
                        splitter.clip_spans(
                            part.prose_spans,
                            lead_len + chunk_offsets[chunk_index],
                            lead_len + chunk_offsets[chunk_index] + len(chunk),
                        )
                        if part.prose_spans
                        else None
                    )
                    await emit("stage", "jev:start")
                    try:
                        marked, n_units, mean = await _mark_text(
                            chunk, prose_spans=chunk_spans)
                    finally:
                        await emit("stage", "jev:done")
                else:
                    marked, n_units, mean = chunk, 0, None
                _trace_append(ctx, "marked", marked)
                if on_marked is not None:
                    await on_marked(marked)
                t0 = time.time()

                cur_body: list[str] = []

                async def on_content(piece: str, _buffer: list[str] = cur_body) -> None:
                    nonlocal emitted_content, content_started, out_chars
                    if defer_body:
                        _buffer.append(piece)
                        return
                    if not content_started:
                        await flush_pending_keep()
                    emitted_content = True
                    out_chars += len(piece)
                    await emit("content", piece)

                await emit("stage", "rewrite:start")
                try:
                    rewritten = await _rewrite_with_queue(
                        marked, rewrite_model, emit, on_content, stats,
                        instruction_override=custom_instruction,
                        meta_out=getattr(ctx, "rewrite_meta", None))
                finally:
                    await emit("stage", "rewrite:done")
                if defer_body:
                    body_piece = "".join(cur_body)
                    if not body_piece and not rewritten:
                        raise rewrite.RewriteError("改文模型没有返回正文")
                    await add_content(body_piece or rewritten)
                elif not rewritten:
                    raise rewrite.RewriteError("改文模型没有返回正文")
                stats["rewritten"] += 1
                logger.info("改写完成 | 原 %d 字 → 改写 %d 字 | units=%d mean=%s | %.1fs",
                            len(chunk), len(rewritten), n_units, mean,
                            time.time() - t0)
            await add_content(trail)
        except Exception as exc:  # noqa: BLE001 - 改文失败按配置降级
            banner = ""
            if isinstance(exc, _Degraded):
                stats["degraded"] = exc.reason
                if exc.reason == "offline" and fallback:
                    stats["notice"] = "offline"
                if exc.note and fallback:     # 不透传原文时别再说「本次透传原文」
                    await emit("reasoning", exc.note)
                logger.warning("改文降级（%s）：%s", exc.reason, exc)
            else:
                stats["degraded"] = "node_fail"
                logger.warning("改文失败：%s", exc)
            if not fallback:
                if isinstance(exc, _Degraded):
                    raise RewriteUnavailable(
                        _UNAVAILABLE_MESSAGES.get(exc.reason, _UNAVAILABLE_FALLBACK),
                        exc.reason) from exc
                raise
            if not defer_body and not emitted_content and not out_chunks:
                logger.warning("降级：直接输出原文")
                if banner:
                    await emit("content", banner)
                await emit("content", body)
                stats["chars_out"] = len(body) + len(banner)
                stats["seconds"] = round(time.time() - started, 2)
                _trace(ctx, "stats", dict(stats))
                return stats
            # 透传必须一个字不丢：本段还没吐出去的原文（从失败的那个 chunk 起）
            # + 本段尾随空白 + 后面所有分段（结构保留段/正文段）原样补上。
            # 旧实现这里直接 break，多分段输入降级时会把后面的正文整段丢掉。
            await add_content(banner)
            if chunks is None:
                await add_content(text)      # 本段一个字都还没加（失败在切分/抬头之前）
            else:
                await add_content(core[chunk_offsets[chunk_index]:])
                await add_content(trail)
            for rest in parts[index + 1:]:
                await add_content(rest.text, is_keep=(rest.kind == "keep"))
            break

    # 缓冲模式：所有思维链出完了，现在按顺序把正文流出去
    if defer_body:
        for piece in out_chunks:
            await emit("content", piece)
    elif pending_keep:
        await flush_pending_keep()

    stats["chars_out"] = out_chars
    stats["seconds"] = round(time.time() - started, 2)
    _trace(ctx, "stats", dict(stats))
    if stats.get("degraded"):
        _trace(ctx, "degraded", stats["degraded"])
    return stats


# ---------------------------------------------------------------- 对外入口

async def run(ctx, messages: list[dict], forwarded_params: dict | None,
              emit: Emit, on_marked: MarkedHook | None = None) -> dict:
    """完整链路：调云端模型，拿回正文后再改文。

    Args:
        ctx: `context.RequestContext`（携带云端 key / 端点 / 模型、改写模型、来源）。
        messages: OpenAI 兼容 messages。
        forwarded_params: 透传给云端的采样参数（可为 None）。
        emit: 事件回调，``await emit(kind, text)``；kind = reasoning/content/stage。
        on_marked: 每个 chunk 打完【】标记后的钩子（网页历史/审计用），可为 None。

    Raises:
        cloud.CloudError: 账号未托管云端 key / 云端调用失败。
        RuntimeError: 云端没有返回正文。
    """
    if not ctx.cloud_key:
        raise cloud.CloudError(_NO_CLOUD_KEY_MESSAGE)

    await emit("stage", "cloud:start")
    reasoning_buf: list[str] = []
    reasoning_cb = _on_reasoning(emit)

    async def _capture_reasoning(text: str) -> None:
        reasoning_buf.append(text)
        await reasoning_cb(text)

    try:
        extra_kwargs: dict = {}
        explicit_session = getattr(ctx, "cloud_session_id", None)
        if explicit_session or cloud.is_opencode_go(ctx.cloud_base_url):
            extra_kwargs["session_id"] = explicit_session
            extra_kwargs["user_id"] = (ctx.user or {}).get("id")
        cloud_meta = getattr(ctx, "cloud_meta", None)
        if isinstance(cloud_meta, dict) and _accepts_kwarg(cloud.stream_cloud, "meta_out"):
            extra_kwargs["meta_out"] = cloud_meta
        tool_capture = tool_calls.ToolCallCapture()
        if _accepts_kwarg(cloud.stream_cloud, "tool_capture_out"):
            extra_kwargs["tool_capture_out"] = tool_capture
        body, had_cot = await cloud.stream_cloud(
            messages,
            api_key=ctx.cloud_key,
            base_url=ctx.cloud_base_url,
            model=ctx.cloud_model,
            forwarded_params=forwarded_params,
            on_reasoning=_capture_reasoning,
            **extra_kwargs,
        )
    except Exception:
        await emit("stage", "cloud:error")
        raise
    await emit("stage", "cloud:done")

    _trace(ctx, "cloud_model", ctx.cloud_model)
    _trace(ctx, "cloud_body", body)
    _trace(ctx, "cloud_reasoning", "".join(reasoning_buf))
    if tool_capture.calls:
        _trace(ctx, "cloud_tool_calls", tool_capture.trace_summary())
    if tool_capture.used_tool_name:
        _trace(ctx, "body_from_tool_call", tool_capture.used_tool_name)
    cloud_meta = getattr(ctx, "cloud_meta", None)
    if isinstance(cloud_meta, dict):
        if isinstance(cloud_meta.get("usage"), dict) and cloud_meta["usage"]:
            _trace(ctx, "cloud_usage", dict(cloud_meta["usage"]))
        other_meta = {k: v for k, v in cloud_meta.items() if k != "usage" and v is not None}
        if other_meta:
            _trace(ctx, "cloud_meta", other_meta)

    body = body.strip()
    protection_on = _as_bool(_config_value("protection.enabled", True), True)
    protection_cfg = _protection_cfg()
    result: locate.LocateResult | None = None
    plan: Plan | None = None
    thinking = ""

    if locate.is_enabled():
        if body:
            await emit("stage", "locate:start")
            try:
                result = await locate.locate(body)
            finally:
                await emit("stage", "locate:done")
            if result.status == "error" and locate.fallback_to_regex():
                logger.warning("locate 服务不可用，自动回退到正则/预设切分：%s", result.reason)
                _trace(ctx, "locate_fallback", "regex")
                plan, _ = _plan_with_regex_presets(
                    body, messages, protection_on=protection_on,
                    protection_cfg=protection_cfg, ctx=ctx)
            else:
                plan, thinking = locate.build_plan(
                    body, result, protection_cfg=protection_cfg,
                    min_rewrite_chars=int(protection_cfg["min_rewrite_chars"]))
        else:
            # 供应商把整条正文塞进 reasoning（空正文提取）：对思维链再定位一次
            reasoning_text = "".join(reasoning_buf).strip()
            result = await locate.locate(reasoning_text) if reasoning_text else None
            if result is not None and result.ok:
                body = reasoning_text[result.begin:result.end]
                had_cot = True
                local_spans = [
                    (max(0, s - result.begin), min(len(body), e - result.begin))
                    for s, e in result.spans
                    if e > s
                ]
                local_spans = [(s, e) for s, e in local_spans if e > s]
                plan = Plan(
                    parts=[Part("prose", body, prose_spans=local_spans)],
                    skipped=False,
                    reason="",
                    prose_chars=len(body.strip()),
                    total_chars=len(body),
                )
                _trace(ctx, "body_from_reasoning", True)
                logger.info("云端正文为空，已从思维链里定位出正文 %d 字符", len(body))
            else:
                raise RuntimeError(tool_calls.format_empty_body_error(tool_capture.calls))
    else:
        _trace(ctx, "locate_mode", "regex")
        pcfg = _presets_cfg()
        preset_match = None
        if pcfg["enabled"]:
            try:
                preset_match = presets.match(messages=messages, text=body,
                                             specs=presets.load_specs())
            except Exception:              # noqa: BLE001
                logger.exception("预设匹配异常，按无预设处理")
        spec = preset_match.spec if preset_match is not None else None
        leaked, body = presets.strip_thinking(body, spec)
        if leaked:
            _trace(ctx, "thinking_stripped_chars", len(leaked))
            logger.info("正文里混入的模型思考已剥离 %d 字符", len(leaked))
            await emit("reasoning", leaked)
            had_cot = True
        body = body.strip()
        if not body:
            body = _body_from_reasoning("".join(reasoning_buf), spec)
            if not body:
                raise RuntimeError(tool_calls.format_empty_body_error(tool_capture.calls))
            had_cot = True
            _trace(ctx, "body_from_reasoning", True)
            logger.info("云端正文为空，已从思维链里抽出正文 %d 字符", len(body))
        if preset_match is not None and pcfg["note_in_reasoning"]:
            await emit("reasoning",
                       f"\n\n〔已识别预设：{preset_match.spec.name}〕\n")
        if not protection_on:
            plan = locate.whole_plan(body)
        elif preset_match is not None:
            plan = presets.plan_reply(
                body, preset_match.spec, protection_cfg=protection_cfg,
                min_rewrite_chars=int(protection_cfg["min_rewrite_chars"]))
            if plan is not None:
                _trace(ctx, "preset", {
                    "id": preset_match.spec.id,
                    "name": preset_match.spec.name,
                    "channel": preset_match.channel,
                    "score": preset_match.score,
                })
            else:
                plan = plan_reply(body, **protection_cfg)
        else:
            plan = plan_reply(body, **protection_cfg)

    if thinking:
        _trace(ctx, "thinking_stripped_chars", len(thinking))
        logger.info("正文前缀里的模型思考已摘出 %d 字符", len(thinking))
        await emit("reasoning", thinking)
        had_cot = True
    _trace(ctx, "had_cot", bool(had_cot))
    return await _process_body(body, had_cot, ctx=ctx, emit=emit,
                               on_marked=on_marked,
                               rewrite_model=ctx.rewrite_model,
                               plan=plan, locator=result)


async def rewrite_text(ctx, text: str, emit: Emit,
                       on_marked: MarkedHook | None = None,
                       fallback: bool | None = None,
                       instruction: str | None = None,
                       use_jev: bool | None = None) -> dict:
    """直接改一段文本（网页在线体验用，不经过云端模型）。

    网页场景 ctx.rewrite_model 可能为 None：取第一个在线改写模型；一个都没有时
    直接抛 RuntimeError（网页没有云端原文可以降级）。
    """
    body = (text or "").strip()
    if not body:
        raise ValueError("贴一段要改的文本")

    if instruction is not None:
        ctx.custom_instruction = instruction
    if use_jev is not None:
        ctx.use_jev = bool(use_jev)

    rewrite_model = ctx.rewrite_model
    if not rewrite_model:
        available = await models.rewrite_models()
        rewrite_model = available[0] if available else None
        if not rewrite_model:
            raise RuntimeError("改写模型均不在线")

    _trace(ctx, "cloud_body", body)
    _trace(ctx, "had_cot", False)
    # 网页 / core 的正文由调用方负责：不做预设匹配，也不做结构检测，整段当正文。
    return await _process_body(body, False, ctx=ctx, emit=emit,
                               on_marked=on_marked,
                               rewrite_model=rewrite_model,
                               plan=locate.whole_plan(body),
                               fallback_override=fallback)
