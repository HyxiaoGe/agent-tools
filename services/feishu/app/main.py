"""飞书 MCP 服务入口：无状态 JSON MCP（`/mcp`）、健康检查（`/health`）与模式 B 换票接口（`POST /v1/oauth/token`）。

自身不做产品鉴权，只接入专用网络 `agent-tools-internal`，经统一网关 `/feishu/...` 访问。
未触发任何飞书上游 HTTP 请求的响应由 ASGI 中间件统一附加 `x-upstream-calls: 0`，网关据此免除配额扣减。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.client import (
    FeishuClient,
    FeishuError,
    bind_upstream_tracker,
    build_no_cookie_http_client,
    restore_upstream_tracker,
)
from app.config import Settings
from app.mcp_server import FeishuService, build_mcp
from app.redaction import configure_logging, uvicorn_log_config

logger = logging.getLogger("feishu")

NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class UpstreamCallsHeaderMiddleware:
    """当本次请求没有向飞书发出过任何 HTTP 请求时，在响应头追加 `x-upstream-calls: 0`。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        tracker, ctx_token = bind_upstream_tracker(scope)

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start" and not tracker.called:
                headers = list(message.get("headers") or [])
                if not any(name.lower() == b"x-upstream-calls" for name, _ in headers):
                    headers.append((b"x-upstream-calls", b"0"))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            restore_upstream_tracker(ctx_token)


class OAuthTokenRequest(BaseModel):
    grant_type: Literal["authorization_code", "refresh_token"]
    code: str | None = Field(default=None, max_length=2048)
    code_verifier: str | None = Field(default=None, max_length=256)
    redirect_uri: str | None = Field(default=None, max_length=2048)
    refresh_token: str | None = Field(default=None, max_length=8192)
    scope: str | None = Field(default=None, max_length=2048)


def create_app(
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    resolved = settings or Settings()
    app_secret = resolved.feishu_app_secret.get_secret_value().strip()
    secrets = (app_secret,) if app_secret else ()
    configure_logging(secrets)

    http = build_no_cookie_http_client(resolved.upstream_timeout_seconds, transport=transport)
    client = FeishuClient(resolved, http)
    service = FeishuService(client)
    # 必须开启 json_response=True：SSE 模式会在工具运行前先发响应头，无法根据是否调用过上游回写 x-upstream-calls: 0。
    mcp_app = build_mcp(service).http_app(path="/mcp", stateless_http=True, json_response=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(secrets)
        if not resolved.app_credentials_configured:
            logger.warning("feishu_not_configured: FEISHU_APP_ID / FEISHU_APP_SECRET missing")
        try:
            async with mcp_app.lifespan(app):
                yield
        finally:
            await http.aclose()

    app = FastAPI(title="agent-tools feishu", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(UpstreamCallsHeaderMiddleware)
    app.state.settings = resolved
    app.state.client = client
    app.state.service = service

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """只做本地配置完整性检查，不向飞书开放平台发起请求。"""
        return {
            "status": "ok",
            "configured": resolved.configured,
            "app_credentials_configured": resolved.app_credentials_configured,
            "doc_base_configured": resolved.doc_base_configured,
            "default_folder_configured": resolved.default_folder_configured,
        }

    @app.post("/v1/oauth/token")
    async def oauth_token(body: OAuthTokenRequest) -> JSONResponse:
        """模式 B 内部换票与续期接口：经网关鉴权后供业务产品后端调用，`FEISHU_APP_SECRET` 不出本服务。"""
        try:
            result = await client.exchange_or_refresh_oauth_token(
                grant_type=body.grant_type,
                code=body.code,
                code_verifier=body.code_verifier,
                redirect_uri=body.redirect_uri,
                refresh_token=body.refresh_token,
                scope=body.scope,
            )
        except FeishuError as err:
            payload: dict[str, Any] = {"error": err.code, "message": err.message}
            if err.feishu_code is not None:
                payload["feishu_code"] = err.feishu_code
            return JSONResponse(payload, status_code=err.status_code, headers=NO_STORE_HEADERS)
        except Exception:
            logger.exception("feishu_oauth_token_crashed")
            return JSONResponse(
                {"error": "unavailable", "message": "Feishu OAuth token exchange is temporarily unavailable."},
                status_code=502,
                headers=NO_STORE_HEADERS,
            )
        return JSONResponse(result, status_code=200, headers=NO_STORE_HEADERS)

    app.mount("/", mcp_app)
    return app


def main() -> None:
    settings = Settings()
    app_secret = settings.feishu_app_secret.get_secret_value().strip()
    secrets = (app_secret,) if app_secret else ()
    configure_logging(secrets)
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=settings.port,
        access_log=False,
        log_config=uvicorn_log_config(secrets),
    )


if __name__ == "__main__":
    main()
