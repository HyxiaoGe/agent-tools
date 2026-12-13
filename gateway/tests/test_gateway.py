from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

import anyio
import httpx
import pytest

from app.config import ProductConfig, Settings
from app.main import create_app
from app.usage import UsageRecord, UsageStore, now_iso
from app.usage_report import summarize

SERVICES = (
    "image",
    "search",
    "reader",
    "trends",
    "amap",
    "context7",
    "weather",
    "flyai",
    "tmap",
    "maps",
    "sandbox",
    "feishu",
)
FUSION_KEY = "fusion-test-key"
VALIDATION_KEY = "validation-test-key"

pytestmark = pytest.mark.anyio


def respond(status: int, *, body: object = None, headers: dict[str, str] | None = None) -> httpx.Response:
    """真实上游的响应体是流式的；httpx.Response(json=...) 会预先读完响应体，不能用来模拟上游。"""
    content = b"" if body is None else json.dumps(body).encode()
    merged = {"content-type": "application/json", **(headers or {})} if body is not None else dict(headers or {})
    return httpx.Response(status, headers=merged, stream=httpx.ByteStream(content))


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def product_keys(monkeypatch):
    monkeypatch.setenv("FUSION_SERVICE_KEY", FUSION_KEY)
    monkeypatch.setenv("VALIDATION_SERVICE_KEY", VALIDATION_KEY)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        products={
            "fusion": ProductConfig(service_key_env="FUSION_SERVICE_KEY"),
            "validation": ProductConfig(service_key_env="VALIDATION_SERVICE_KEY"),
        },
        usage_db_path=str(tmp_path / "usage.sqlite3"),
    )


class Upstreams:
    """记录每个服务收到的请求，按服务返回预设响应或抛出预设异常。"""

    def __init__(self):
        self.requests: dict[str, list[httpx.Request]] = {name: [] for name in SERVICES}
        self.handlers: dict[str, Callable[[httpx.Request], httpx.Response]] = {}

    def transport(self, service: str) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests[service].append(request)
            handler = self.handlers.get(service)
            if handler is None:
                return respond(200, body={"service": service})
            return handler(request)

        return httpx.MockTransport(handle)


@pytest.fixture
def upstreams() -> Upstreams:
    return Upstreams()


@pytest.fixture
async def client(settings, upstreams):
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as http:
            yield http


def usage_rows(settings: Settings) -> list[dict]:
    conn = sqlite3.connect(settings.usage_db_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM requests ORDER BY id")]
    conn.close()
    return rows


def auth(key: str = FUSION_KEY, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", **extra}


async def test_health_needs_no_key(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": FUSION_KEY}])
async def test_rejects_requests_without_a_product_key(client, upstreams, headers):
    response = await client.post("/search/search", json={"query": "x"}, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert upstreams.requests["search"] == []


async def test_unknown_service_is_not_found(client):
    response = await client.get("/video/anything", headers=auth())
    assert response.status_code == 404


async def test_search_request_carries_caller_but_not_the_key(client, upstreams, settings):
    upstreams.handlers["search"] = lambda request: respond(200, body={"results": [1, 2]})

    response = await client.post(
        "/search/search?fresh=1",
        json={"query": "天气"},
        headers=auth(
            **{
                "X-Caller-User": "user-1",
                "X-Caller-Scene": "chat_search",
                "X-Request-ID": "run-42",
                "X-Image-User": "spoofed",
            }
        ),
    )

    assert response.status_code == 200
    assert response.json() == {"results": [1, 2]}
    (sent,) = upstreams.requests["search"]
    assert sent.url.path == "/search"
    assert sent.url.query == b"fresh=1"
    assert json.loads(sent.content) == {"query": "天气"}
    assert "authorization" not in sent.headers
    assert "x-image-user" not in sent.headers
    assert sent.headers["x-caller-app"] == "fusion"
    assert sent.headers["x-caller-user"] == "user-1"
    assert sent.headers["x-caller-scene"] == "chat_search"
    assert sent.headers["x-request-id"] == "run-42"
    (row,) = usage_rows(settings)
    assert row["app_id"] == "fusion"
    assert row["user_id"] == "user-1"
    assert row["scene"] == "chat_search"
    assert row["request_id"] == "run-42"
    assert row["service"] == "search"
    assert row["path"] == "/search"
    assert row["status"] == 200
    assert row["outcome"] == "ok"


async def test_caller_cannot_assert_another_product(client, upstreams):
    await client.get("/reader/read", headers=auth(VALIDATION_KEY, **{"X-Caller-App": "fusion"}))
    (sent,) = upstreams.requests["reader"]
    assert sent.headers["x-caller-app"] == "validation"


async def test_trends_mcp_requires_key_and_forwards_path(client, upstreams):
    response = await client.post("/trends/mcp", content=b'{"jsonrpc":"2.0"}')
    assert response.status_code == 401
    assert upstreams.requests["trends"] == []

    await client.post("/trends/mcp", content=b'{"jsonrpc":"2.0"}', headers=auth())
    (sent,) = upstreams.requests["trends"]
    assert sent.url.path == "/mcp"
    assert sent.headers["x-caller-app"] == "fusion"
    # 只有 image-service 需要原密钥，其他上游拿不到。
    assert "authorization" not in sent.headers


async def test_image_receives_its_own_identity_headers(client, upstreams):
    await client.post(
        "/image/mcp",
        content=b'{"jsonrpc":"2.0"}',
        headers=auth(**{"X-Caller-User": "user-1", "X-Caller-Scene": "image_edit"}),
    )
    (sent,) = upstreams.requests["image"]
    assert sent.url.path == "/mcp"
    # image-service 仍按同一把产品密钥认定产品，并从自己的头读取用户与场景。
    assert sent.headers["authorization"] == f"Bearer {FUSION_KEY}"
    assert sent.headers["x-image-user"] == "user-1"
    assert sent.headers["x-image-scene"] == "image_edit"


async def test_image_without_declared_user_sends_no_user_header(client, upstreams):
    await client.post("/image/mcp", content=b"{}", headers=auth(**{"X-Image-User": "spoofed"}))
    (sent,) = upstreams.requests["image"]
    assert "x-image-user" not in sent.headers


@pytest.mark.parametrize(
    "header",
    [{"X-Caller-User": "has space"}, {"X-Caller-Scene": "Chat-Image"}, {"X-Request-ID": "x" * 129}],
)
async def test_malformed_caller_headers_are_rejected(client, upstreams, header):
    response = await client.get("/search/usage", headers=auth(**header))
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_caller_header"
    assert upstreams.requests["search"] == []


async def test_upstream_status_and_streamed_body_pass_through(client, upstreams):
    def sse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "mcp-session-id": "s-1"},
            stream=httpx.ByteStream(b"event: message\ndata: {}\n\n"),
        )

    upstreams.handlers["image"] = sse
    response = await client.post("/image/mcp", content=b"{}", headers=auth())
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream"
    assert response.headers["mcp-session-id"] == "s-1"
    assert response.content == b"event: message\ndata: {}\n\n"


async def test_upstream_errors_are_returned_as_is(client, upstreams, settings):
    upstreams.handlers["reader"] = lambda request: respond(422, body={"error": "page_not_found"})
    response = await client.post("/reader/read", json={}, headers=auth())
    assert response.status_code == 422
    assert response.json() == {"error": "page_not_found"}
    (row,) = usage_rows(settings)
    assert (row["status"], row["outcome"]) == (422, "ok")


@pytest.mark.parametrize(
    ("error", "status", "code", "outcome"),
    [
        (httpx.PoolTimeout("full"), 503, "upstream_busy", "busy"),
        (httpx.ReadTimeout("slow"), 504, "upstream_timeout", "timeout"),
        (httpx.ConnectError("down"), 502, "upstream_unreachable", "unreachable"),
    ],
)
async def test_gateway_failures_are_explicit_and_recorded(client, upstreams, settings, error, status, code, outcome):
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    upstreams.handlers["search"] = fail
    response = await client.post("/search/search", json={}, headers=auth())
    assert response.status_code == status
    assert response.json()["error"] == code
    (row,) = usage_rows(settings)
    assert (row["status"], row["outcome"]) == (status, outcome)


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("http://host.docker.internal:8090/mcp/", "/image/mcp/"),
        ("/mcp/", "/image/mcp/"),
        ("https://example.com/x", "https://example.com/x"),
    ],
)
async def test_redirects_stay_behind_the_gateway(client, upstreams, location, expected):
    upstreams.handlers["image"] = lambda request: respond(307, headers={"location": location})
    response = await client.post("/image/mcp", content=b"{}", headers=auth())
    assert response.status_code == 307
    assert response.headers["location"] == expected


async def test_oversized_body_is_rejected(settings, upstreams):
    settings.max_request_body_bytes = 10
    app = create_app(settings, {"search": upstreams.transport("search")})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as http:
            response = await http.post("/search/search", content=b"x" * 11, headers=auth())
    assert response.status_code == 413
    assert upstreams.requests["search"] == []


def test_products_must_not_share_a_key():
    with pytest.raises(ValueError):
        Settings(
            _env_file=None,
            products={
                "fusion": ProductConfig(service_key_env="SAME_KEY"),
                "validation": ProductConfig(service_key_env="SAME_KEY"),
            },
        )


async def test_product_without_a_configured_key_cannot_match(client, monkeypatch):
    monkeypatch.setenv("VALIDATION_SERVICE_KEY", "")
    response = await client.get("/search/usage", headers={"Authorization": "Bearer "})
    assert response.status_code == 401


async def test_usage_report_groups_by_product_service_and_scene(client, settings):
    await client.post("/search/search", json={}, headers=auth(**{"X-Caller-User": "a", "X-Caller-Scene": "chat"}))
    await client.post("/search/search", json={}, headers=auth(**{"X-Caller-User": "b", "X-Caller-Scene": "chat"}))
    await client.post("/reader/read", json={}, headers=auth(VALIDATION_KEY))

    report = summarize(settings.usage_db_path, app_id="fusion", days=1)

    assert report["breakdown"] == [
        {
            "app_id": "fusion",
            "service": "search",
            "scene": "chat",
            "tool": None,
            "requests": 2,
            "users": 2,
            "succeeded": 2,
            "failed": 0,
            "avg_duration_ms": report["breakdown"][0]["avg_duration_ms"],
        }
    ]


async def test_mcp_tool_name_is_recorded_for_tool_calls_only(client, settings):
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_trending_topics"}}
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    await client.post("/trends/mcp", json=call, headers=auth())
    await client.post("/trends/mcp", json=listing, headers=auth())
    await client.post("/trends/mcp", content=b"not json", headers=auth())
    await client.post("/search/search", json={"query": "x", "method": "tools/call"}, headers=auth())
    # image-service 的 MCP 路径带尾斜杠。
    await client.post("/image/mcp/", json={**call, "params": {"name": "generate_image"}}, headers=auth())

    rows = usage_rows(settings)
    assert [row["tool"] for row in rows] == ["get_trending_topics", None, "unknown", None, "generate_image"]
    report = summarize(settings.usage_db_path, app_id="fusion", days=1)
    assert {(row["service"], row["tool"], row["requests"]) for row in report["breakdown"]} == {
        ("trends", "get_trending_topics", 1),
        ("trends", None, 1),
        ("trends", "unknown", 1),
        ("search", None, 1),
        ("image", "generate_image", 1),
    }


async def test_mcp_tool_name_must_be_well_formed(client, settings):
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "bad name\n", "arguments": {}}}
    await client.post("/trends/mcp", json=call, headers=auth())
    (row,) = usage_rows(settings)
    assert row["tool"] == "unknown"


def test_usage_store_adds_tool_column_to_an_existing_table(tmp_path):
    db_path = tmp_path / "usage.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, app_id TEXT NOT NULL, user_id TEXT, scene TEXT,
            request_id TEXT, service TEXT NOT NULL, method TEXT NOT NULL, path TEXT NOT NULL,
            status INTEGER NOT NULL, outcome TEXT NOT NULL, duration_ms INTEGER NOT NULL
        );
        """
    )
    # 时间取当前，避免被保留期清理。
    conn.execute(
        "INSERT INTO requests (ts, app_id, service, method, path, status, outcome, duration_ms) "
        "VALUES (?, 'fusion', 'search', 'POST', '/search', 200, 'ok', 1)",
        (now_iso(),),
    )
    conn.commit()
    conn.close()

    store = UsageStore(str(db_path), retention_days=90)
    store.record_sync(
        UsageRecord(now_iso(), "fusion", None, None, None, "trends", "POST", "/mcp", "t", 200, "ok", 1),
    )
    store.close()
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT tool FROM requests ORDER BY id").fetchall() == [(None,), ("t",)]
    conn.close()


async def test_paid_services_are_not_allowed_by_default(client, upstreams):
    # amap 是付费服务，没在 PRODUCTS 里写明的产品调不到；健康检查除外。
    response = await client.post("/amap/mcp", content=b"{}", headers=auth())
    assert response.status_code == 403
    assert response.json()["error"] == "service_not_allowed"
    assert upstreams.requests["amap"] == []
    response = await client.post("/context7/mcp", content=b"{}", headers=auth())
    assert response.status_code == 403
    assert upstreams.requests["context7"] == []
    response = await client.get("/weather/v1/cities?location=x", headers=auth())
    assert response.status_code == 403
    assert upstreams.requests["weather"] == []
    response = await client.post("/flyai/v1/search/flights", content=b"{}", headers=auth())
    assert response.status_code == 403
    assert upstreams.requests["flyai"] == []
    response = await client.post("/tmap/mcp", content=b"{}", headers=auth())
    assert response.status_code == 403
    assert upstreams.requests["tmap"] == []
    response = await client.post("/maps/mcp", content=b"{}", headers=auth())
    assert response.status_code == 403
    assert upstreams.requests["maps"] == []


async def test_products_only_reach_their_allowed_services(settings, upstreams):
    settings.products["validation"] = ProductConfig(service_key_env="VALIDATION_SERVICE_KEY", services=["search"])
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as http:
            denied = await http.post("/image/mcp", content=b"{}", headers=auth(VALIDATION_KEY))
            allowed = await http.post("/search/search", json={}, headers=auth(VALIDATION_KEY))
            # 没写 services 的产品仍可调用现有的基础服务。
            default = await http.post("/image/mcp", content=b"{}", headers=auth())
            # 公开资源不看产品的服务列表。
            public = await http.get("/image/v1/health", headers=auth(VALIDATION_KEY))
    assert denied.status_code == 403
    assert denied.json()["error"] == "service_not_allowed"
    assert allowed.status_code == 200
    assert default.status_code == 200
    assert public.status_code == 200
    assert [request.headers.get("x-caller-app") for request in upstreams.requests["image"]] == ["fusion", None]
    assert usage_rows(settings)[0]["app_id"] == "validation"
    assert len(usage_rows(settings)) == 2


def test_product_services_must_be_known():
    with pytest.raises(ValueError, match="unknown services"):
        Settings(
            _env_file=None,
            products={"fusion": ProductConfig(service_key_env="FUSION_SERVICE_KEY", services=["search", "flights"])},
        )


async def test_generated_images_are_public_and_not_recorded(client, upstreams, settings):
    upstreams.handlers["image"] = lambda request: httpx.Response(
        200, headers={"content-type": "image/png"}, stream=httpx.ByteStream(b"png")
    )
    response = await client.get("/image/static/images/a.png", headers={"Authorization": "Bearer wrong"})
    assert response.status_code == 200
    assert response.content == b"png"
    (sent,) = upstreams.requests["image"]
    assert sent.url.path == "/static/images/a.png"
    assert "authorization" not in sent.headers
    assert "x-caller-app" not in sent.headers
    assert usage_rows(settings) == []


@pytest.mark.parametrize(
    ("service", "path", "upstream_path"),
    [
        ("search", "/search/health", "/health"),
        ("reader", "/reader/health", "/health"),
        ("image", "/image/v1/health", "/v1/health"),
        ("amap", "/amap/health", "/health"),
        ("context7", "/context7/health", "/health"),
        ("weather", "/weather/health", "/health"),
        ("flyai", "/flyai/health", "/health"),
        ("tmap", "/tmap/health", "/health"),
        ("maps", "/maps/health", "/health"),
        ("sandbox", "/sandbox/health", "/health"),
        ("feishu", "/feishu/health", "/health"),
    ],
)
async def test_health_checks_are_public_and_not_recorded(client, upstreams, settings, service, path, upstream_path):
    response = await client.get(path)
    assert response.status_code == 200
    (sent,) = upstreams.requests[service]
    assert sent.url.path == upstream_path
    assert "authorization" not in sent.headers
    assert usage_rows(settings) == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/image/static/images/a.png"),
        ("GET", "/search/static/a"),
        ("GET", "/image/v1/models"),
        ("POST", "/search/health"),
        ("GET", "/search/health/x"),
        ("GET", "/image/health"),
    ],
)
async def test_only_image_static_and_health_reads_skip_the_key(client, method, path):
    response = await client.request(method, path)
    assert response.status_code == 401


async def call_asgi(app, path: str, *, headers: list[tuple[bytes, bytes]] = (), disconnect_after_body: bool = False):
    """按 ASGI 直接调用：路径不经 httpx 规范化；可模拟调用方收齐响应后立即断开连接。"""
    sent: list[dict] = []
    body_sent = anyio.Event()
    request_delivered = False

    async def receive():
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        if disconnect_after_body:
            await body_sent.wait()
        else:
            await anyio.sleep_forever()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            body_sent.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": list(headers),
        "client": ("127.0.0.1", 1),
        "server": ("gateway", 80),
    }
    await app(scope, receive, send)
    return sent


@pytest.mark.parametrize(
    "path",
    [
        "/image/static/../mcp",
        "/image/static/./x",
        "/search/a/../b",
        "/search//health",
        "/search/a\\b",
    ],
)
async def test_dot_segments_are_rejected(settings, upstreams, path):
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    async with app.router.lifespan_context(app):
        sent = await call_asgi(app, path)
    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"])["error"] == "invalid_path"
    assert upstreams.requests["image"] == upstreams.requests["search"] == []


class SlowClosingStream(httpx.AsyncByteStream):
    """上游连接关闭要花一点时间（真实网络下的 aclose 会让出事件循环）。"""

    def __init__(self, content: bytes):
        self.content = content

    async def __aiter__(self):
        yield self.content

    async def aclose(self) -> None:
        await anyio.sleep(0.05)


async def test_usage_is_recorded_when_caller_disconnects_after_full_response(settings, upstreams, monkeypatch):
    # curl 等调用方按 content-length 收齐响应就断开；断开会取消请求任务，收尾与记账不能跟着被取消。
    # 线程池繁忙时记账任务要排队，这期间到达的取消会把还没开始执行的任务直接撤掉。
    record_sync = UsageStore.record_sync

    async def queued_record(self, record):
        await anyio.sleep(0.01)
        record_sync(self, record)

    monkeypatch.setattr(UsageStore, "record", queued_record)
    upstreams.handlers["image"] = lambda request: httpx.Response(
        404, headers={"content-length": "9"}, stream=SlowClosingStream(b"Not Found")
    )
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    headers = [(b"authorization", f"Bearer {FUSION_KEY}".encode()), (b"x-caller-scene", b"smoke_test")]
    async with app.router.lifespan_context(app):
        sent = await call_asgi(app, "/image/health", headers=headers, disconnect_after_body=True)
    assert sent[0]["status"] == 404
    (row,) = usage_rows(settings)
    assert (row["service"], row["path"], row["status"], row["scene"]) == ("image", "/health", 404, "smoke_test")


async def test_stream_is_closed_and_recorded_when_send_is_cancelled_before_body_iteration(settings, upstreams):
    closed = False

    class TrackedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"hello"

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    upstreams.handlers["search"] = lambda request: httpx.Response(200, stream=TrackedStream())
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    headers = [(b"authorization", f"Bearer {FUSION_KEY}".encode())]

    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await anyio.sleep_forever()

    async def stalling_send(message):
        # 模拟 http.response.start 发送时写缓冲挂起随后任务被取消，此时 body_stream 尚未开始迭代。
        if message["type"] == "http.response.start":
            await anyio.sleep(10)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/search/search",
        "raw_path": b"/search/search",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("gateway", 80),
    }
    async with app.router.lifespan_context(app):
        with anyio.move_on_after(0.05):
            await app(scope, receive, stalling_send)
    assert closed is True
    (row,) = usage_rows(settings)
    assert (row["service"], row["status"], row["outcome"]) == ("search", 200, "ok")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/search/cache"),
        ("GET", "/search/providers"),
        ("GET", "/search/usage/daily"),
        ("GET", "/search/usage/firecrawl/historical"),
        ("GET", "/image/metrics"),
        ("GET", "/image/v1/quota"),
        ("GET", "/image/openapi.json"),
        ("GET", "/reader/docs"),
        ("GET", "/reader/usage/daily"),
    ],
)
async def test_internal_and_doc_paths_are_blocked(client, upstreams, method, path):
    response = await client.request(method, path, headers=auth())
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"
    assert all(reqs == [] for reqs in upstreams.requests.values())


async def test_sandbox_allows_up_to_20mb_body(settings, upstreams):
    settings.products["fusion"] = ProductConfig(service_key_env="FUSION_SERVICE_KEY", services=["sandbox", "search"])
    settings.max_request_body_bytes = 10
    settings.sandbox_max_request_body_bytes = 20
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as http:
            ok = await http.put("/sandbox/v1/workspaces/w1/file?path=a.bin", content=b"x" * 18, headers=auth())
            too_big = await http.put("/sandbox/v1/workspaces/w1/file?path=a.bin", content=b"x" * 21, headers=auth())
    assert ok.status_code == 200
    assert too_big.status_code == 413


async def test_feishu_is_not_in_default_product_services(client, upstreams):
    response = await client.post(
        "/feishu/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers=auth(),
    )
    assert response.status_code == 403
    assert response.json()["error"] == "service_not_allowed"
    assert upstreams.requests["feishu"] == []


async def test_feishu_user_token_passthrough_only_to_feishu_and_supports_4kb_jwt(settings, upstreams, caplog):
    settings.products["fusion"] = ProductConfig(service_key_env="FUSION_SERVICE_KEY", services=["feishu", "search"])
    # 模拟飞书 OAuth v3 返回的 >4KB 长 JWT 令牌（约 4500 字节）
    long_jwt = "eyJhbGciOiJFUzI1NiJ9." + ("a" * 4400) + ".sig_12345"
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as http:
            r_feishu = await http.post(
                "/feishu/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_feishu_doc"}},
                headers=auth(**{"X-Feishu-User-Token": long_jwt}),
            )
            r_search = await http.post(
                "/search/search",
                json={"query": "hi"},
                headers=auth(**{"X-Feishu-User-Token": long_jwt}),
            )

    assert r_feishu.status_code == 200
    assert r_search.status_code == 200
    (feishu_req,) = upstreams.requests["feishu"]
    (search_req,) = upstreams.requests["search"]
    assert feishu_req.headers["x-feishu-user-token"] == long_jwt
    assert "x-feishu-user-token" not in search_req.headers
    # 用量库与日志均不得记录用户令牌
    rows_dump = json.dumps(usage_rows(settings))
    assert long_jwt not in rows_dump
    assert long_jwt not in caplog.text


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "short",
        "eyJhbGciOiJFUzI1NiJ9 with-space",
        "a" * 8193,
    ],
)
async def test_feishu_rejects_malformed_user_token_without_falling_back_or_consuming_quota(
    settings, upstreams, bad_token
):
    settings.products["fusion"] = ProductConfig(service_key_env="FUSION_SERVICE_KEY", services=["feishu"])
    settings.service_daily_limits = "feishu=1"
    app = create_app(settings, {name: upstreams.transport(name) for name in SERVICES})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as http:
            bad = await http.post(
                "/feishu/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_feishu_doc"}},
                headers=auth(**{"X-Feishu-User-Token": bad_token}),
            )
            # 随后一次不带用户令牌的合法调用仍应放行（说明前一次畸形头未占掉那 1 次配额）
            good = await http.post(
                "/feishu/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_feishu_doc"}},
                headers=auth(),
            )
    assert bad.status_code == 400
    assert bad.json()["error"] == "invalid_caller_header"
    assert good.status_code == 200
    assert len(upstreams.requests["feishu"]) == 1
