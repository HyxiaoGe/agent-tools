from __future__ import annotations

import asyncio
import hashlib
import math
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import anyio
import httpx
import structlog

from src.config import Settings
from src.models.errors import ErrorCode
from src.models.identity import CallerIdentity
from src.models.lifetime import RequestLifetime
from src.models.request import MAX_REFERENCE_IMAGES, GenerateRequest
from src.models.response import GenerateResponse, ReferenceSearchInfo, StoredGenerateResult
from src.services.admission import AdmissionError, generation_admission
from src.services.budget import CLEANUP_TIMEOUT_SECONDS, current_budget, generation_scope
from src.services.cache import CacheService, compute_cache_key
from src.services.image_store import ImageRecord, ImageStore, UnsupportedImage
from src.services.metrics import (
    CACHE_HITS,
    FALLBACKS,
    GENERATION_DURATION,
    GENERATION_ERRORS,
    REQUEST_COUNT,
)
from src.services.prompt_store import load_model_prompt
from src.services.providers import (
    ARK_MAX_RATIO,
    ARK_PRO_LOW_PRICE_PIXELS,
    QWEN_MAX_PIXELS,
    QWEN_MAX_RATIO,
    GenerationError,
    call_gemini,
    call_qwen_images,
    call_seedream_images,
    model_timeout,
    resolve_ark_size,
    resolve_qwen_size,
    supports_info_aspect_ratio,
)
from src.services.providers.common import (
    MAX_RETRIES,
    ModelAttempt,
    UsageRun,
)
from src.services.providers.common import (
    caller_identity as _caller_identity,
)
from src.services.providers.common import (
    get_log_fields as _get_log_fields,
)
from src.services.providers.common import (
    log_fields as _log_fields,
)
from src.services.providers.common import (
    model_attempt as _model_attempt,
)
from src.services.providers.common import (
    parse_ratio as _parse_ratio,
)
from src.services.providers.common import (
    search_stats as _search_stats,
)
from src.services.providers.common import (
    upstream_attempts as _upstream_attempts,
)
from src.services.providers.common import (
    usage_run as _usage_run,
)
from src.services.quota import QuotaExceeded, QuotaUnavailable, release, reserve, seconds_until_reset
from src.services.reference_search import GENERATION_TTL, SearchOutcome, find_references
from src.services.references import ReferenceImage, ReferenceImageError, image_size, load_reference_images
from src.services.routing import RoutingPolicy, current_policy
from src.services.usage import usage_store

# Backward-compatible aliases imported by existing unit/contract tests.
_resolve_ark_size = resolve_ark_size
_resolve_qwen_size = resolve_qwen_size

__all__ = [
    "ARK_PRO_LOW_PRICE_PIXELS",
    "GenerationError",
    "MAX_RETRIES",
    "OwnedTarget",
    "QWEN_MAX_PIXELS",
    "QWEN_MAX_RATIO",
    "_resolve_ark_size",
    "_resolve_fallback",
    "_resolve_qwen_size",
    "_supports_aspect_ratio",
    "call_gemini",
    "call_qwen_images",
    "call_seedream_images",
    "closest_aspect_ratio",
    "handle_generate",
    "save_image",
    "tool_aspect_ratios",
]


@dataclass(frozen=True)
class OwnedTarget:
    """/v2/mcp：出的图存进 ImageStore、归调用方产品；source 是要改的那张（本产品的图），source_data 是它的内容。"""

    store: ImageStore
    source: ImageRecord | None = None
    source_data: bytes | None = None


logger = structlog.get_logger()

# Appended to the prompt when reference_subject found images (approved wording).
REFERENCE_HINT = "参考图是 {subject} 的真实照片，外观以它为准。"

# 每日上游额度用的 Redis；由 _handle_generate 设置
_quota_redis: ContextVar[object | None] = ContextVar("quota_redis", default=None)

NO_FALLBACK = "none"

FALLBACK_CODES = frozenset({ErrorCode.CONTENT_FILTERED, ErrorCode.UPSTREAM_UNAVAILABLE, ErrorCode.QUOTA_EXCEEDED})


def save_image(image_bytes: bytes, gen_id: str, fmt: str, storage_dir: str) -> str:
    """Save image to disk under its generation id and return the filename."""
    filename = f"{gen_id}.{fmt}"
    path = Path(storage_dir) / filename
    path.write_bytes(image_bytes)
    logger.info("image_saved", path=str(path), size=len(image_bytes))
    return filename


def _cached_response(cached: dict, requested_model: str) -> GenerateResponse:
    _get_log_fields().update(artifact_app_id=cached.get("app_id"), artifact_subject=cached.get("subject"))
    return GenerateResponse(
        id=cached["id"],
        image_url=cached["image_url"],
        model=cached["model"],
        requested_model=requested_model,
        fallback_used=cached["model"] != requested_model,
        grounding_used=cached.get("grounding_used", False),
        cached=True,
        created_at=cached["created_at"],
        reference_images_used=cached.get("reference_images_used") or [],
        reference_search=cached.get("reference_search"),
    )


async def handle_generate(
    request: GenerateRequest,
    settings: Settings,
    cache: CacheService,
    http_client: httpx.AsyncClient | None = None,
    entry: str = "rest",
    lifetime: RequestLifetime | None = None,
    caller: CallerIdentity | None = None,
    owned: OwnedTarget | None = None,
) -> GenerateResponse | StoredGenerateResult:
    """设置独立身份上下文；落盘记账失败时不提交新的上游请求。owned 见 OwnedTarget，不传是旧的公开静态图。"""
    if caller is None or caller.auth_method != "service_key" or caller.app_id not in settings.products:
        raise GenerationError(ErrorCode.UNAUTHORIZED)
    policy = current_policy(settings)
    requested_model, _ = policy.resolve_initial_model(request.model, request.quality)

    started = lifetime.started_at if lifetime else time.monotonic()
    path = settings.usage_db_path or str(Path(settings.storage_dir).parent / "usage.sqlite3")
    store = usage_store(path, settings.usage_retention_days) if settings.usage_enabled else None
    if store and lifetime is None:
        lifetime = RequestLifetime(started_at=started)
    run = UsageRun(str(uuid.uuid4()), store)
    identity_token = _caller_identity.set(caller)
    usage_token = _usage_run.set(run)
    fields_token = _log_fields.set({})
    outcome, result, error_code = "error", None, None
    try:
        if store:
            try:
                await store.begin(
                    {
                        "request_id": run.request_id,
                        "app_id": caller.app_id,
                        "subject": caller.subject,
                        "principal_type": caller.principal_type,
                        "authorized_party": caller.authorized_party,
                        "auth_method": caller.auth_method,
                        "scene": caller.scene,
                        "correlation_id": caller.correlation_id,
                        "entry": entry,
                        "requested_model": requested_model,
                    }
                )
            except Exception:
                raise GenerationError(ErrorCode.USAGE_UNAVAILABLE) from None
        result = await _handle_generate(request, policy, settings, cache, http_client, entry, lifetime, owned)
        outcome = "cached" if result.cached else "success"
        return result
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except GenerationError as exc:
        error_code = exc.code.value
        raise
    except Exception:
        error_code = ErrorCode.INTERNAL_ERROR.value
        raise
    finally:
        if store:
            record = {
                **_get_log_fields(),
                "outcome": outcome,
                "error_code": error_code,
                "generation_id": result.id if result else _get_log_fields().get("generation_id"),
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
            if result:
                record["model"] = result.model
            try:
                remaining = max(0, settings.generation_timeout_seconds - (time.monotonic() - started))
                with anyio.move_on_after(min(0.5, remaining), shield=True):
                    await store.finish(run.request_id, record)
            except Exception:
                logger.error("usage_request_update_failed", request_id=run.request_id)
        _log_fields.reset(fields_token)
        _usage_run.reset(usage_token)
        _caller_identity.reset(identity_token)


async def _handle_generate(
    request: GenerateRequest,
    policy: RoutingPolicy,
    settings: Settings,
    cache: CacheService,
    http_client: httpx.AsyncClient | None,
    entry: str,
    lifetime: RequestLifetime | None,
    owned: OwnedTarget | None = None,
) -> GenerateResponse | StoredGenerateResult:
    """Generate (or fetch from cache) and emit one ``generation_finished`` summary log."""
    started = lifetime.started_at if lifetime is not None else time.monotonic()
    _upstream_attempts.set(0)
    _search_stats.set(None)
    _quota_redis.set(cache.redis)
    requested_model, model_source = policy.resolve_initial_model(request.model, request.quality)
    fields: dict[str, object] = {
        "request_id": _usage_run.get().request_id,
        "entry": entry,
        "requested_model": requested_model,
        "quality": request.quality,
        "model_source": model_source,
        "routing_source": policy.source,
        "total_budget_seconds": settings.generation_timeout_seconds,
        "stage": "validation",
        "aspect_ratio": request.aspect_ratio,
        "size": request.size,
        "grounding": request.grounding,
        "no_cache": request.no_cache,
        "reference_subject": request.reference_subject,
        "owned": owned is not None,
        "source_image_id": owned.source.id if owned and owned.source else None,
        "prompt_len": len(request.prompt),
        "prompt_sha8": hashlib.sha256(request.prompt.encode()).hexdigest()[:8],
        "fallback_model": request.fallback_model,
        "fallback_source": None,
    }
    caller = _caller_identity.get()
    fields.update(
        app_id=caller.app_id,
        subject=caller.subject,
        principal_type=caller.principal_type,
        authorized_party=caller.authorized_party,
        auth_method=caller.auth_method,
        scene=caller.scene,
        correlation_id=caller.correlation_id,
    )
    _log_fields.set(fields)

    def finish(level: str, **extra: object) -> None:
        getattr(logger, level)(
            "generation_finished",
            **fields,
            **extra,
            attempts=_upstream_attempts.get(),
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    try:
        try:
            async with generation_scope(settings, lifetime):
                _validate(request, requested_model, policy)
                fields["stage"] = "admission"
                try:
                    async with generation_admission(cache.redis, settings, caller):
                        result = await _generate(request, requested_model, policy, settings, cache, http_client, owned)
                except AdmissionError as exc:
                    raise GenerationError(exc.code, retry_after=exc.retry_after) from None
        except TimeoutError:
            REQUEST_COUNT.labels(model=fields.get("active_model") or requested_model, status="error").inc()
            raise GenerationError(
                ErrorCode.UPSTREAM_TIMEOUT,
                "Generation exceeded the total time budget.",
                model=fields.get("active_model") or requested_model,
                upstream_detail="total generation deadline exceeded",
                fallback_from=(fields["fallback_tried"][0] if fields.get("fallback_tried") else None),
            ) from None
    except GenerationError as e:
        e.model = e.model or requested_model
        finish(
            "warning",
            outcome="error",
            model=e.model,
            error_code=e.code.value,
            upstream_status=e.upstream_status,
            upstream_detail=e.upstream_detail,
            fallback_from=e.fallback_from,
            **(_search_stats.get() or {}),
        )
        raise
    except asyncio.CancelledError:
        REQUEST_COUNT.labels(model=fields.get("active_model") or requested_model, status="cancelled").inc()
        finish(
            "warning",
            outcome="cancelled",
            model=fields.get("active_model") or requested_model,
            cancel_reason="client_disconnected" if lifetime and lifetime.disconnected.is_set() else "caller_cancelled",
        )
        raise
    except Exception:
        finish("exception", outcome="error", model=requested_model, error_code=ErrorCode.INTERNAL_ERROR.value)
        raise
    finish(
        "info",
        outcome="cached" if result.cached else "success",
        model=result.model,
        fallback_used=result.fallback_used,
        grounding_used=result.grounding_used,
        id=result.id,
        **(_search_stats.get() or {}),
    )
    return result


def _supports_aspect_ratio(model: str, aspect_ratio: str, policy: RoutingPolicy | None = None) -> bool:
    if policy is not None:
        return policy.supports_aspect_ratio(model, aspect_ratio)
    from src.config import SUPPORTED_MODELS

    return supports_info_aspect_ratio(SUPPORTED_MODELS[model], aspect_ratio)


def _check_aspect_ratio(model: str, aspect_ratio: str, field: str, policy: RoutingPolicy) -> None:
    info = policy.models[model]
    allowed = info.aspect_ratios
    if allowed is not None and aspect_ratio not in allowed:
        raise GenerationError(
            ErrorCode.INVALID_PARAMS,
            f"aspect_ratio '{aspect_ratio}' is not supported by {model}. Supported: {', '.join(allowed)}.",
            fields=[field],
        )
    if info.endpoint_type == "images" and not policy.supports_aspect_ratio(model, aspect_ratio):
        ratio = _parse_ratio(aspect_ratio)
        if ratio is None or not 1 / ARK_MAX_RATIO <= ratio[0] / ratio[1] <= ARK_MAX_RATIO:
            raise GenerationError(
                ErrorCode.INVALID_PARAMS,
                "Seedream aspect_ratio must be between 1:16 and 16:1.",
                fields=[field],
            )


def tool_aspect_ratios(settings: Settings) -> tuple[str, ...]:
    """/v2/mcp 开放给模型的比例：主模型、两档 quality 和默认备用链上每个模型都接受的那些。"""
    return current_policy(settings).tool_aspect_ratios()


def closest_aspect_ratio(width: int, height: int, ratios: tuple[str, ...]) -> str:
    """改图没填比例时沿用原图形状：取 ratios 里和原图最接近的（对数距离）。"""
    if width <= 0 or height <= 0 or not ratios:
        return "1:1"
    target = math.log(width / height)

    def distance(ratio: str) -> float:
        w, h = _parse_ratio(ratio) or (1, 1)
        return abs(math.log(w / h) - target)

    return min(ratios, key=distance)


def _validate(request: GenerateRequest, model: str, policy: RoutingPolicy) -> None:
    if model not in policy.models:
        raise GenerationError(
            ErrorCode.MODEL_NOT_FOUND,
            f"Model '{model}' not found. Use GET /v1/models for available models.",
            fields=["model"],
        )
    _check_aspect_ratio(model, request.aspect_ratio, "aspect_ratio", policy)


def _resolve_fallback(
    request: GenerateRequest,
    model: str,
    settings: Settings,
    policy: RoutingPolicy | None = None,
) -> tuple[list[str], str]:
    """Effective fallback chain and where it came from ('request', 'default' or 'none')."""
    active = policy or current_policy(settings)
    fallback = request.fallback_model
    if fallback == NO_FALLBACK:
        return [], "none"
    if fallback is None:
        chain = [
            m for m in active.fallback_models if m != model and active.supports_aspect_ratio(m, request.aspect_ratio)
        ]
        return chain, "default" if chain else "none"
    if fallback not in active.models:
        raise GenerationError(
            ErrorCode.INVALID_PARAMS,
            f"fallback_model '{fallback}' not found. Use GET /v1/models for available models.",
            fields=["fallback_model"],
        )
    if fallback == model:
        raise GenerationError(
            ErrorCode.INVALID_PARAMS,
            "fallback_model must differ from model.",
            fields=["fallback_model"],
        )
    _check_aspect_ratio(fallback, request.aspect_ratio, "fallback_model", active)
    return [fallback], "request"


def _grounding_applies(request: GenerateRequest, model: str, policy: RoutingPolicy) -> bool:
    return request.grounding and policy.models[model].grounding


def _fallback_reserve(fallbacks: list[str], settings: Settings) -> float:
    if not fallbacks:
        return 0
    return max(settings.fallback_reserve_seconds, model_timeout(fallbacks[0], settings))


@dataclass(frozen=True)
class PromptRenderContext:
    """单次请求的提示词渲染上下文：在真正调用某个模型时再按该模型的 TOML 模板组装报文，主备回退互不串味。"""

    is_edit: bool = False
    has_found_references: bool = False
    subject_start_index: int = 1


async def _call_model(
    request: GenerateRequest,
    model: str,
    policy: RoutingPolicy,
    settings: Settings,
    http_client: httpx.AsyncClient | None,
    references: list[ReferenceImage],
    *,
    prompt_ctx: PromptRenderContext = PromptRenderContext(),
    reserve_seconds: float = 0,
) -> tuple[bytes, str]:
    """One upstream generation with ``model``; counts per-model duration and errors."""
    budget = current_budget()
    if budget is not None:
        await budget.checkpoint()
    timeout = model_timeout(model, settings)
    if budget is not None:
        remaining = budget.remaining()
        reserved = remaining - reserve_seconds
        timeout = min(timeout, max(0, reserved if reserved >= settings.min_model_budget_seconds else remaining))
    _get_log_fields().update(active_model=model, model_budget_seconds=timeout, stage="generation")
    state = ModelAttempt(time.monotonic() + timeout)
    token = _model_attempt.set(state)
    reserved_day: date | None = None
    try:
        if timeout < settings.min_model_budget_seconds:
            raise GenerationError(
                ErrorCode.UPSTREAM_TIMEOUT,
                "Not enough time remains to start this model.",
                timeout_fallback_allowed=True,
            )
        reserved_day = await _reserve_quota(model, policy, settings)
        try:
            with GENERATION_DURATION.labels(model=model).time(), anyio.fail_after(timeout):
                return await _invoke_model(request, model, policy, settings, http_client, references, prompt_ctx)
        except TimeoutError:
            raise GenerationError(
                ErrorCode.UPSTREAM_TIMEOUT,
                upstream_detail=f"model deadline exceeded ({timeout:.3f}s)",
                maybe_billed=state.submitted,
                timeout_fallback_allowed=not state.response_received,
            ) from None
    except GenerationError as e:
        if reserved_day is not None and not state.submitted:
            await _release_quota(model, policy, reserved_day)
            reserved_day = None
        e.model = e.model or model
        if e.code == ErrorCode.UPSTREAM_TIMEOUT:
            logger.warning(
                "model_timed_out",
                model=model,
                maybe_billed=e.maybe_billed,
                timeout_fallback_allowed=e.timeout_fallback_allowed,
                remaining_seconds=budget.remaining() if budget is not None else None,
            )
        GENERATION_ERRORS.labels(model=model, error_type=e.code.value).inc()
        raise
    except BaseException:
        if reserved_day is not None and not state.submitted:
            with anyio.CancelScope(shield=True):
                await _release_quota(model, policy, reserved_day)
            reserved_day = None
        raise
    finally:
        _model_attempt.reset(token)


async def _reserve_quota(model: str, policy: RoutingPolicy, settings: Settings) -> date | None:
    redis = _quota_redis.get()
    if redis is None:
        return None
    try:
        return await reserve(redis, settings, policy.provider_for_model(model), limits=policy.daily_limits)
    except QuotaExceeded as e:
        raise GenerationError(
            ErrorCode.QUOTA_EXCEEDED, upstream_detail=str(e), retry_after=seconds_until_reset()
        ) from None
    except QuotaUnavailable:
        raise GenerationError(ErrorCode.ADMISSION_UNAVAILABLE) from None


async def _release_quota(model: str, policy: RoutingPolicy, day: date) -> None:
    redis = _quota_redis.get()
    if redis is not None:
        await release(redis, policy.provider_for_model(model), day)


async def _invoke_model(
    request: GenerateRequest,
    model: str,
    policy: RoutingPolicy,
    settings: Settings,
    http_client: httpx.AsyncClient | None,
    references: list[ReferenceImage],
    prompt_ctx: PromptRenderContext = PromptRenderContext(),
) -> tuple[bytes, str]:
    info = policy.models[model]
    prompt_cfg = load_model_prompt(info.id, info.provider, settings)
    rendered_prompt = prompt_cfg.render(
        request.prompt,
        style=request.style,
        is_edit=prompt_ctx.is_edit,
        reference_subject=request.reference_subject,
        has_found_references=prompt_ctx.has_found_references,
        subject_start_index=prompt_ctx.subject_start_index,
    )
    kwargs = dict(
        prompt=rendered_prompt,
        model=model,
        settings=settings,
        style=None,
        http_client=http_client,
        aspect_ratio=request.aspect_ratio,
        reference_images=references,
    )
    if info.endpoint_type == "dashscope":
        return await call_qwen_images(**kwargs, size=request.size, prompt_extend=prompt_cfg.parameters.prompt_extend)
    if info.endpoint_type == "images":
        return await call_seedream_images(
            **kwargs, size=request.size, model_info=info, timeout_seconds=model_timeout(model, settings)
        )
    return await call_gemini(**kwargs, search_types=info.search_types if request.grounding else ())


async def _load_references(
    request: GenerateRequest, settings: Settings, http_client: httpx.AsyncClient | None
) -> list[ReferenceImage]:
    if not request.reference_images:
        return []
    started = time.perf_counter()
    try:
        if http_client is None:
            async with httpx.AsyncClient() as client:
                references = await load_reference_images(request.reference_images, settings, client)
        else:
            references = await load_reference_images(request.reference_images, settings, http_client)
    except ReferenceImageError as e:
        raise GenerationError(ErrorCode.INVALID_PARAMS, e.message, fields=["reference_images"]) from None
    _get_log_fields().update(
        reference_count=len(references),
        reference_bytes=sum(len(r.data) for r in references),
        reference_ms=int((time.perf_counter() - started) * 1000),
    )
    return references


async def _find_references(
    request: GenerateRequest,
    caller_count: int,
    settings: Settings,
    cache: CacheService,
    http_client: httpx.AsyncClient | None,
) -> SearchOutcome | None:
    if not request.reference_subject:
        return None
    started = time.perf_counter()
    slots = MAX_REFERENCE_IMAGES - caller_count
    if http_client is None:
        async with httpx.AsyncClient() as client:
            outcome = await find_references(
                request.reference_subject, slots, settings, cache.redis, client, request.no_cache
            )
    else:
        outcome = await find_references(
            request.reference_subject, slots, settings, cache.redis, http_client, request.no_cache
        )
    _get_log_fields().update(
        reference_search_status=outcome.status,
        reference_search_cached=outcome.cached,
        reference_candidates=outcome.candidates,
        reference_accepted=outcome.accepted,
        reference_found_count=len(outcome.images),
        reference_search_total_ms=int((time.perf_counter() - started) * 1000),
        **outcome.log,
    )
    return outcome


def _falls_back(e: GenerationError) -> bool:
    if e.code == ErrorCode.UPSTREAM_TIMEOUT:
        return e.timeout_fallback_allowed
    return e.code in FALLBACK_CODES and not e.maybe_billed


async def _generate_with_fallback(
    request: GenerateRequest,
    model: str,
    fallbacks: list[str],
    policy: RoutingPolicy,
    settings: Settings,
    http_client: httpx.AsyncClient | None,
    references: list[ReferenceImage],
    prompt_ctx: PromptRenderContext = PromptRenderContext(),
) -> tuple[bytes, str, str]:
    try:
        image_bytes, fmt = await _call_model(
            request,
            model,
            policy,
            settings,
            http_client,
            references,
            prompt_ctx=prompt_ctx,
            reserve_seconds=_fallback_reserve(fallbacks, settings),
        )
        return image_bytes, fmt, model
    except GenerationError as e:
        if not fallbacks or not _falls_back(e):
            raise
        first_failure = {"model": model, "code": e.code.value}

    tried: list[dict[str, str]] = [first_failure]
    _get_log_fields()["fallback_tried"] = tried
    previous = model
    for i, fallback in enumerate(fallbacks):
        budget = current_budget()
        if budget is not None:
            await budget.checkpoint()
            if budget.remaining() < settings.min_model_budget_seconds:
                raise GenerationError(
                    ErrorCode.UPSTREAM_TIMEOUT,
                    "Not enough time remains to start a backup model.",
                    model=previous,
                    fallback_from=first_failure,
                )
        logger.info("fallback_started", from_model=previous, to_model=fallback, reason=tried[-1]["code"])
        try:
            image_bytes, fmt = await _call_model(
                request, fallback, policy, settings, http_client, references, prompt_ctx=prompt_ctx
            )
        except GenerationError as e:
            FALLBACKS.labels(from_model=model, to_model=fallback, outcome="error").inc()
            tried.append({"model": fallback, "code": e.code.value})
            if i == len(fallbacks) - 1 or not _falls_back(e):
                e.fallback_from = first_failure
                raise
            previous = fallback
            continue
        FALLBACKS.labels(from_model=model, to_model=fallback, outcome="success").inc()
        return image_bytes, fmt, fallback
    raise AssertionError("unreachable: the loop returns or raises")


async def _from_cache(
    cached: dict, model: str, owned: OwnedTarget | None
) -> GenerateResponse | StoredGenerateResult | None:
    if owned is None:
        return _cached_response(cached, model)
    caller = _caller_identity.get()
    copy = await owned.store.copy(
        cached.get("id", ""), app_id=caller.app_id, edited_from=owned.source.id if owned.source else None
    )
    if copy is None:
        logger.info("owned_cache_stale", cached_id=cached.get("id"))
        return None
    _get_log_fields().update(generation_id=copy.id, artifact_app_id=caller.app_id, artifact_subject=caller.subject)
    return StoredGenerateResult(
        image=copy.public(),
        requested_model=model,
        fallback_used=copy.model != model,
        grounding_used=cached.get("grounding_used", False),
        cached=True,
        reference_search=cached.get("reference_search"),
    )


async def _save_owned(
    owned: OwnedTarget,
    image_bytes: bytes,
    actual_model: str,
    model: str,
    grounding_used: bool,
    reference_search: ReferenceSearchInfo | None,
    cache: CacheService,
    cache_key: str,
    outcome: SearchOutcome | None,
) -> StoredGenerateResult:
    caller = _caller_identity.get()
    try:
        record = await owned.store.save(
            app_id=caller.app_id,
            data=image_bytes,
            model=actual_model,
            edited_from=owned.source.id if owned.source else None,
        )
    except UnsupportedImage:
        raise GenerationError(
            ErrorCode.NO_IMAGE_RETURNED,
            "The model returned an image in an unsupported format.",
            model=actual_model,
            upstream_detail="owned image: unsupported format or unreadable size",
        ) from None
    _get_log_fields().update(
        generation_id=record.id,
        artifact_app_id=caller.app_id,
        artifact_subject=caller.subject,
        output_size=f"{record.width}x{record.height}",
    )
    metadata = {
        "id": record.id,
        "model": actual_model,
        "grounding_used": grounding_used,
        "created_at": record.created_at,
        "reference_search": reference_search.model_dump() if reference_search else None,
        "app_id": caller.app_id,
        "subject": caller.subject,
    }
    await cache.set_cached(cache_key, metadata, ttl=GENERATION_TTL.get(outcome.status) if outcome else None)
    REQUEST_COUNT.labels(model=actual_model, status="success").inc()
    return StoredGenerateResult(
        image=record.public(),
        requested_model=model,
        fallback_used=actual_model != model,
        grounding_used=grounding_used,
        cached=False,
        reference_search=reference_search,
    )


async def _generate(
    request: GenerateRequest,
    model: str,
    policy: RoutingPolicy,
    settings: Settings,
    cache: CacheService,
    http_client: httpx.AsyncClient | None,
    owned: OwnedTarget | None = None,
) -> GenerateResponse | StoredGenerateResult:
    """Orchestrate generation: validate → cache check → generate (with fallback) → save → cache set."""
    _validate(request, model, policy)
    _get_log_fields()["stage"] = "cache"
    fallbacks, fallback_source = _resolve_fallback(request, model, settings, policy)
    fallback_key = ",".join(fallbacks) or None
    _get_log_fields().update(fallback_model=fallback_key, fallback_source=fallback_source)

    cache_key = compute_cache_key(
        request.prompt,
        model,
        request.aspect_ratio,
        request.size,
        request.style,
        fallback_key,
        request.grounding,
        request.reference_images,
        request.reference_subject,
        namespace=f"owned:{_caller_identity.get().app_id}" if owned else _caller_identity.get().app_id,
        source_image=owned.source.id if owned and owned.source else None,
    )

    lock_token: str | None = None
    if not request.no_cache:
        cached = await cache.get_cached(cache_key)
        hit = await _from_cache(cached, model, owned) if cached is not None else None
        if hit is not None:
            CACHE_HITS.inc()
            REQUEST_COUNT.labels(model=model, status="cached").inc()
            return hit

        lock_token = await cache.acquire_lock(cache_key, ttl=math.ceil(settings.generation_timeout_seconds) + 5)
        if lock_token is None:
            cached = await cache.wait_for_cached(cache_key)
            hit = await _from_cache(cached, model, owned) if cached is not None else None
            if hit is not None:
                return hit
            raise GenerationError(ErrorCode.GENERATION_IN_PROGRESS)

    try:
        _get_log_fields()["stage"] = "references"
        references = await _load_references(request, settings, http_client)
        is_edit = bool(owned is not None and owned.source is not None and owned.source_data is not None)
        if is_edit:
            assert owned is not None and owned.source is not None and owned.source_data is not None
            references = [ReferenceImage(owned.source.mime_type, owned.source_data), *references]
        subject_start_index = len(references) + 1
        outcome = await _find_references(request, len(references), settings, cache, http_client)
        reference_urls = list(request.reference_images or [])
        reference_search = None
        has_found_refs = bool(outcome is not None and outcome.images)
        if outcome is not None:
            if outcome.images:
                _get_log_fields()["reference_hint_added"] = True
            references += outcome.images
            reference_urls += outcome.urls
            reference_search = ReferenceSearchInfo(
                status=outcome.status,
                cached=outcome.cached,
                candidates=outcome.candidates,
                accepted=outcome.accepted,
            )
        prompt_ctx = PromptRenderContext(
            is_edit=is_edit,
            has_found_references=has_found_refs,
            subject_start_index=subject_start_index,
        )
        image_bytes, fmt, actual_model = await _generate_with_fallback(
            request, model, fallbacks, policy, settings, http_client, references, prompt_ctx=prompt_ctx
        )

        budget = current_budget()
        if budget is not None:
            await budget.checkpoint()
        _get_log_fields()["stage"] = "persist"

        grounding_used = _grounding_applies(request, actual_model, policy)
        if owned is not None:
            return await _save_owned(
                owned, image_bytes, actual_model, model, grounding_used, reference_search, cache, cache_key, outcome
            )
        gen_id = str(uuid.uuid4())
        filename = save_image(image_bytes, gen_id, fmt, settings.storage_dir)
        caller = _caller_identity.get()
        _get_log_fields().update(generation_id=gen_id, artifact_app_id=caller.app_id, artifact_subject=caller.subject)
        dimensions = image_size(image_bytes)
        if dimensions:
            _get_log_fields()["output_size"] = f"{dimensions[0]}x{dimensions[1]}"

        image_url = f"{settings.static_url_prefix}/{filename}"
        created_at = datetime.now(UTC).isoformat()

        metadata = {
            "id": gen_id,
            "image_url": image_url,
            "model": actual_model,
            "grounding_used": grounding_used,
            "created_at": created_at,
            "reference_images_used": reference_urls,
            "reference_search": reference_search.model_dump() if reference_search else None,
            "app_id": caller.app_id,
            "subject": caller.subject,
        }
        await cache.set_cached(cache_key, metadata, ttl=GENERATION_TTL.get(outcome.status) if outcome else None)

        REQUEST_COUNT.labels(model=actual_model, status="success").inc()
        return GenerateResponse(
            id=gen_id,
            image_url=image_url,
            model=actual_model,
            requested_model=model,
            fallback_used=actual_model != model,
            grounding_used=grounding_used,
            cached=False,
            created_at=created_at,
            reference_images_used=reference_urls,
            reference_search=reference_search,
        )
    except GenerationError as e:
        REQUEST_COUNT.labels(model=e.model or model, status="error").inc()
        raise
    finally:
        if lock_token is not None:
            budget = current_budget()
            cleanup = (
                min(budget.cleanup_timeout, budget.cleanup_remaining())
                if budget is not None
                else CLEANUP_TIMEOUT_SECONDS
            )
            try:
                with anyio.move_on_after(cleanup, shield=True) as cleanup_scope:
                    await cache.release_lock(cache_key, lock_token)
                if cleanup_scope.cancelled_caught:
                    logger.warning("generation_lock_release_timed_out", cache_key=cache_key)
            except Exception:
                logger.warning("generation_lock_release_failed", cache_key=cache_key)
