"""上游 Provider 共用的请求重试、截止时间、记账与错误辅助函数。"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

import anyio
import httpx
import structlog

from src.models.errors import ERROR_SPECS, ErrorCode
from src.models.identity import CallerIdentity
from src.services.budget import current_budget
from src.services.usage import UsageStore

logger = structlog.get_logger()

MAX_RETRIES = 2


@dataclass
class UsageRun:
    request_id: str
    store: UsageStore | None


@dataclass
class ModelAttempt:
    deadline: float
    submitted: bool = False
    response_received: bool = False


caller_identity: ContextVar[CallerIdentity | None] = ContextVar("caller_identity", default=None)
usage_run: ContextVar[UsageRun | None] = ContextVar("usage_run", default=None)
model_attempt: ContextVar[ModelAttempt | None] = ContextVar("model_attempt", default=None)
upstream_attempts: ContextVar[int] = ContextVar("upstream_attempts", default=0)
search_stats: ContextVar[dict[str, object] | None] = ContextVar("search_stats", default=None)
log_fields: ContextVar[dict[str, object]] = ContextVar("log_fields")


def get_log_fields() -> dict[str, object]:
    """返回当前请求的日志上下文字典；未初始化时返回独立空字典，避免无参 get() 抛 LookupError 或污染共享默认对象。"""
    current = log_fields.get(None)
    return current if current is not None else {}


class GenerationError(Exception):
    """Raised when image generation fails; carries a caller-facing ErrorCode.

    ``message`` defaults to the code's fixed text. ``upstream_detail`` holds the
    raw upstream wording for logs only and is never returned to callers.
    """

    def __init__(
        self,
        code: ErrorCode,
        message: str | None = None,
        *,
        model: str | None = None,
        upstream_status: int | None = None,
        upstream_detail: str | None = None,
        fields: list[str] | None = None,
        fallback_from: dict[str, str] | None = None,
        maybe_billed: bool = False,
        timeout_fallback_allowed: bool = False,
        retry_after: int | None = None,
    ):
        spec = ERROR_SPECS[code]
        self.code = code
        self.message = message or spec.message
        self.status_code = spec.http_status
        self.retryable = spec.retryable
        self.model = model
        self.upstream_status = upstream_status
        self.upstream_detail = upstream_detail[:500] if upstream_detail else None
        self.fields = fields
        self.retry_after = retry_after
        self.fallback_from = fallback_from
        self.maybe_billed = maybe_billed
        self.timeout_fallback_allowed = timeout_fallback_allowed
        super().__init__(self.message)


def parse_ratio(value: str | None) -> tuple[int, int] | None:
    """Parse ``"W:H"`` or ``"WxH"`` into a positive ``(w, h)`` tuple, else None."""
    if not value:
        return None
    m = re.fullmatch(r"(\d{1,5})[:x](\d{1,5})", value.strip())
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return None
    return w, h


def upstream_error_fields(resp: httpx.Response) -> tuple[str, str]:
    """Best-effort ``(error.code, error.message)`` from an OpenAI-style error body."""
    try:
        err = resp.json().get("error")
    except Exception:
        err = None
    if not isinstance(err, dict):
        return "", resp.text[:500]
    return str(err.get("code") or ""), str(err.get("message") or "")


def json_body(resp: httpx.Response, provider: str) -> dict:
    """Parse a 200 body; a non-JSON or non-object body counts as 'no image'."""
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise GenerationError(
            ErrorCode.NO_IMAGE_RETURNED, upstream_detail=f"non-JSON {provider} body: {resp.text[:200]!r}"
        )
    return data


def status_error_code(status: int) -> ErrorCode:
    # 402: our provider balance is exhausted -- the provider is down for us until topped up.
    if status in (402, 429) or status >= 500:
        return ErrorCode.UPSTREAM_UNAVAILABLE
    return ErrorCode.UPSTREAM_ERROR


async def post_with_retries(
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    model: str,
    provider: str,
    http_client: httpx.AsyncClient | None = None,
    *,
    timeout_seconds: float = 60,
    estimate_fn: Callable[[dict, dict], dict] | None = None,
) -> httpx.Response:
    """Retry only connection/pool failures, inside the model and request deadlines."""
    resp = None
    for attempt in range(1, MAX_RETRIES + 2):
        budget = current_budget()
        if budget is not None:
            await budget.checkpoint()
        else:
            await anyio.lowlevel.checkpoint()
        state = model_attempt.get()
        if state is not None and state.deadline <= time.monotonic():
            raise GenerationError(ErrorCode.UPSTREAM_TIMEOUT, timeout_fallback_allowed=True)
        remaining = min(timeout_seconds, max(0.001, state.deadline - time.monotonic())) if state else timeout_seconds
        timeout = httpx.Timeout(remaining, connect=min(5, remaining), pool=min(5, remaining))
        run = usage_run.get()
        attempt_id = None
        if run and run.store:
            fields = get_log_fields()
            alias = fields.get("credential_alias") if provider == "ark" else f"shared-{provider}"
            try:
                attempt_id = await run.store.start_attempt(
                    run.request_id,
                    {
                        "model": model,
                        "provider": provider,
                        "credential_alias": alias,
                        "credential_resource_id": fields.get("credential_resource_id") if provider == "ark" else None,
                    },
                )
            except Exception:
                raise GenerationError(ErrorCode.USAGE_UNAVAILABLE) from None
        attempt_started = time.monotonic()

        async def record_attempt(
            outcome: str, *, run=run, attempt_id=attempt_id, attempt_started=attempt_started, **extra
        ) -> None:
            if run and run.store and attempt_id:
                try:
                    with anyio.move_on_after(0.5, shield=True):
                        await run.store.finish_attempt(
                            attempt_id,
                            {
                                "outcome": outcome,
                                "duration_ms": int((time.monotonic() - attempt_started) * 1000),
                                **extra,
                            },
                        )
                except Exception:
                    logger.error("usage_attempt_update_failed", request_id=run.request_id, attempt_id=attempt_id)

        upstream_attempts.set(upstream_attempts.get() + 1)
        logger.info("upstream_request", provider=provider, model=model, attempt=attempt)
        try:
            if budget is not None:
                await budget.checkpoint()
            if state is not None:
                state.submitted = True
            if http_client is not None:
                resp = await http_client.post(url, headers=headers, json=payload, timeout=timeout)
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.post(url, headers=headers, json=payload)
            if state is not None:
                state.response_received = resp.status_code == 200
            details: dict[str, object] = {
                "http_status": resp.status_code,
                "upstream_request_id": resp.headers.get("x-tt-logid") or resp.headers.get("x-request-id"),
            }
            if resp.status_code == 200 and estimate_fn is not None:
                try:
                    data = resp.json()
                    if isinstance(data, dict):
                        details.update(estimate_fn(payload, data))
                except ValueError:
                    pass
            await record_attempt("response", **details)
            break
        except httpx.TimeoutException as e:
            logger.warning("upstream_timeout", provider=provider, model=model, attempt=attempt)
            safe_to_retry = isinstance(e, (httpx.ConnectTimeout, httpx.PoolTimeout))
            if safe_to_retry and state is not None:
                state.submitted = False
            await record_attempt("not_submitted" if safe_to_retry else "timeout")
            if safe_to_retry and attempt < MAX_RETRIES + 1:
                await asyncio.sleep(2)
                continue
            raise GenerationError(
                ErrorCode.UPSTREAM_TIMEOUT,
                upstream_detail=f"{provider} timed out after {attempt} attempts",
                maybe_billed=not safe_to_retry,
                timeout_fallback_allowed=True,
            ) from None
        except httpx.ConnectError:
            if state is not None:
                state.submitted = False
            await record_attempt("not_submitted")
            logger.warning("upstream_connect_error", provider=provider, model=model, attempt=attempt)
            if attempt < MAX_RETRIES + 1:
                await asyncio.sleep(2)
                continue
            raise GenerationError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                upstream_detail=f"cannot connect to {provider} after {MAX_RETRIES + 1} attempts",
            ) from None
        except httpx.TransportError as e:
            await record_attempt("transport_error")
            raise GenerationError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                upstream_detail=f"{provider} transport error: {type(e).__name__}",
                maybe_billed=True,
            ) from None
        except asyncio.CancelledError:
            await record_attempt("cancelled" if state is None or state.submitted else "not_submitted")
            raise
    assert resp is not None
    return resp
