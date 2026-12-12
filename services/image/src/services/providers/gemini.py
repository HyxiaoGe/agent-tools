"""Google Gemini（经 LiteLLM Proxy）生图适配器。"""

from __future__ import annotations

import base64

import httpx

from src.config import Settings
from src.models.errors import ErrorCode
from src.services.providers.common import (
    GenerationError,
    json_body,
    post_with_retries,
    search_stats,
    status_error_code,
    upstream_error_fields,
)
from src.services.references import ReferenceImage
from src.services.usage import gemini_estimate

GEMINI_SAFETY_MARKERS = ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST")
# 地区受限（例如代理漂移到香港节点）、额度/计费层前置条件失败：属于上游当前不可用，应走备用链回退。
GEMINI_UNAVAILABLE_MARKERS = (
    "User location is not supported",
    "RESOURCE_EXHAUSTED",
    "Billing account",
    "quota",
)


def google_search_tool(search_types: tuple[str, ...]) -> dict:
    """Gemini googleSearch tool. Without searchTypes Gemini only does web search."""
    if search_types == ("web",):
        return {"googleSearch": {}}
    return {"googleSearch": {"searchTypes": {f"{t}Search": {} for t in search_types}}}


def search_summary(data: dict) -> dict[str, object]:
    """Search queries / source counts from LiteLLM's Gemini grounding metadata, for logs."""
    web: list[str] = []
    image: list[str] = []
    web_sources = image_sources = 0
    for meta in data.get("vertex_ai_grounding_metadata") or []:
        if isinstance(meta, dict):
            web += meta.get("webSearchQueries") or []
            image += meta.get("imageSearchQueries") or []
            for chunk in meta.get("groundingChunks") or []:
                if "image" in chunk:
                    image_sources += 1
                else:
                    web_sources += 1
    return {
        "search_queries": web,
        "image_search_queries": image,
        "search_sources": web_sources,
        "image_search_sources": image_sources,
    }


def gemini_content(text: str, reference_images: list[ReferenceImage] | None) -> str | list[dict]:
    if not reference_images:
        return text
    return [
        {"type": "text", "text": text},
        *({"type": "image_url", "image_url": {"url": ref.data_uri}} for ref in reference_images),
    ]


def gemini_http_error(resp: httpx.Response) -> GenerationError:
    _, message = upstream_error_fields(resp)
    status = resp.status_code
    ratio_rejected = "aspect_ratio must be one of" in message or (
        "Aspect ratio" in message and "is not supported for this model" in message
    )
    if status == 400 and ratio_rejected:
        return GenerationError(
            ErrorCode.INVALID_PARAMS,
            "aspect_ratio is not supported by this model.",
            upstream_status=status,
            upstream_detail=message,
            fields=["aspect_ratio"],
        )
    if status in (400, 403) and any(marker in message for marker in GEMINI_SAFETY_MARKERS):
        code = ErrorCode.CONTENT_FILTERED
    elif status in (400, 403) and any(marker.lower() in message.lower() for marker in GEMINI_UNAVAILABLE_MARKERS):
        code = ErrorCode.UPSTREAM_UNAVAILABLE
    else:
        code = status_error_code(status)
    return GenerationError(code, upstream_status=status, upstream_detail=message)


async def call_gemini(
    prompt: str,
    model: str,
    settings: Settings,
    style: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    aspect_ratio: str | None = None,
    search_types: tuple[str, ...] = (),
    reference_images: list[ReferenceImage] | None = None,
) -> tuple[bytes, str]:
    """Call LiteLLM Proxy (OpenAI-compatible chat+modalities) and return (image_bytes, format_ext)."""
    content = f"{prompt}, style: {style}" if style else prompt

    payload: dict[str, object] = {
        "model": f"gemini/{model}",
        "messages": [{"role": "user", "content": gemini_content(content, reference_images)}],
        "modalities": ["text", "image"],
        "cache": {"no-cache": True, "no-store": True},
    }
    if aspect_ratio:
        payload["imageConfig"] = {"aspectRatio": aspect_ratio}
    if search_types:
        payload["tools"] = [google_search_tool(search_types)]

    url = f"{settings.litellm_base_url}/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {settings.litellm_api_key}",
    }

    resp = await post_with_retries(
        url,
        headers,
        payload,
        model=model,
        provider="litellm",
        http_client=http_client,
        timeout_seconds=settings.model_timeout_seconds,
        estimate_fn=lambda _req, body: gemini_estimate(model, body),
    )

    if resp.status_code != 200:
        raise gemini_http_error(resp)

    data = json_body(resp, "litellm")
    if search_types:
        search_stats.set(search_summary(data))
    choices = data.get("choices") or []
    if not choices:
        raise GenerationError(ErrorCode.NO_IMAGE_RETURNED, upstream_detail="no choices in LiteLLM response")

    finish_reason = choices[0].get("finish_reason")
    message = choices[0].get("message") or {}
    images = message.get("images") or []

    for img in images:
        data_url = img.get("image_url", {}).get("url", "")
        if data_url.startswith("data:"):
            header, _, b64_data = data_url.partition(",")
            mime_type = header.split(";")[0].replace("data:", "")
            image_bytes = base64.b64decode(b64_data)
            fmt = mime_type.split("/")[-1] if "/" in mime_type else "png"
            return image_bytes, fmt

    detail = f"finish_reason={finish_reason} content={str(message.get('content') or '')[:300]!r}"
    if finish_reason == "content_filter":
        raise GenerationError(ErrorCode.CONTENT_FILTERED, upstream_detail=detail)
    raise GenerationError(ErrorCode.NO_IMAGE_RETURNED, upstream_detail=detail)
