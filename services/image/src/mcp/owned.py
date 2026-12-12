"""MCP 工具 generate_image（/v2/mcp）：产品经网关 /image/v2/mcp 给自己的模型用。旧的 /mcp 契约不动。

工具描述、各参数说明以及成功/失败防幻觉话术全部外置在 `src/prompts/mcp_v2.toml`，
并支持通过 `storage/prompts/mcp_v2.toml` 在运行期按文件 mtime 零重启热覆盖。

这个模块不用 `from __future__ import annotations`：比例的 Literal 启动时才算出来，注解要是真的类型。
"""

from contextlib import suppress
from typing import Annotated, Literal

import structlog
from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.types import ToolAnnotations
from pydantic import Field, ValidationError

from src import __version__
from src.config import Settings
from src.mcp.server import request_context
from src.models.errors import ERROR_SPECS, ErrorCode, validation_error_fields
from src.models.request import GenerateRequest, ImageQuality
from src.models.response import StoredGenerateResult
from src.services.cache import CacheService
from src.services.generator import (
    GenerationError,
    OwnedTarget,
    closest_aspect_ratio,
    handle_generate,
)
from src.services.image_store import ImageStore
from src.services.prompt_store import McpV2Prompts, clean_text, load_mcp_v2_prompts
from src.services.routing import current_policy, get_watcher

logger = structlog.get_logger()

TOOL_NAME = "generate_image"
MAX_PROMPT_CHARS = 1000
MAX_STYLE_CHARS = 60
MAX_REFERENCE_SUBJECT_CHARS = 80

_DEFAULT_PROMPTS, _ = load_mcp_v2_prompts(None)
_active_settings: Settings | None = None
_active_cache: CacheService | None = None
_active_store: ImageStore | None = None
_active_http_client = None
_last_prompt_override_sig: tuple[int, int] | None = None


class _RoutingAndPromptRefreshMiddleware(Middleware):
    """在 tools/list 和 tools/call 前检查 routing.json 与 mcp_v2.toml 是否变更，即时刷新比例枚举与工具说明。"""

    async def _refresh(self) -> None:
        global _last_prompt_override_sig
        if _active_settings is None:
            return
        policy = current_policy(_active_settings)
        prompts, sig = load_mcp_v2_prompts(_active_settings)
        if sig != _last_prompt_override_sig and _active_cache is not None and _active_store is not None:
            _last_prompt_override_sig = sig
            _register_owned_tool(
                policy.tool_aspect_ratios(),
                _active_settings,
                _active_cache,
                _active_store,
                _active_http_client,
                prompts=prompts,
            )

    async def on_list_tools(self, context, call_next):  # noqa: ANN001, ANN201
        await self._refresh()
        return await call_next(context)

    async def on_call_tool(self, context, call_next):  # noqa: ANN001, ANN201
        await self._refresh()
        return await call_next(context)


owned_mcp = FastMCP(
    "image-service",
    version=__version__,
    instructions=clean_text(_DEFAULT_PROMPTS.server.instructions),
)
owned_mcp.add_middleware(_RoutingAndPromptRefreshMiddleware())


def _current_prompts() -> McpV2Prompts:
    prompts, _ = load_mcp_v2_prompts(_active_settings)
    return prompts


def success_text(
    result: StoredGenerateResult,
    reference_subject: str | None,
    edited: bool,
    prompts: McpV2Prompts | None = None,
) -> str:
    resp = (prompts or _current_prompts()).responses
    head_tpl = resp.success_edited if edited else resp.success_generated
    text = clean_text(head_tpl).format(image_id=result.image.id)
    status = result.reference_search.status if result.reference_search else None
    if reference_subject and status in ("none_accepted", "search_failed"):
        text += " " + clean_text(resp.reference_missing_note).format(reference_subject=reference_subject)
    closing = resp.success_closing_edited if edited else resp.success_closing_generated
    return text + " " + clean_text(closing)


def failure_text(
    code: ErrorCode,
    message: str,
    fallback_from: dict[str, str] | None,
    prompts: McpV2Prompts | None = None,
) -> str:
    resp = (prompts or _current_prompts()).responses
    no_img = " " + clean_text(resp.no_image_suffix)
    retryable = ERROR_SPECS[code].retryable
    first = (fallback_from or {}).get("code")
    if code == ErrorCode.SOURCE_IMAGE_UNAVAILABLE:
        return clean_text(resp.failure_source_image_unavailable)
    if code == ErrorCode.CONTENT_FILTERED:
        blocked = clean_text(resp.failure_content_filtered_both if first else resp.failure_content_filtered_single)
        return f"{blocked} {clean_text(resp.failure_content_filtered_guidance)}{no_img}"
    if first == ErrorCode.CONTENT_FILTERED.value:
        base = clean_text(resp.failure_after_primary_filtered).format(error_code=code.value)
        later = f" {clean_text(resp.failure_retry_later)}" if retryable else ""
        return f"{base}{later}{no_img}"
    if code == ErrorCode.QUOTA_EXCEEDED:
        return f"{clean_text(resp.failure_quota_exceeded)}{no_img}"
    if code == ErrorCode.INVALID_PARAMS:
        return f"{clean_text(resp.failure_invalid_params).format(message=message)}{no_img}"
    if retryable:
        return f"{clean_text(resp.failure_retryable).format(error_code=code.value)}{no_img}"
    return f"{clean_text(resp.failure_non_retryable).format(error_code=code.value)}{no_img}"


def failure(
    code: ErrorCode,
    message: str | None = None,
    *,
    fields: list[str] | None = None,
    fallback_from: dict[str, str] | None = None,
    retry_after: int | None = None,
    prompts: McpV2Prompts | None = None,
) -> ToolResult:
    spec = ERROR_SPECS[code]
    message = message or spec.message
    error: dict[str, object] = {"code": code.value, "message": message, "retryable": spec.retryable}
    if fields:
        error["fields"] = fields
    if fallback_from:
        error["fallback_from"] = fallback_from
    if retry_after is not None:
        error["retry_after"] = retry_after
    return ToolResult(
        content=failure_text(code, message, fallback_from, prompts=prompts),
        structured_content={"ok": False, "error": error},
    )


def success(
    result: StoredGenerateResult,
    reference_subject: str | None,
    edited: bool,
    prompts: McpV2Prompts | None = None,
) -> ToolResult:
    return ToolResult(
        content=success_text(result, reference_subject, edited, prompts=prompts),
        structured_content={"ok": True, **result.model_dump()},
    )


def _optional(value: str | None) -> str | None:
    """空字符串、全是空格的可选参数按没填处理。"""
    value = " ".join(value.split()) if value else None
    return value or None


def _register_owned_tool(
    ratios: tuple[str, ...],
    settings: Settings,
    cache: CacheService,
    store: ImageStore,
    http_client=None,  # noqa: ANN001
    *,
    prompts: McpV2Prompts | None = None,
) -> tuple[str, ...]:
    active_prompts = prompts if prompts is not None else load_mcp_v2_prompts(settings)[0]
    owned_mcp.instructions = clean_text(active_prompts.server.instructions)
    params = active_prompts.parameters
    AspectRatio = Literal[ratios]  # noqa: N806

    async def generate_image(
        prompt: Annotated[str, Field(min_length=1, max_length=MAX_PROMPT_CHARS, description=clean_text(params.prompt))],
        aspect_ratio: Annotated[AspectRatio | None, Field(description=clean_text(params.aspect_ratio))] = None,
        style: Annotated[str | None, Field(max_length=MAX_STYLE_CHARS, description=clean_text(params.style))] = None,
        regenerate: Annotated[bool, Field(description=clean_text(params.regenerate))] = False,
        reference_subject: Annotated[
            str | None,
            Field(max_length=MAX_REFERENCE_SUBJECT_CHARS, description=clean_text(params.reference_subject)),
        ] = None,
        quality: Annotated[ImageQuality | None, Field(description=clean_text(params.quality))] = None,
        source_image_id: Annotated[
            str | None, Field(max_length=64, description=clean_text(params.source_image_id))
        ] = None,
    ) -> ToolResult:
        call_prompts, _ = load_mcp_v2_prompts(settings)
        lifetime, caller = request_context()
        if caller is None:
            return failure(ErrorCode.UNAUTHORIZED, prompts=call_prompts)
        source = data = None
        if (source_id := _optional(source_image_id)) is not None:
            source = await store.get(caller.app_id, source_id)
            data = await store.read(source) if source else None
            if data is None:
                logger.info("source_image_unavailable", app_id=caller.app_id, found=source is not None)
                return failure(ErrorCode.SOURCE_IMAGE_UNAVAILABLE, prompts=call_prompts)
        ratio = aspect_ratio or (closest_aspect_ratio(source.width, source.height, ratios) if source else "1:1")
        subject = _optional(reference_subject)
        try:
            request = GenerateRequest(
                prompt=prompt,
                aspect_ratio=ratio,
                style=_optional(style),
                quality=quality,
                grounding=True,
                no_cache=regenerate,
                reference_subject=subject,
            )
        except ValidationError as e:
            errors = e.errors()
            return failure(
                ErrorCode.INVALID_PARAMS,
                errors[0].get("msg") if errors else None,
                fields=validation_error_fields(errors),
                prompts=call_prompts,
            )
        try:
            result = await handle_generate(
                request,
                settings,
                cache,
                http_client=http_client,
                entry="mcp_v2",
                lifetime=lifetime,
                caller=caller,
                owned=OwnedTarget(store, source, data),
            )
        except GenerationError as e:
            return failure(
                e.code,
                e.message,
                fields=e.fields,
                fallback_from=e.fallback_from,
                retry_after=e.retry_after,
                prompts=call_prompts,
            )
        except Exception:
            return failure(ErrorCode.INTERNAL_ERROR, prompts=call_prompts)
        return success(result, subject, edited=source is not None, prompts=call_prompts)

    with suppress(KeyError):
        owned_mcp.local_provider.remove_tool(TOOL_NAME)
    owned_mcp.tool(
        name=TOOL_NAME,
        description=clean_text(active_prompts.tool.description),
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
        ),
        output_schema=None,
    )(generate_image)
    return ratios


def init_owned_mcp(
    settings: Settings,
    cache: CacheService,
    store: ImageStore,
    http_client=None,  # noqa: ANN001
) -> tuple[str, ...]:
    """按当前路由策略与 TOML 提示词注册 generate_image，监听变更自动热更新。"""
    global _active_settings, _active_cache, _active_store, _active_http_client, _last_prompt_override_sig
    _active_settings = settings
    _active_cache = cache
    _active_store = store
    _active_http_client = http_client
    prompts, sig = load_mcp_v2_prompts(settings)
    _last_prompt_override_sig = sig
    watcher = get_watcher(settings)
    watcher.set_listener(
        "owned_mcp",
        lambda policy: _register_owned_tool(policy.tool_aspect_ratios(), settings, cache, store, http_client),
    )
    policy = watcher.current(settings)
    return _register_owned_tool(policy.tool_aspect_ratios(), settings, cache, store, http_client, prompts=prompts)
