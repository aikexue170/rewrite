"""请求级上下文 RequestContext（单用户本地版）。

一次请求携带独立的云端 key / 端点 / 模型、改写模型、来源与 trace，
pipeline、cloud、rewrite 等模块统一从上下文取值。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app import config

SOURCE_WEB = "web"
SOURCE_ST_API = "st_api"
SOURCE_RAW_API = "raw_api"
SOURCE_CORE_API = "core_api"
SOURCE_CLOUD_PROXY = "cloud_proxy"

LOCAL_USER = {"id": "local", "name": "本地用户"}


@dataclass
class RequestContext:
    user: dict | None
    cloud_key: str | None
    cloud_base_url: str
    cloud_model: str | None
    rewrite_model: str | None
    source: str
    trace: dict = field(default_factory=dict)
    cloud_meta: dict = field(default_factory=dict)
    rewrite_meta: dict = field(default_factory=dict)
    cloud_session_id: str | None = None
    custom_instruction: str | None = None
    use_jev: bool = True


def _config_cloud_key() -> str | None:
    text = config.secret("cloud.api_key", "")
    return text or None


async def build_context(user: dict | None = None, *,
                        cloud_model: str | None = None,
                        rewrite_model: str | None = None,
                        cloud_base_url: str | None = None,
                        cloud_key: str | None = None,
                        source: str = SOURCE_WEB) -> RequestContext:
    """组装请求上下文；未显式传入的云端配置自动从 config 读取。"""
    base_url = (cloud_base_url or "").strip().rstrip("/")
    if not base_url:
        base_url = str(config.get("cloud.base_url") or "").strip().rstrip("/")
    effective_key = cloud_key if cloud_key is not None else _config_cloud_key()
    return RequestContext(
        user=user or dict(LOCAL_USER),
        cloud_key=effective_key,
        cloud_base_url=base_url,
        cloud_model=cloud_model,
        rewrite_model=rewrite_model,
        source=source,
    )
