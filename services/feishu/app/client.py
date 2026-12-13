"""飞书开放平台 HTTP 客户端：双模凭证调度、应用令牌缓存与单飞刷新、OAuth v3 换票续期、上游调用标记。"""

from __future__ import annotations

import asyncio
import http.cookiejar
import logging
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

import httpx
from fastmcp.server.dependencies import get_http_request

from app.config import Settings

logger = logging.getLogger("feishu")

UPSTREAM_TRACKER_STATE_KEY = "feishu_upstream_tracker"


@dataclass
class UpstreamCallTracker:
    called: bool = False


# FastAPI 路由走当前协程 ContextVar；FastMCP 的 StreamableHTTPSessionManager 在 lifespan 级 TaskGroup
# 中经内存流执行工具，外层中间件的 ContextVar 不会跨流进入工具协程，需同时把可变 tracker 挂在
# ASGI scope["state"] 上由 get_http_request() 读取。
_UPSTREAM_TRACKER: ContextVar[UpstreamCallTracker | None] = ContextVar("feishu_upstream_tracker", default=None)

# 提前 5 分钟刷新有效期 2 小时的 tenant_access_token，避免边界时刻失效。
_TENANT_TOKEN_REFRESH_MARGIN_SECONDS = 300.0

# tenant_access_token 失效或过期的飞书错误码：触发强制刷新并重试一次。
_TENANT_TOKEN_INVALID_CODES = frozenset({99991661, 99991663, 99991664, 99991665})
# user_access_token 失效或过期的飞书错误码：直接返回 user_token_expired，绝不回落到应用身份。
_USER_TOKEN_INVALID_CODES = frozenset({20005, 99991661, 99991663, 99991664, 99991668, 99991669, 99991677})
# 权限/scope 缺失码：99991679 为用户未授予对应 OAuth scope，99991672 为应用未开通权限。
_USER_SCOPE_MISSING_CODES = frozenset({99991679})
_PERMISSION_DENIED_CODES = frozenset({99991672, 1770032, 131006, 131008, 1254302, 1061004, 1061045})
_NOT_FOUND_CODES = frozenset({1770002, 1770003, 131005, 1254003, 1254004, 1254005, 1061002})
# 飞书单应用/单文档频控既可能返回 HTTP 429，也可能返回 HTTP 400 + code=99991400。
_RATE_LIMITED_CODES = frozenset({99991400, 1254290, 1254291, 1770036})


def bind_upstream_tracker(scope: dict[str, Any]) -> tuple[UpstreamCallTracker, Token[UpstreamCallTracker | None]]:
    tracker = UpstreamCallTracker()
    state = scope.setdefault("state", {})
    if isinstance(state, dict):
        state[UPSTREAM_TRACKER_STATE_KEY] = tracker
    return tracker, _UPSTREAM_TRACKER.set(tracker)


def restore_upstream_tracker(token: Token[UpstreamCallTracker | None]) -> None:
    _UPSTREAM_TRACKER.reset(token)


def mark_upstream_called() -> None:
    tracker = _UPSTREAM_TRACKER.get()
    if tracker is not None:
        tracker.called = True
    try:
        req = get_http_request()
    except RuntimeError:
        req = None
    if req is not None:
        state = req.scope.get("state")
        if isinstance(state, dict):
            scoped_tracker = state.get(UPSTREAM_TRACKER_STATE_KEY)
            if isinstance(scoped_tracker, UpstreamCallTracker):
                scoped_tracker.called = True


def build_no_cookie_http_client(
    timeout_seconds: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """共享长连接客户端禁用 Cookie 保存，防止不同产品或不同用户的 Set-Cookie 串用。"""
    jar = http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    timeout = max(1.0, timeout_seconds)
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)),
        follow_redirects=False,
        trust_env=False,
        cookies=jar,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        transport=transport,
    )


class FeishuError(Exception):
    """已脱敏的业务或上游错误，可直接转换为 MCP ToolResult 或内部 REST 错误响应。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        status_code: int = 400,
        feishu_code: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.status_code = status_code
        self.feishu_code = feishu_code
        self.extra = extra or {}

    def to_tool_error(self) -> dict[str, Any]:
        error: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        payload: dict[str, Any] = {"ok": False, "error": error}
        payload.update(self.extra)
        return payload


def classify_openapi_error(
    http_status: int,
    feishu_code: int | None,
    *,
    using_user_token: bool,
) -> FeishuError:
    """将飞书 HTTP 状态码与业务错误码映射为稳定的内部错误码，不向模型回显飞书原始消息。"""
    if using_user_token:
        if feishu_code in _USER_SCOPE_MISSING_CODES:
            return FeishuError(
                "user_scope_missing",
                "The user's Feishu authorization lacks the required permission scope for this operation.",
                retryable=False,
                status_code=403,
                feishu_code=feishu_code,
            )
        if http_status == 401 or feishu_code in _USER_TOKEN_INVALID_CODES:
            return FeishuError(
                "user_token_expired",
                "The Feishu user access token is invalid or expired; refresh or re-authorize the user token.",
                retryable=False,
                status_code=401,
                feishu_code=feishu_code,
            )

    if http_status == 429 or feishu_code in _RATE_LIMITED_CODES:
        return FeishuError(
            "rate_limited",
            "Feishu API rate limit reached; please retry shortly.",
            retryable=True,
            status_code=429,
            feishu_code=feishu_code,
        )
    if feishu_code in _NOT_FOUND_CODES or http_status == 404:
        return FeishuError(
            "not_found",
            "The requested Feishu document, wiki node, or Bitable resource does not exist.",
            retryable=False,
            status_code=404,
            feishu_code=feishu_code,
        )
    if http_status in {401, 403} or feishu_code in _PERMISSION_DENIED_CODES:
        hint = (
            "The current Feishu user does not have permission to access this resource."
            if using_user_token
            else "The Feishu app has not been granted access to this document, folder, wiki space, or Bitable."
        )
        return FeishuError(
            "no_permission",
            hint,
            retryable=False,
            status_code=403,
            feishu_code=feishu_code,
        )
    if http_status >= 500:
        return FeishuError(
            "upstream_error",
            "Feishu Open Platform returned a temporary server error.",
            retryable=True,
            status_code=502,
            feishu_code=feishu_code,
        )
    return FeishuError(
        "feishu_api_error",
        "Feishu rejected the request; verify the resource identifier and parameters.",
        retryable=False,
        status_code=400,
        feishu_code=feishu_code,
    )


_OAUTH_ERROR_MESSAGES: dict[int, tuple[str, int, str]] = {
    20001: ("invalid_request", 400, "Missing required OAuth parameter."),
    20002: ("app_auth_failed", 502, "Feishu app credentials failed verification."),
    20003: ("invalid_code", 400, "The authorization code is invalid."),
    20004: ("expired_code", 400, "The authorization code has expired."),
    20008: ("invalid_user", 400, "The authorizing Feishu user does not exist."),
    20009: ("app_not_installed", 403, "The Feishu app is not installed for this tenant."),
    20010: ("user_not_in_app_scope", 403, "The user is outside the Feishu app's availability range."),
    20024: ("client_mismatch", 400, "The code or refresh_token does not belong to this Feishu app."),
    20026: ("invalid_refresh_token", 400, "The refresh_token is invalid."),
    20036: ("unsupported_grant_type", 400, "Unsupported grant_type."),
    20037: ("expired_refresh_token", 401, "The refresh_token has expired; prompt the user to reconnect Feishu."),
    20048: ("app_not_found", 502, "The configured Feishu app does not exist."),
    20049: ("pkce_verification_failed", 400, "PKCE code_verifier check failed."),
    20050: ("upstream_error", 502, "Feishu OAuth server returned an internal error."),
    20063: ("invalid_request", 400, "Malformed OAuth request payload."),
    20064: ("revoked_refresh_token", 401, "The refresh_token has been revoked; prompt the user to reconnect Feishu."),
    20065: ("used_code", 400, "The authorization code has already been used."),
    20066: ("invalid_user", 403, "The authorizing Feishu user status is invalid."),
    20067: ("invalid_scope", 400, "Duplicate scopes in OAuth request."),
    20068: ("invalid_scope", 400, "Requested scope exceeds user-authorized scopes."),
    20069: ("app_disabled", 403, "The Feishu app is not enabled."),
    20070: ("invalid_client_auth", 502, "Multiple client authentication methods were sent."),
    20071: ("redirect_uri_mismatch", 400, "redirect_uri does not match the authorization request."),
    20072: ("upstream_unavailable", 503, "Feishu OAuth service is temporarily unavailable."),
    20073: ("used_refresh_token", 401, "The refresh_token has already been consumed; prompt the user to reconnect."),
    20074: ("refresh_disabled", 403, "Token refresh is disabled in the Feishu app security settings."),
}


class FeishuClient:
    """封装飞书开放平台全部 HTTP 调用。"""

    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http = http
        self._token_lock = asyncio.Lock()
        self._tenant_token: str = ""
        self._tenant_expires_at: float = 0.0

    @property
    def settings(self) -> Settings:
        return self._settings

    def _require_app_credentials(self) -> tuple[str, str]:
        app_id = self._settings.feishu_app_id.strip()
        app_secret = self._settings.feishu_app_secret.get_secret_value().strip()
        if not app_id or not app_secret:
            raise FeishuError(
                "service_not_configured",
                "Feishu app credentials are not configured on the server.",
                retryable=False,
                status_code=503,
            )
        return app_id, app_secret

    async def _raw_send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        form_body: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        mark_upstream_called()
        req_timeout = timeout if timeout is not None else self._settings.upstream_timeout_seconds
        try:
            return await self._http.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                data=form_body,
                timeout=httpx.Timeout(max(0.5, req_timeout), connect=min(max(0.5, req_timeout), 5.0)),
            )
        except httpx.TimeoutException as exc:
            raise FeishuError(
                "timeout",
                "Feishu API did not respond in time.",
                retryable=True,
                status_code=504,
            ) from exc
        except httpx.TransportError as exc:
            raise FeishuError(
                "upstream_unreachable",
                "Unable to reach Feishu Open Platform.",
                retryable=True,
                status_code=502,
            ) from exc

    async def get_tenant_access_token(self, *, stale_token: str | None = None) -> str:
        """获取并内存缓存企业自建应用 `tenant_access_token`（提前 5 分钟单飞刷新）。"""
        now = time.monotonic()
        if self._tenant_token and self._tenant_token != stale_token and now < self._tenant_expires_at:
            return self._tenant_token

        app_id, app_secret = self._require_app_credentials()
        async with self._token_lock:
            now = time.monotonic()
            if self._tenant_token and self._tenant_token != stale_token and now < self._tenant_expires_at:
                return self._tenant_token

            url = f"{self._settings.feishu_base_url}/open-apis/auth/v3/tenant_access_token/internal"
            resp = await self._raw_send(
                "POST",
                url,
                json_body={"app_id": app_id, "app_secret": app_secret},
            )
            payload = _parse_json_object(resp)
            code = _int_or_none(payload.get("code"))
            token = payload.get("tenant_access_token")
            if resp.status_code != 200 or code != 0 or not isinstance(token, str) or not token.strip():
                logger.error("feishu_tenant_token_failed status=%s feishu_code=%s", resp.status_code, code)
                raise FeishuError(
                    "app_auth_failed",
                    "Failed to obtain Feishu tenant access token; check app credentials and publication status.",
                    retryable=resp.status_code >= 500 or resp.status_code == 429,
                    status_code=502,
                    feishu_code=code,
                )

            expire_seconds = float(payload.get("expire") or 7200)
            margin = (
                _TENANT_TOKEN_REFRESH_MARGIN_SECONDS
                if expire_seconds > _TENANT_TOKEN_REFRESH_MARGIN_SECONDS + 30
                else max(0.0, expire_seconds - 30.0)
            )
            self._tenant_token = token.strip()
            self._tenant_expires_at = time.monotonic() + max(10.0, expire_seconds - margin)
            return self._tenant_token

    async def request_openapi(
        self,
        method: str,
        path: str,
        *,
        user_token: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """调用 `FEISHU_BASE_URL` 下的开放平台接口，返回 `data` 字典。

        - 传入 `user_token` 时走模式 B（失败直接报 `user_token_expired` / `user_scope_missing`，绝不回落模式 A）；
        - 未传 `user_token` 时走模式 A，若飞书返回令牌失效错误码则强制刷新 `tenant_access_token` 并重试一次。
        """
        if not path.startswith("/open-apis/"):
            raise ValueError(f"Unexpected Feishu OpenAPI path: {path}")
        url = f"{self._settings.feishu_base_url}{path}"
        using_user_token = bool(user_token)

        stale_token: str | None = None
        for attempt in range(2):
            bearer = user_token if using_user_token else await self.get_tenant_access_token(stale_token=stale_token)
            resp = await self._raw_send(
                method,
                url,
                headers={"Authorization": f"Bearer {bearer}"},
                params=params,
                json_body=json_body,
                timeout=timeout,
            )
            payload = _parse_json_object(resp)
            feishu_code = _int_or_none(payload.get("code"))

            if 200 <= resp.status_code < 300 and feishu_code == 0:
                data = payload.get("data")
                return data if isinstance(data, dict) else {}

            if not using_user_token and attempt == 0 and feishu_code in _TENANT_TOKEN_INVALID_CODES:
                logger.info("feishu_tenant_token_expired_retrying feishu_code=%s", feishu_code)
                stale_token = bearer
                continue

            raise classify_openapi_error(
                resp.status_code,
                feishu_code,
                using_user_token=using_user_token,
            )

        raise FeishuError("app_auth_failed", "Feishu tenant access token refresh retry exhausted.", status_code=502)

    # ---- 具体业务接口封装 ----

    async def get_wiki_node(self, node_token: str, *, user_token: str | None = None) -> dict[str, Any]:
        data = await self.request_openapi(
            "GET",
            "/open-apis/wiki/v2/spaces/get_node",
            user_token=user_token,
            params={"token": node_token},
        )
        node = data.get("node")
        if not isinstance(node, dict) or not node.get("obj_token"):
            raise FeishuError("not_found", "Wiki node metadata was empty.", status_code=404)
        return node

    async def get_docx_metadata(self, document_id: str, *, user_token: str | None = None) -> dict[str, Any]:
        data = await self.request_openapi(
            "GET",
            f"/open-apis/docx/v1/documents/{document_id}",
            user_token=user_token,
        )
        doc = data.get("document")
        return doc if isinstance(doc, dict) else {}

    async def get_docx_markdown(self, document_id: str, *, user_token: str | None = None) -> str:
        data = await self.request_openapi(
            "GET",
            "/open-apis/docs/v1/content",
            user_token=user_token,
            params={"doc_token": document_id, "doc_type": "docx", "content_type": "markdown"},
        )
        content = data.get("content")
        if not isinstance(content, str):
            raise FeishuError(
                "upstream_error", "Feishu returned non-string document content.", retryable=True, status_code=502
            )
        return content

    async def convert_markdown_to_blocks(
        self,
        markdown: str,
        *,
        user_token: str | None = None,
        timeout: float | None = None,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        data = await self.request_openapi(
            "POST",
            "/open-apis/docx/v1/documents/blocks/convert",
            user_token=user_token,
            json_body={"content_type": "markdown", "content": markdown},
            timeout=timeout,
        )
        first_ids = data.get("first_level_block_ids")
        blocks = data.get("blocks")
        if not isinstance(first_ids, list) or not isinstance(blocks, list):
            raise FeishuError(
                "upstream_error",
                "Feishu block conversion response is missing block lists.",
                retryable=True,
                status_code=502,
            )
        return [str(x) for x in first_ids if isinstance(x, str)], [b for b in blocks if isinstance(b, dict)]

    async def create_docx_document(
        self,
        title: str,
        *,
        folder_token: str | None = None,
        user_token: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if folder_token:
            body["folder_token"] = folder_token
        data = await self.request_openapi(
            "POST",
            "/open-apis/docx/v1/documents",
            user_token=user_token,
            json_body=body,
            timeout=timeout,
        )
        doc = data.get("document")
        if not isinstance(doc, dict) or not isinstance(doc.get("document_id"), str) or not doc["document_id"]:
            raise FeishuError(
                "upstream_error", "Feishu did not return a created document_id.", retryable=True, status_code=502
            )
        return doc

    async def write_docx_descendants(
        self,
        document_id: str,
        *,
        children_id: list[str],
        descendants: list[dict[str, Any]],
        user_token: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self.request_openapi(
            "POST",
            f"/open-apis/docx/v1/documents/{document_id}/blocks/{document_id}/descendant",
            user_token=user_token,
            json_body={"children_id": children_id, "index": -1, "descendants": descendants},
            timeout=timeout,
        )

    async def list_bitable_tables(self, app_token: str, *, user_token: str | None = None) -> list[dict[str, Any]]:
        tables: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(5):
            params: dict[str, Any] = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = await self.request_openapi(
                "GET",
                f"/open-apis/bitable/v1/apps/{app_token}/tables",
                user_token=user_token,
                params=params,
            )
            items = data.get("items")
            if isinstance(items, list):
                tables.extend(item for item in items if isinstance(item, dict))
            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = str(data["page_token"])
        return tables

    async def list_bitable_fields(
        self,
        app_token: str,
        table_id: str,
        *,
        user_token: str | None = None,
    ) -> list[dict[str, Any]]:
        fields: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(5):
            params: dict[str, Any] = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = await self.request_openapi(
                "GET",
                f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
                user_token=user_token,
                params=params,
            )
            items = data.get("items")
            if isinstance(items, list):
                fields.extend(item for item in items if isinstance(item, dict))
            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = str(data["page_token"])
        return fields

    async def search_bitable_records(
        self,
        app_token: str,
        table_id: str,
        *,
        limit: int,
        page_token: str | None = None,
        view_id: str | None = None,
        filter_payload: dict[str, Any] | None = None,
        user_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page_size": limit, "user_id_type": "open_id"}
        if page_token:
            params["page_token"] = page_token
        body: dict[str, Any] = {}
        if view_id and not filter_payload:
            # 飞书规定传 filter 时 view_id 会被忽略；仅在无 filter 时附带 view_id。
            body["view_id"] = view_id
        if filter_payload:
            body["filter"] = filter_payload
        return await self.request_openapi(
            "POST",
            f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/search",
            user_token=user_token,
            params=params,
            json_body=body,
        )

    async def search_drive_objects(
        self,
        query: str,
        *,
        count: int,
        user_token: str,
    ) -> list[dict[str, Any]]:
        data = await self.request_openapi(
            "POST",
            "/open-apis/suite/docs-api/search/object",
            user_token=user_token,
            json_body={"search_key": query, "count": count, "offset": 0},
        )
        entities = data.get("docs_entities")
        return [item for item in entities if isinstance(item, dict)] if isinstance(entities, list) else []

    async def search_wiki_nodes(
        self,
        query: str,
        *,
        count: int,
        user_token: str,
    ) -> list[dict[str, Any]]:
        data = await self.request_openapi(
            "POST",
            "/open-apis/wiki/v1/nodes/search",
            user_token=user_token,
            params={"page_size": count},
            json_body={"query": query},
        )
        items = data.get("items")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    async def exchange_or_refresh_oauth_token(
        self,
        *,
        grant_type: str,
        code: str | None = None,
        code_verifier: str | None = None,
        redirect_uri: str | None = None,
        refresh_token: str | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """模式 B 内部换票与续期：调飞书 OAuth v3 端点，仅在表单体注入 `client_id` 与 `client_secret`。"""
        app_id, app_secret = self._require_app_credentials()
        form: dict[str, str] = {
            "grant_type": grant_type,
            "client_id": app_id,
            "client_secret": app_secret,
        }
        if grant_type == "authorization_code":
            if not code or not code.strip():
                raise FeishuError("invalid_request", "code is required for authorization_code grant.", status_code=400)
            form["code"] = code.strip()
            if redirect_uri and redirect_uri.strip():
                form["redirect_uri"] = redirect_uri.strip()
            if code_verifier and code_verifier.strip():
                form["code_verifier"] = code_verifier.strip()
        elif grant_type == "refresh_token":
            if not refresh_token or not refresh_token.strip():
                raise FeishuError(
                    "invalid_request", "refresh_token is required for refresh_token grant.", status_code=400
                )
            form["refresh_token"] = refresh_token.strip()
        else:
            raise FeishuError(
                "unsupported_grant_type", "grant_type must be authorization_code or refresh_token.", status_code=400
            )

        if scope and scope.strip():
            form["scope"] = scope.strip()

        resp = await self._raw_send(
            "POST",
            self._settings.feishu_oauth_token_url,
            form_body=form,
        )
        payload = _parse_json_object(resp)
        feishu_code = _int_or_none(payload.get("code"))
        access_token = payload.get("access_token")
        expires_in = _int_or_none(payload.get("expires_in"))

        if resp.status_code != 200 or feishu_code != 0 or not isinstance(access_token, str) or not access_token:
            mapped = _OAUTH_ERROR_MESSAGES.get(feishu_code or -1)
            if mapped is not None:
                err_code, status_code, msg = mapped
            elif resp.status_code >= 500:
                err_code, status_code, msg = ("upstream_error", 502, "Feishu OAuth server returned an error.")
            else:
                err_code, status_code, msg = ("oauth_exchange_failed", 400, "Feishu OAuth token request was rejected.")
            logger.warning(
                "feishu_oauth_token_failed status=%s feishu_code=%s",
                resp.status_code,
                feishu_code,
            )
            raise FeishuError(
                err_code, msg, retryable=status_code >= 500, status_code=status_code, feishu_code=feishu_code
            )

        result: dict[str, Any] = {
            "access_token": access_token,
            "token_type": str(payload.get("token_type") or "Bearer"),
            "expires_in": expires_in if expires_in is not None else 7200,
            "scope": str(payload.get("scope") or ""),
        }
        if isinstance(payload.get("refresh_token"), str) and payload["refresh_token"]:
            result["refresh_token"] = payload["refresh_token"]
        rt_exp = _int_or_none(payload.get("refresh_token_expires_in"))
        if rt_exp is not None:
            result["refresh_token_expires_in"] = rt_exp

        # 首次授权码换票时顺带查一次 authen/v1/user_info 返回 open_id；
        # 授权码已一次性消费，若 user_info 偶发超时/限频/5xx，保留刚换到的令牌并通过 warnings 告知调用方。
        if grant_type == "authorization_code":
            try:
                user_data = await self.request_openapi(
                    "GET",
                    "/open-apis/authen/v1/user_info",
                    user_token=access_token,
                )
            except FeishuError as err:
                logger.warning(
                    "feishu_oauth_user_info_failed status=%s feishu_code=%s",
                    err.status_code,
                    err.feishu_code,
                )
                result["warnings"] = ["user_info_unavailable"]
            except Exception:
                logger.exception("feishu_oauth_user_info_unexpected_error")
                result["warnings"] = ["user_info_unavailable"]
            else:
                open_id = user_data.get("open_id")
                if isinstance(open_id, str) and open_id:
                    result["open_id"] = open_id
                name = user_data.get("name")
                if isinstance(name, str) and name:
                    result["name"] = name

        return result


def _parse_json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise FeishuError(
            "upstream_error",
            "Feishu API returned a non-JSON response.",
            retryable=response.status_code >= 500,
            status_code=502,
        ) from exc
    if not isinstance(data, dict):
        raise FeishuError(
            "upstream_error",
            "Feishu API returned an unexpected JSON structure.",
            retryable=response.status_code >= 500,
            status_code=502,
        )
    return data


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return None
