from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from urllib.parse import quote

import anyio
import httpx
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from app.auth import FEISHU_USER_TOKEN_HEADER, FEISHU_USER_TOKEN_PATTERN, Caller
from app.config import Upstream
from app.usage import UsageRecord, UsageStore, now_iso

logger = logging.getLogger("gateway")

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_MCP_TOOL_NAME_PATTERN = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
# JSON-RPC 请求体很小，解析上限留足余量；超过上限、非 JSON 或非对象的 POST 请求按未知工具计费。
_MCP_BODY_PARSE_LIMIT = 64 * 1024
_UNKNOWN_MCP_TOOL = "unknown"
# 网关解码一次后重新按 RFC 3986 路径安全字符集编码，避免上游二次解码造成路径语义失步。
_PATH_SAFE_CHARS = "/:@!$&'()*+,;=-._~"


def is_mcp_path(path: str) -> bool:
    # image-service 的 MCP 路径带尾斜杠（/mcp 会被重定向到 /mcp/）。
    return path.rstrip("/").rsplit("/", 1)[-1] == "mcp"


def counts_as_call(service: str, path: str, tool: str | None) -> bool:
    """日报和每日上限只算真正的调用：REST 请求和 MCP tools/call。不算的：MCP 握手（initialize、tools/list、SSE），
    以及产品上传、按 id 取、删 image-service 存着的图（/image/v1/images、/image/v1/images/...：产品页面每看一次图
    就取一次，用户发的图要先传上去，都不是生图、不调上游）；sandbox 只算跑命令（/sandbox/v1/workspaces/{id}/run），
    往工作区放文件、取文件、列文件、停止、删除都不算（跑一条命令前后要存取好几次）。
    path 有没有开头的 / 都行（转发时没有，用量记录里有）。"""
    stripped = path.strip("/")
    if service == "image" and (stripped == "v1/images" or stripped.startswith("v1/images/")):
        return False
    if service == "sandbox":
        parts = stripped.split("/")
        return len(parts) == 4 and parts[:2] == ["v1", "workspaces"] and parts[3] == "run"
    return bool(tool) or not is_mcp_path(path)


# 服务回这个响应头、值为 0，表示这次请求在服务里就被拒了（参数不合法、服务自己的并发满了等），没有调用上游。
# 网关据此不把它算进每日上限，记账 outcome=rejected。不能按状态码推断：reader 调完付费上游也会回 404。
# 只在网关这一层用，不转给调用方。
NO_UPSTREAM_CALL_HEADER = "x-upstream-calls"

# 不占每日上限的结果：被上限拦下（limited）、网关连接池满没转出去（busy）、服务声明没调上游（rejected）。
_NOT_COUNTED_OUTCOMES = frozenset({"limited", "busy", "rejected"})


def consumes_quota(outcome: str) -> bool:
    """这次调用是否占每日上限；实时计数和重启后从用量记录补回用同一口径。"""
    return outcome not in _NOT_COUNTED_OUTCOMES


def mcp_tool_name(path: str, body: bytes | bytearray, method: str = "POST") -> str | None:
    """MCP 的工具调用都打在同一个 /mcp 路径上，从 JSON-RPC 请求体里取出工具名只用于记账，不改转发。
    只有 tools/call（以及超限、非 JSON、非对象的异常 POST 请求体，如 JSON-RPC Batch 数组）才计费；
    其余可正常解析为 JSON 对象的协议握手、能力探测（如 server/discover）、列表查询、通知及客户端响应均免计费。"""
    if not is_mcp_path(path) or method.upper() != "POST":
        return None
    if not body or len(body) > _MCP_BODY_PARSE_LIMIT:
        return _UNKNOWN_MCP_TOOL
    try:
        message = json.loads(body)
    except ValueError:
        return _UNKNOWN_MCP_TOOL
    if not isinstance(message, dict):
        return _UNKNOWN_MCP_TOOL
    if message.get("method") != "tools/call":
        return None
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    return name if isinstance(name, str) and _MCP_TOOL_NAME_PATTERN.fullmatch(name) else _UNKNOWN_MCP_TOOL


# 调用方声明身份用的头只在网关这一层有效，转给上游前统一重写，不能被调用方直接塞给上游。
_CALLER_HEADERS = frozenset(
    {
        "authorization",
        "x-caller-app",
        "x-caller-user",
        "x-caller-scene",
        "x-image-user",
        "x-image-scene",
        FEISHU_USER_TOKEN_HEADER,
    }
)


def upstream_request_headers(
    service: str, headers: Headers, caller: Caller | None, client_host: str | None
) -> list[tuple[str, str]]:
    forwarded = [
        (name, value)
        for name, value in headers.items()
        if name not in _HOP_BY_HOP and name not in _CALLER_HEADERS and name not in {"host", "content-length"}
    ]
    if caller is not None:
        forwarded.extend(_caller_headers(service, headers, caller))
    prior = headers.get("x-forwarded-for")
    if client_host:
        forwarded = [(n, v) for n, v in forwarded if n != "x-forwarded-for"]
        forwarded.append(("x-forwarded-for", f"{prior}, {client_host}" if prior else client_host))
    return forwarded


def _caller_headers(service: str, headers: Headers, caller: Caller) -> list[tuple[str, str]]:
    forwarded = [("x-caller-app", caller.app_id)]
    if caller.user:
        forwarded.append(("x-caller-user", caller.user))
    if caller.scene:
        forwarded.append(("x-caller-scene", caller.scene))
    if service == "image":
        # image-service 自己按同一把产品密钥认定产品并按产品选方舟凭证，这里原样转交。
        forwarded.append(("authorization", headers["authorization"]))
        if caller.user:
            forwarded.append(("x-image-user", caller.user))
        if caller.scene:
            forwarded.append(("x-image-scene", caller.scene))
    elif service == "feishu":
        values = headers.getlist(FEISHU_USER_TOKEN_HEADER)
        if len(values) == 1 and FEISHU_USER_TOKEN_PATTERN.fullmatch(values[0]):
            forwarded.append((FEISHU_USER_TOKEN_HEADER, values[0]))
    return forwarded


def downstream_response_headers(service: str, upstream: Upstream, headers: httpx.Headers) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, value in headers.multi_items():
        lowered = name.lower()
        if lowered in _HOP_BY_HOP or lowered == NO_UPSTREAM_CALL_HEADER:
            continue
        if lowered == "location":
            value = _rewrite_location(service, upstream, value)
        result[name] = value
    return result


def _rewrite_location(service: str, upstream: Upstream, location: str) -> str:
    base = upstream.base_url.rstrip("/")
    if location.startswith(base):
        return f"/{service}{location[len(base) :]}"
    if location.startswith("/"):
        return f"/{service}{location}"
    return location


class _GuardedStreamingResponse(StreamingResponse):
    """兜底确保即使在发送响应头阶段挂起被取消（body_iterator 尚未启动），上游流式连接与记账也必定收尾。"""

    def __init__(self, *args, on_close: Callable[[], object], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._on_close()


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status_code)


async def record_usage(
    usage: UsageStore,
    request: Request,
    caller: Caller,
    *,
    service: str,
    path: str,
    tool: str | None,
    status: int,
    outcome: str,
    duration_ms: int,
) -> None:
    record = UsageRecord(
        ts=now_iso(),
        app_id=caller.app_id,
        user_id=caller.user,
        scene=caller.scene,
        request_id=caller.request_id,
        service=service,
        method=request.method,
        path=f"/{path}",
        tool=tool,
        status=status,
        outcome=outcome,
        duration_ms=duration_ms,
    )
    logger.info(
        "proxied",
        extra={
            "service": service,
            "app_id": caller.app_id,
            "path": record.path,
            "tool": tool,
            "status": status,
            "outcome": outcome,
            "duration_ms": duration_ms,
            "request_id": caller.request_id,
        },
    )
    try:
        await usage.record(record)
    except Exception:
        # 记账失败不能影响已经返回给调用方的结果，只留日志。
        logger.exception("usage_record_failed", extra={"service": service, "app_id": caller.app_id})


async def forward(
    request: Request,
    *,
    service: str,
    path: str,
    upstream: Upstream,
    client: httpx.AsyncClient,
    caller: Caller | None,
    body: bytes,
    usage: UsageStore,
    tool: str | None = None,
    on_settled: Callable[[str], None] | None = None,
) -> Response:
    """caller 为 None 只用于公开资源（生图结果图片），不带身份头、不记账。
    on_settled 在记账时拿到最终的 outcome，用来把不占每日上限的调用退回去。"""
    started = time.monotonic()

    async def finish(status: int, outcome: str) -> None:
        if on_settled is not None:
            on_settled(outcome)
        if caller is None:
            return
        await record_usage(
            usage,
            request,
            caller,
            service=service,
            path=path,
            tool=tool,
            status=status,
            outcome=outcome,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    encoded_path = quote(path, safe=_PATH_SAFE_CHARS)
    try:
        upstream_request = client.build_request(
            request.method,
            httpx.URL(path=f"/{encoded_path}", query=request.url.query.encode("utf-8")),
            headers=upstream_request_headers(
                service, request.headers, caller, request.client.host if request.client else None
            ),
            content=body or None,
        )
    except httpx.InvalidURL:
        await finish(400, "rejected")
        return _error(400, "invalid_path", "Invalid request path.")
    try:
        upstream_response = await client.send(upstream_request, stream=True)
    except httpx.PoolTimeout:
        await finish(503, "busy")
        return _error(503, "upstream_busy", f"{service} is at capacity, retry later.")
    except httpx.TimeoutException:
        await finish(504, "timeout")
        return _error(504, "upstream_timeout", f"{service} did not respond in time.")
    except httpx.TransportError:
        await finish(502, "unreachable")
        return _error(502, "upstream_unreachable", f"{service} is unreachable.")

    # 服务声明没调上游时记为 rejected；中途读失败仍按 timeout / unreachable 记。
    # 只看真正的调用：MCP 握手本来就没调上游（flyai 握手也带这个头），记成 rejected 会在用量报表里算成失败。
    declared = upstream_response.headers.get(NO_UPSTREAM_CALL_HEADER) == "0"
    outcome = "rejected" if declared and counts_as_call(service, path, tool) else "ok"
    settled = False

    async def settle() -> None:
        nonlocal settled
        if settled:
            return
        settled = True
        # 调用方收齐响应就断开或响应头发送阶段被取消时，Starlette 会取消整个请求任务；
        # 收尾和记账要屏蔽取消，保证连接归还池且记账不丢。
        with anyio.CancelScope(shield=True):
            await upstream_response.aclose()
            await finish(upstream_response.status_code, outcome)

    async def body_stream():
        nonlocal outcome
        try:
            async for chunk in upstream_response.aiter_raw():
                yield chunk
        except httpx.TimeoutException:
            outcome = "timeout"
            raise
        except httpx.TransportError:
            outcome = "unreachable"
            raise
        finally:
            await settle()

    return _GuardedStreamingResponse(
        body_stream(),
        status_code=upstream_response.status_code,
        headers=downstream_response_headers(service, upstream, upstream_response.headers),
        on_close=settle,
    )
