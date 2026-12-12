"""统一分发各生图上游（Gemini / 方舟 Seedream / 百炼 Qwen-Image）。"""

from __future__ import annotations

import httpx

from src.config import ModelInfo, Settings
from src.models.request import GenerateRequest
from src.services.providers.ark import (
    ARK_MAX_RATIO,
    ARK_PRO_LOW_PRICE_PIXELS,
    ARK_SIZE_ALIGN,
    call_seedream_images,
    resolve_ark_size,
)
from src.services.providers.common import GenerationError, parse_ratio
from src.services.providers.dashscope import (
    QWEN_DOWNLOAD_TIMEOUT,
    QWEN_MAX_PIXELS,
    QWEN_MAX_RATIO,
    QWEN_SIZE_ALIGN,
    call_qwen_images,
    resolve_qwen_size,
)
from src.services.providers.gemini import call_gemini
from src.services.references import ReferenceImage


def model_timeout(model: str, settings: Settings) -> float:
    return (
        settings.seedream_pro_timeout_seconds if model == "doubao-seedream-5-0-pro" else settings.model_timeout_seconds
    )


def supports_info_aspect_ratio(info: ModelInfo, aspect_ratio: str) -> bool:
    if info.aspect_ratios is not None:
        return aspect_ratio in info.aspect_ratios
    if info.endpoint_type == "images":
        ratio = parse_ratio(aspect_ratio)
        return ratio is not None and 1 / ARK_MAX_RATIO <= ratio[0] / ratio[1] <= ARK_MAX_RATIO
    if info.endpoint_type == "dashscope":
        ratio = parse_ratio(aspect_ratio)
        return ratio is not None and 1 / QWEN_MAX_RATIO <= ratio[0] / ratio[1] <= QWEN_MAX_RATIO
    return True


async def invoke_provider(
    request: GenerateRequest,
    info: ModelInfo,
    settings: Settings,
    http_client: httpx.AsyncClient | None,
    references: list[ReferenceImage],
) -> tuple[bytes, str]:
    kwargs = dict(
        prompt=request.prompt,
        model=info.id,
        settings=settings,
        style=request.style,
        http_client=http_client,
        aspect_ratio=request.aspect_ratio,
        reference_images=references,
    )
    if info.endpoint_type == "dashscope":
        return await call_qwen_images(**kwargs, size=request.size)
    if info.endpoint_type == "images":
        return await call_seedream_images(
            **kwargs,
            size=request.size,
            model_info=info,
            timeout_seconds=model_timeout(info.id, settings),
        )
    return await call_gemini(**kwargs, search_types=info.search_types if request.grounding else ())


__all__ = [
    "ARK_MAX_RATIO",
    "ARK_PRO_LOW_PRICE_PIXELS",
    "ARK_SIZE_ALIGN",
    "GenerationError",
    "QWEN_DOWNLOAD_TIMEOUT",
    "QWEN_MAX_PIXELS",
    "QWEN_MAX_RATIO",
    "QWEN_SIZE_ALIGN",
    "call_gemini",
    "call_qwen_images",
    "call_seedream_images",
    "invoke_provider",
    "model_timeout",
    "resolve_ark_size",
    "resolve_qwen_size",
    "supports_info_aspect_ratio",
]
