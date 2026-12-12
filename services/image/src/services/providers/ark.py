"""火山方舟（Seedream）生图适配器。"""

from __future__ import annotations

import base64
import math
import os

import httpx

from src.config import SUPPORTED_MODELS, ModelInfo, Settings
from src.models.errors import ErrorCode
from src.services.providers.common import (
    GenerationError,
    caller_identity,
    json_body,
    log_fields,
    parse_ratio,
    post_with_retries,
    status_error_code,
    upstream_error_fields,
)
from src.services.references import ReferenceImage, _sniff_mime
from src.services.usage import ark_estimate

ARK_SIZE_ALIGN = 32
ARK_MAX_RATIO = 16
ARK_PRO_LOW_PRICE_PIXELS = 2_610_000


def _ceil_align(value: float) -> int:
    return int(math.ceil(value / ARK_SIZE_ALIGN) * ARK_SIZE_ALIGN)


def resolve_ark_size(
    aspect_ratio: str | None,
    size: str | None,
    model: str = "doubao-seedream-4-5",
    model_info: ModelInfo | None = None,
) -> str:
    """Use size's pixel budget and aspect_ratio's shape within this model's limits."""
    info = model_info or SUPPORTED_MODELS[model]
    aw, ah = parse_ratio(aspect_ratio) or parse_ratio(size) or (1, 1)
    ratio = aw / ah
    if not 1 / ARK_MAX_RATIO <= ratio <= ARK_MAX_RATIO:
        raise GenerationError(
            ErrorCode.INVALID_PARAMS,
            "Seedream aspect_ratio must be between 1:16 and 16:1.",
            fields=["aspect_ratio"],
        )
    sw, sh = parse_ratio(size) or (1024, 1024)
    target = min(max(sw * sh, info.ark_min_pixels), info.ark_max_pixels)
    ceiling = info.ark_max_pixels
    if model == "doubao-seedream-5-0-pro" and target <= ARK_PRO_LOW_PRICE_PIXELS:
        ceiling = min(ceiling, ARK_PRO_LOW_PRICE_PIXELS)
    long_ratio = max(ratio, 1 / ratio)
    short = _ceil_align(math.sqrt(target / long_ratio))
    long = _ceil_align(short * long_ratio)
    while short * long > ceiling:
        short -= ARK_SIZE_ALIGN
        long = _ceil_align(short * long_ratio)
    w, h = (long, short) if ratio >= 1 else (short, long)
    return f"{w}x{h}"


def ark_http_error(resp: httpx.Response) -> GenerationError:
    ark_code, message = upstream_error_fields(resp)
    status = resp.status_code
    if "SensitiveContent" in ark_code:
        code = ErrorCode.CONTENT_FILTERED
    elif status == 403 and ark_code in {"AccountOverdueError", "OperationDenied.ServiceOverdue"}:
        code = ErrorCode.UPSTREAM_UNAVAILABLE
    else:
        code = status_error_code(status)
    return GenerationError(code, upstream_status=status, upstream_detail=f"{ark_code}: {message}".strip(": "))


def _ark_attempt_details(payload: dict, data: dict) -> dict:
    details = ark_estimate(payload, data)
    usage = data.get("usage")
    if isinstance(usage, dict):
        details.update(
            {
                k: v
                for k, v in usage.items()
                if k in {"input_images", "generated_images", "output_tokens", "total_tokens"} and type(v) is int
            }
        )
    return details


async def call_seedream_images(
    prompt: str,
    model: str,
    settings: Settings,
    style: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    aspect_ratio: str | None = None,
    size: str | None = None,
    reference_images: list[ReferenceImage] | None = None,
    *,
    model_info: ModelInfo | None = None,
    timeout_seconds: float | None = None,
) -> tuple[bytes, str]:
    """Call Volcengine Ark for Seedream; return image bytes and detected format."""
    caller = caller_identity.get()
    product = settings.products.get(caller.app_id) if caller is not None else None
    if product is None:
        raise GenerationError(ErrorCode.CONFIG_MISSING)
    ark_key = os.environ.get(product.ark_key_env, "").strip()
    alias, resource_id = product.ark_key_alias, product.ark_resource_id
    if not ark_key:
        raise GenerationError(ErrorCode.CONFIG_MISSING, upstream_detail="Product Ark key is not configured")
    log_fields.get({}).update(credential_alias=alias, credential_resource_id=resource_id)

    content = f"{prompt}, style: {style}" if style else prompt
    info = model_info or SUPPORTED_MODELS[model]
    payload: dict[str, object] = {
        "model": info.ark_model_id or settings.ark_model_id,
        "prompt": content,
        "size": resolve_ark_size(aspect_ratio, size, model, model_info=info),
        "response_format": "b64_json",
        "watermark": False,
    }
    if info.sequential_param:
        payload["sequential_image_generation"] = "disabled"
    if reference_images:
        uris = [ref.data_uri for ref in reference_images]
        payload["image"] = uris[0] if len(uris) == 1 else uris

    url = f"{settings.ark_base_url}/images/generations"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {ark_key}",
    }

    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else (
            settings.seedream_pro_timeout_seconds
            if model == "doubao-seedream-5-0-pro"
            else settings.model_timeout_seconds
        )
    )
    log_fields.get({}).update(ark_model=payload["model"], ark_size=payload["size"])
    resp = await post_with_retries(
        url,
        headers,
        payload,
        model=model,
        provider="ark",
        http_client=http_client,
        timeout_seconds=effective_timeout,
        estimate_fn=_ark_attempt_details,
    )
    log_fields.get({})["ark_request_id"] = resp.headers.get("x-tt-logid") or resp.headers.get("x-request-id")

    if resp.status_code != 200:
        raise ark_http_error(resp)

    data = json_body(resp, "ark")
    log_fields.get({})["ark_usage"] = data.get("usage")
    items = data.get("data", [])
    if items:
        b64_data = items[0].get("b64_json")
        if b64_data:
            image_bytes = base64.b64decode(b64_data)
            mime = _sniff_mime(image_bytes)
            log_fields.get({})["ark_output_size"] = items[0].get("size")
            return image_bytes, mime.split("/")[-1] if mime else "jpeg"

    raise GenerationError(ErrorCode.NO_IMAGE_RETURNED, upstream_detail="no b64_json in Ark response")
