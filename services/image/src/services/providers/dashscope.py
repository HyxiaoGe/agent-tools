"""阿里云百炼（DashScope Qwen-Image）生图适配器。"""

from __future__ import annotations

import math

import httpx

from src.config import Settings
from src.models.errors import ErrorCode
from src.services.providers.common import (
    GenerationError,
    json_body,
    log_fields,
    parse_ratio,
    post_with_retries,
    status_error_code,
    upstream_error_fields,
)
from src.services.references import ReferenceImage, _sniff_mime
from src.services.usage import qwen_estimate

QWEN_MAX_PIXELS = 1024 * 1024
QWEN_SIZE_ALIGN = 16
QWEN_MAX_RATIO = 8
QWEN_DOWNLOAD_TIMEOUT = 60.0
_QWEN_FILTER_MARKERS = ("DataInspection", "data_inspection", "IPInfringement")


def resolve_qwen_size(aspect_ratio: str | None, size: str | None) -> str:
    """Largest ``WxH`` on the 16px grid that keeps the ratio within the 1k budget."""
    aw, ah = parse_ratio(aspect_ratio) or parse_ratio(size) or (1, 1)
    ratio = min(max(aw / ah, 1 / QWEN_MAX_RATIO), QWEN_MAX_RATIO)
    height = math.sqrt(QWEN_MAX_PIXELS / ratio)
    w = int(ratio * height) // QWEN_SIZE_ALIGN * QWEN_SIZE_ALIGN
    h = int(height) // QWEN_SIZE_ALIGN * QWEN_SIZE_ALIGN
    w, h = min(w, QWEN_MAX_RATIO * h), min(h, QWEN_MAX_RATIO * w)
    return f"{w}x{h}"


def qwen_http_error(resp: httpx.Response) -> GenerationError:
    qwen_code, message = upstream_error_fields(resp)
    if not qwen_code:
        try:
            body = resp.json()
            qwen_code, message = str(body.get("code") or ""), str(body.get("message") or message)
        except Exception:
            pass
    status = resp.status_code
    filtered = any(marker in qwen_code or marker in message for marker in _QWEN_FILTER_MARKERS)
    code = ErrorCode.CONTENT_FILTERED if filtered else status_error_code(status)
    return GenerationError(code, upstream_status=status, upstream_detail=f"{qwen_code}: {message}".strip(": "))


def qwen_image_url(data: dict) -> str | None:
    try:
        content = data["output"]["choices"][0]["message"]["content"]
        return next((part["image"] for part in content if isinstance(part, dict) and part.get("image")), None)
    except (KeyError, IndexError, TypeError):
        return None


async def call_qwen_images(
    prompt: str,
    model: str,
    settings: Settings,
    style: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    aspect_ratio: str | None = None,
    size: str | None = None,
    reference_images: list[ReferenceImage] | None = None,
    *,
    prompt_extend: bool = False,
) -> tuple[bytes, str]:
    """Call Bailian's native DashScope sync API for Qwen-Image; return (image_bytes, format)."""
    if not settings.dashscope_api_key:
        raise GenerationError(ErrorCode.CONFIG_MISSING, upstream_detail="DASHSCOPE_API_KEY is not configured")

    content = f"{prompt}, style: {style}" if style else prompt

    parts: list[dict[str, str]] = [{"image": ref.data_uri} for ref in reference_images or []]
    parts.append({"text": content})
    payload: dict[str, object] = {
        "model": model,
        "input": {"messages": [{"role": "user", "content": parts}]},
        "parameters": {
            "size": resolve_qwen_size(aspect_ratio, size).replace("x", "*"),
            "n": 1,
            "watermark": False,
            "prompt_extend": prompt_extend,
        },
    }

    url = f"{settings.dashscope_base_url}/services/aigc/multimodal-generation/generation"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {settings.dashscope_api_key}"}
    resp = await post_with_retries(
        url,
        headers,
        payload,
        model=model,
        provider="dashscope",
        http_client=http_client,
        timeout_seconds=settings.model_timeout_seconds,
        estimate_fn=qwen_estimate,
    )
    if resp.status_code != 200:
        raise qwen_http_error(resp)

    data = json_body(resp, "dashscope")
    log_fields.get({})["dashscope_usage"] = data.get("usage")
    image_url = qwen_image_url(data)
    if not image_url:
        raise GenerationError(ErrorCode.NO_IMAGE_RETURNED, upstream_detail="no image url in DashScope response")

    try:
        if http_client is not None:
            result = await http_client.get(image_url, timeout=QWEN_DOWNLOAD_TIMEOUT)
        else:
            async with httpx.AsyncClient(timeout=QWEN_DOWNLOAD_TIMEOUT) as client:
                result = await client.get(image_url)
    except httpx.HTTPError as e:
        raise GenerationError(
            ErrorCode.UPSTREAM_UNAVAILABLE,
            upstream_detail=f"DashScope result download failed: {type(e).__name__}",
            maybe_billed=True,
        ) from None
    mime = _sniff_mime(result.content) if result.status_code == 200 else None
    if mime is None:
        raise GenerationError(
            ErrorCode.NO_IMAGE_RETURNED, upstream_detail=f"DashScope result download: HTTP {result.status_code}"
        )
    return result.content, mime.split("/")[1]
