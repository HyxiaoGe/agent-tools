from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress

import httpx
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import AuthError, authenticate, authorize_service, validate_service_headers
from app.config import Settings, Upstream
from app.daily_report import run_daily_report_loop
from app.feishu import send_feishu_text
from app.limits import DailyLimiter
from app.proxy import consumes_quota, counts_as_call, forward, is_mcp_path, mcp_tool_name, record_usage
from app.usage import UsageStore

_LOG_FIELDS = ("service", "app_id", "path", "tool", "status", "outcome", "duration_ms", "request_id")


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {"level": record.levelname.lower(), "event": record.getMessage(), "logger": record.name}
        for field in _LOG_FIELDS:
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def _configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(_JsonFormatter())
    logger = logging.getLogger("gateway")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False


# 各服务的健康检查：search / reader 只在专用网络里，监控只能经网关探测。
_HEALTH_PATHS = {
    "image": "v1/health",
    "search": "health",
    "reader": "health",
    "amap": "health",
    "context7": "health",
    "weather": "health",
    "flyai": "health",
    "tmap": "health",
    "maps": "health",
    "sandbox": "health",
    "feishu": "health",
}
logger = logging.getLogger("gateway")


def _is_public(service: str, path: str, method: str) -> bool:
    if method not in {"GET", "HEAD"}:
        return False
    # 生图结果图片本身就是公开地址（返回给前端直接加载），调用方按同一入口下载时不需要密钥。
    return (service == "image" and path.startswith("static/")) or _HEALTH_PATHS.get(service) == path


def _is_invalid_path(path: str) -> bool:
    # 拒绝 . / .. 路径段（防借公开前缀绕过鉴权）、空路径段（防 // 触发 InvalidURL 或绕过黑名单）、反斜杠和控制字符。
    if path.startswith("/") or "//" in path:
        return True
    if any(ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in path):
        return True
    return any(segment in {".", ".."} for segment in path.split("/"))


_COMMON_INTERNAL_PATHS = frozenset({"docs", "redoc", "openapi.json", "metrics", "usage"})
_SERVICE_INTERNAL_PATHS: dict[str, frozenset[str]] = {
    "search": frozenset({"cache", "providers"}),
    "image": frozenset({"v1/quota"}),
}


def _is_internal_path(service: str, path: str) -> bool:
    """各服务仅供内网日报/监控读取的运维与文档路径，不向外部产品密钥开放。"""
    stripped = path.strip("/")
    if stripped in _COMMON_INTERNAL_PATHS or stripped.startswith("usage/"):
        return True
    return stripped in _SERVICE_INTERNAL_PATHS.get(service, frozenset())


def _max_body_bytes(settings: Settings, service: str) -> int:
    return settings.sandbox_max_request_body_bytes if service == "sandbox" else settings.max_request_body_bytes


def _client(upstream: Upstream, settings: Settings, transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=upstream.base_url,
        transport=transport,
        timeout=httpx.Timeout(upstream.timeout_seconds, pool=settings.pool_wait_seconds),
        limits=httpx.Limits(
            max_connections=upstream.max_connections, max_keepalive_connections=upstream.max_connections
        ),
        # 上游可能在内网走宿主代理，网关到上游一律直连。
        trust_env=False,
        follow_redirects=False,
    )


def create_app(
    config: Settings | None = None, transports: Mapping[str, httpx.AsyncBaseTransport] | None = None
) -> FastAPI:
    settings = config or Settings()
    upstreams = settings.upstreams()
    transports = transports or {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _configure_logging()
        app.state.clients = {name: _client(up, settings, transports.get(name)) for name, up in upstreams.items()}
        app.state.usage = UsageStore(settings.usage_db_path, settings.usage_retention_days)
        alert_webhook = settings.limit_alert_webhook.get_secret_value().strip()
        alert = (
            functools.partial(
                send_feishu_text,
                alert_webhook,
                settings.limit_alert_sign_secret.get_secret_value().strip(),
                purpose="limit_alert",
            )
            if alert_webhook
            else None
        )
        app.state.limiter = DailyLimiter(
            settings.daily_limits(),
            settings.usage_db_path,
            settings.limit_alert_ratio,
            alert,
            product_limits=settings.product_daily_limits(),
        )
        # 配了日报 webhook 才起定时任务；单 worker 部署，哪天已发记在状态文件里，重启不重发。
        report_task = None
        if settings.daily_report_webhook.get_secret_value().strip():
            report_task = asyncio.create_task(run_daily_report_loop(settings, app.state.clients))
        try:
            yield
        finally:
            if report_task is not None:
                report_task.cancel()
                with suppress(asyncio.CancelledError):
                    await report_task
            await app.state.limiter.aclose()
            for client in app.state.clients.values():
                await client.aclose()
            app.state.usage.close()

    app = FastAPI(title="agent-tools gateway", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.api_route("/{service}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def proxy(service: str, path: str, request: Request) -> Response:
        upstream = upstreams.get(service)
        if upstream is None:
            return JSONResponse({"error": "not_found", "message": "Unknown service."}, status_code=404)
        if _is_invalid_path(path):
            return JSONResponse({"error": "invalid_path", "message": "Invalid request path."}, status_code=400)
        try:
            caller = None if _is_public(service, path, request.method) else authenticate(settings, request.headers)
            if caller is not None:
                authorize_service(settings, caller, service)
                validate_service_headers(service, request.headers)
        except AuthError as exc:
            if exc.status_code == 403:
                logger.warning("service_not_allowed", extra={"service": service, "app_id": caller.app_id})
            headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
            return JSONResponse(
                {"error": exc.code, "message": exc.message}, status_code=exc.status_code, headers=headers
            )
        if _is_internal_path(service, path):
            return JSONResponse({"error": "not_found", "message": "Not found."}, status_code=404)
        max_bytes = _max_body_bytes(settings, service)
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                return JSONResponse(
                    {"error": "payload_too_large", "message": "Request body too large."}, status_code=413
                )
            if chunk:
                chunks.append(chunk)
        payload = chunks[0] if len(chunks) == 1 else (b"".join(chunks) if chunks else b"")
        chunks.clear()
        tool = mcp_tool_name(path, payload, request.method) if is_mcp_path(path) else None
        on_settled = None
        if caller is not None and counts_as_call(service, path, tool):
            limiter = request.app.state.limiter
            decision = await limiter.admit(service, caller.app_id)
            if not decision.allowed:
                await record_usage(
                    request.app.state.usage,
                    request,
                    caller,
                    service=service,
                    path=path,
                    tool=tool,
                    status=429,
                    outcome="limited",
                    duration_ms=0,
                )
                whose = "this product's" if decision.scope == "product" else "its"
                return JSONResponse(
                    {
                        "error": "daily_limit_exceeded",
                        "message": f"{service} reached {whose} daily call limit; it resets at 00:00 Asia/Shanghai.",
                    },
                    status_code=429,
                    headers={"Retry-After": str(decision.retry_after)},
                )

            def on_settled(outcome: str) -> None:
                # 连接池满没转出去、服务声明没调上游的，退回刚占的这一次
                if not consumes_quota(outcome):
                    limiter.release(service, caller.app_id, decision)

        return await forward(
            request,
            service=service,
            path=path,
            upstream=upstream,
            client=request.app.state.clients[service],
            caller=caller,
            body=payload,
            tool=tool,
            usage=request.app.state.usage,
            on_settled=on_settled,
        )

    return app
