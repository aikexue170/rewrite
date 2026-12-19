"""本地检索模型 OpenAI / Cohere / Jina 兼容路由（单用户本地版，免鉴权）：
`/v1/embeddings`、`/v1/rerank`（兼容 `/v1/reranks`）。

面向 SillyTavern 内置向量记忆、Horae 向量/全文重排、ST《数据库》交火模式建索引等场景。
"""
from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from app import embed, rerank
from app.webcore import ApiError, NO_STORE, _json_body

logger = logging.getLogger(__name__)


async def v1_embeddings(request: Request):
    """OpenAI 兼容向量嵌入接口（`/v1/embeddings`）。"""
    if not embed.is_enabled():
        raise ApiError("向量嵌入服务未启用（可在 config.json 中配置 embed.enabled=true）",
                       503, type_="service_unavailable", code="embed_disabled")
    body = await _json_body(request)
    raw_model = body.get("model")
    if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
        requested_model = embed.model_name()
    elif isinstance(raw_model, str):
        requested_model = raw_model.strip()
        if requested_model not in embed.accepted_models():
            raise ApiError(
                f"不支持的向量模型：{requested_model}（可用：{embed.model_name()}）",
                400, code="model_not_found")
    else:
        raise ApiError("model 必须是字符串", 400, code="invalid_model")

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        inputs = [raw_input]
    elif isinstance(raw_input, list) and raw_input and all(
            isinstance(item, str) for item in raw_input):
        inputs = list(raw_input)
    else:
        raise ApiError("input 必须是字符串或非空字符串数组", 400,
                       code="invalid_input")

    limit_items = embed.max_inputs()
    if len(inputs) > limit_items:
        raise ApiError(f"单次最多嵌入 {limit_items} 条文本，请分批请求", 400,
                       code="too_many_inputs")
    limit_chars = embed.max_chars()
    for idx, text in enumerate(inputs):
        if len(text) > limit_chars:
            raise ApiError(
                f"第 {idx + 1} 条文本过长（超过 {limit_chars} 字上限）",
                400, code="input_too_long")

    encoding_format = body.get("encoding_format", "float")
    if (not isinstance(encoding_format, str)
            or encoding_format.strip().lower() not in ("float", "base64")):
        raise ApiError("encoding_format 只支持 float 或 base64", 400,
                       code="invalid_parameter")
    encoding_format = encoding_format.strip().lower()

    dimensions: int | None = None
    if body.get("dimensions") is not None:
        raw_dim = body.get("dimensions")
        if isinstance(raw_dim, bool) or not isinstance(raw_dim, int) or raw_dim <= 0:
            raise ApiError("dimensions 必须是正整数", 400,
                           code="invalid_parameter")
        dimensions = raw_dim

    try:
        result = await embed.create_embeddings(
            inputs,
            model=embed.model_name(),
            encoding_format=encoding_format,
            dimensions=dimensions,
        )
    except embed.EmbedError as exc:
        logger.warning("向量嵌入调用失败：%s", exc)
        raise ApiError(str(exc) or "向量嵌入服务不可用", 503,
                       type_="embed_error", code="embed_unavailable") from exc
    return JSONResponse(result, headers=NO_STORE)


async def v1_rerank(request: Request):
    """OpenAI / Cohere / Jina 兼容重排接口（`/v1/rerank`，兼容 `/v1/reranks`）。"""
    if not rerank.is_enabled():
        raise ApiError("重排服务未启用（可在 config.json 中配置 rerank.enabled=true）",
                       503, type_="service_unavailable", code="rerank_disabled")
    body = await _json_body(request)
    raw_model = body.get("model")
    if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
        requested_model = rerank.model_name()
    elif isinstance(raw_model, str):
        requested_model = raw_model.strip()
        if requested_model not in rerank.accepted_models():
            raise ApiError(
                f"不支持的重排模型：{requested_model}（可用：{rerank.model_name()}）",
                400, code="model_not_found")
    else:
        raise ApiError("model 必须是字符串", 400, code="invalid_model")

    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ApiError("query 必须是非空字符串", 400, code="invalid_query")

    raw_docs = body.get("documents")
    if not isinstance(raw_docs, list) or not raw_docs:
        raise ApiError("documents 必须是非空数组", 400, code="invalid_documents")
    documents: list[str] = []
    for item in raw_docs:
        if isinstance(item, str):
            documents.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            documents.append(item["text"])
        else:
            raise ApiError("documents 元素必须是字符串或 {\"text\": \"...\"} 对象",
                           400, code="invalid_documents")

    limit_docs = rerank.max_documents()
    if len(documents) > limit_docs:
        raise ApiError(f"单次最多重排 {limit_docs} 条文档，请分批请求", 400,
                       code="too_many_documents")
    limit_chars = rerank.max_chars()
    if len(query) > limit_chars:
        raise ApiError(f"query 过长（超过 {limit_chars} 字上限）", 400,
                       code="query_too_long")
    for idx, doc in enumerate(documents):
        if len(doc) > limit_chars:
            raise ApiError(
                f"第 {idx + 1} 条文档过长（超过 {limit_chars} 字上限）",
                400, code="document_too_long")

    top_n: int | None = None
    if body.get("top_n") is not None:
        raw_top = body.get("top_n")
        if isinstance(raw_top, bool) or not isinstance(raw_top, int) or raw_top <= 0:
            raise ApiError("top_n 必须是正整数", 400, code="invalid_parameter")
        top_n = raw_top

    return_documents = body.get("return_documents", True)
    if not isinstance(return_documents, bool):
        raise ApiError("return_documents 必须是布尔值", 400,
                       code="invalid_parameter")

    instruction = body.get("instruction")
    if instruction is not None and not isinstance(instruction, str):
        raise ApiError("instruction 必须是字符串", 400, code="invalid_parameter")

    try:
        result = await rerank.rerank(
            query,
            documents,
            model=rerank.model_name(),
            top_n=top_n,
            return_documents=return_documents,
            instruction=instruction,
        )
    except rerank.RerankError as exc:
        logger.warning("重排调用失败：%s", exc)
        raise ApiError(str(exc) or "重排服务不可用", 503,
                       type_="rerank_error", code="rerank_unavailable") from exc
    return JSONResponse(result, headers=NO_STORE)
