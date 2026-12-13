from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from app.config import Settings
from app.main import create_app

pytestmark = pytest.mark.anyio

APP_ID = "cli_test_app_01"
APP_SECRET = "sec_test_secret_99"
DOC_BASE = "https://acme.feishu.cn"
DEFAULT_FOLDER = "fldcnSharedExport01"
TENANT_TOKEN = "t-tenant_token_valid_1234567890"
USER_JWT = "eyJhbGciOiJFUzI1NiJ9." + ("u" * 1500) + ".userSig12345"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def json_resp(body: dict[str, Any], status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


class FakeFeishu:
    """离线模拟飞书开放平台（open.feishu.cn）与 OAuth v3（accounts.feishu.cn）。"""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.tenant_token_calls = 0
        self.handlers: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            key = (request.method, request.url.path)
            if key in self.handlers:
                return self.handlers[key](request)
            if key == ("POST", "/open-apis/auth/v3/tenant_access_token/internal"):
                self.tenant_token_calls += 1
                return json_resp({"code": 0, "msg": "ok", "tenant_access_token": TENANT_TOKEN, "expire": 7200})
            return json_resp({"code": 999999, "msg": f"unhandled {key}"}, status=404)

        return httpx.MockTransport(handle)


def make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "_env_file": None,
        "feishu_app_id": APP_ID,
        "feishu_app_secret": APP_SECRET,
        "feishu_doc_base_url": DOC_BASE,
        "feishu_default_folder_token": DEFAULT_FOLDER,
        "write_batch_interval_seconds": 0.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


async def mcp_rpc(
    http: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], httpx.Headers]:
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **(headers or {}),
    }
    resp = await http.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=req_headers,
    )
    assert resp.status_code == 200
    return resp.json()["result"], resp.headers


async def test_health_and_tools_list_set_zero_upstream_calls():
    fake = FakeFeishu()
    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            h = await http.get("/health")
            assert h.status_code == 200
            assert h.headers.get("x-upstream-calls") == "0"
            assert h.json() == {
                "status": "ok",
                "configured": True,
                "app_credentials_configured": True,
                "doc_base_configured": True,
                "default_folder_configured": True,
            }

            res, headers = await mcp_rpc(http, "tools/list")
            names = sorted(t["name"] for t in res["tools"])
            assert names == ["create_feishu_doc", "read_feishu_bitable", "read_feishu_doc", "search_feishu_docs"]
            assert headers.get("x-upstream-calls") == "0"
            assert fake.requests == []


async def test_read_feishu_doc_wiki_resolution_pagination_and_tenant_token_caching():
    fake = FakeFeishu()
    markdown_body = "# 架构方案\n\n" + ("正文段落。" * 100)
    fake.handlers[("GET", "/open-apis/wiki/v2/spaces/get_node")] = lambda req: json_resp(
        {
            "code": 0,
            "data": {"node": {"obj_type": "docx", "obj_token": "doxcnResolvedDoc01", "title": "知识库标题"}},
        }
    )
    fake.handlers[("GET", "/open-apis/docx/v1/documents/doxcnResolvedDoc01")] = lambda req: json_resp(
        {"code": 0, "data": {"document": {"document_id": "doxcnResolvedDoc01", "title": "真实文档标题"}}}
    )
    fake.handlers[("GET", "/open-apis/docs/v1/content")] = lambda req: json_resp(
        {"code": 0, "data": {"content": markdown_body}}
    )

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            res1, headers1 = await mcp_rpc(
                http,
                "tools/call",
                {
                    "name": "read_feishu_doc",
                    "arguments": {"doc": "https://acme.feishu.cn/wiki/wikcnEntryNode01", "offset": 0, "max_chars": 40},
                },
            )
            # 调了上游：绝不能带 x-upstream-calls: 0
            assert "x-upstream-calls" not in headers1
            sc1 = res1["structuredContent"]
            assert sc1["ok"] is True
            assert sc1["document_id"] == "doxcnResolvedDoc01"
            assert sc1["title"] == "真实文档标题"
            assert sc1["truncated"] is True
            assert sc1["next_offset"] == 40
            assert sc1["url"] == "https://acme.feishu.cn/docx/doxcnResolvedDoc01"

            # 第二段读取直接复用内存缓存的 tenant_access_token
            res2, _ = await mcp_rpc(
                http,
                "tools/call",
                {
                    "name": "read_feishu_doc",
                    "arguments": {"doc": "doxcnResolvedDoc01", "offset": 40, "max_chars": 1000},
                },
            )
            sc2 = res2["structuredContent"]
            assert sc2["ok"] is True
            assert sc2["truncated"] is False
            assert "next_offset" not in sc2
            assert sc1["content"] + sc2["content"] == markdown_body
            assert fake.tenant_token_calls == 1


async def test_wiki_pointing_to_bitable_guides_model_to_bitable_tool():
    fake = FakeFeishu()
    fake.handlers[("GET", "/open-apis/wiki/v2/spaces/get_node")] = lambda req: json_resp(
        {"code": 0, "data": {"node": {"obj_type": "bitable", "obj_token": "bascnWikiTable99"}}}
    )
    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            res, headers = await mcp_rpc(
                http,
                "tools/call",
                {"name": "read_feishu_doc", "arguments": {"doc": "https://acme.feishu.cn/wiki/wikcnBitableNode1"}},
            )
            assert "x-upstream-calls" not in headers
            sc = res["structuredContent"]
            assert sc["ok"] is False
            assert sc["error"]["code"] == "use_bitable_tool"
            assert sc["app_token"] == "bascnWikiTable99"


async def test_tenant_token_single_flight_and_auto_refresh_on_invalid_token_code():
    fake = FakeFeishu()
    tokens = ["t-stale_token_111111111111", "t-fresh_token_222222222222"]

    def handle_token(_req: httpx.Request) -> httpx.Response:
        idx = min(fake.tenant_token_calls, len(tokens) - 1)
        fake.tenant_token_calls += 1
        return json_resp({"code": 0, "tenant_access_token": tokens[idx], "expire": 7200})

    def handle_doc(req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization") == f"Bearer {tokens[0]}":
            return json_resp({"code": 99991663, "msg": "tenant access token invalid"}, status=400)
        return json_resp({"code": 0, "data": {"document": {"document_id": "doxcnDoc12345", "title": "OK"}}})

    fake.handlers[("POST", "/open-apis/auth/v3/tenant_access_token/internal")] = handle_token
    fake.handlers[("GET", "/open-apis/docx/v1/documents/doxcnDoc12345")] = handle_doc
    fake.handlers[("GET", "/open-apis/docs/v1/content")] = lambda req: (
        json_resp({"code": 99991663, "msg": "invalid"}, status=400)
        if req.headers.get("authorization") == f"Bearer {tokens[0]}"
        else json_resp({"code": 0, "data": {"content": "hello"}})
    )

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            # 两个并发请求同时撞上失效的旧令牌，单飞锁应保证只重新换取 1 次新令牌（总计 2 次）
            r1, r2 = await asyncio.gather(
                mcp_rpc(http, "tools/call", {"name": "read_feishu_doc", "arguments": {"doc": "doxcnDoc12345"}}),
                mcp_rpc(http, "tools/call", {"name": "read_feishu_doc", "arguments": {"doc": "doxcnDoc12345"}}),
            )
            assert r1[0]["structuredContent"]["ok"] is True
            assert r2[0]["structuredContent"]["ok"] is True
            assert fake.tenant_token_calls == 2


async def test_mode_b_user_token_never_falls_back_to_mode_a():
    fake = FakeFeishu()
    fake.handlers[("GET", "/open-apis/docx/v1/documents/doxcnSecretDoc01")] = lambda req: json_resp(
        {"code": 99991677, "msg": "user token expired"}, status=401
    )
    fake.handlers[("GET", "/open-apis/docs/v1/content")] = lambda req: json_resp(
        {"code": 99991677, "msg": "user token expired"}, status=401
    )

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            res, _ = await mcp_rpc(
                http,
                "tools/call",
                {"name": "read_feishu_doc", "arguments": {"doc": "doxcnSecretDoc01"}},
                headers={"X-Feishu-User-Token": USER_JWT},
            )
            assert res["structuredContent"]["ok"] is False
            assert res["structuredContent"]["error"]["code"] == "user_token_expired"
            # 绝不换取或回落到 tenant_access_token
            assert fake.tenant_token_calls == 0


async def test_create_feishu_doc_folder_guard_image_downgrade_rate_limit_retry_and_partial_write():
    # 1. 模式 A 未配 FEISHU_DEFAULT_FOLDER_TOKEN 时本地直接拒绝，带 x-upstream-calls: 0
    fake_no_folder = FakeFeishu()
    app_no_folder = create_app(make_settings(feishu_default_folder_token=""), transport=fake_no_folder.transport())
    async with app_no_folder.router.lifespan_context(app_no_folder):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_no_folder), base_url="http://feishu"
        ) as http:
            res, headers = await mcp_rpc(
                http,
                "tools/call",
                {"name": "create_feishu_doc", "arguments": {"title": "周报", "markdown": "# 标题"}},
            )
            assert headers.get("x-upstream-calls") == "0"
            assert res["structuredContent"]["error"]["code"] == "folder_not_configured"
            assert fake_no_folder.requests == []

    # 2. 正常多批写入 + 图片原地降级 + HTTP 400 code=99991400 频控退避重试成功
    fake = FakeFeishu()
    top_ids = ["b_top1", "b_top2"]
    sub1_children = [f"c1_{i}" for i in range(600)]
    sub2_children = [f"c2_{i}" for i in range(500)]
    raw_blocks = (
        [
            {
                "block_id": "b_top1",
                "block_type": 31,
                "children": sub1_children,
                "table": {"property": {"merge_info": [{}]}},
            }
        ]
        + [{"block_id": cid, "block_type": 2, "text": {"elements": []}} for cid in sub1_children[:-1]]
        + [{"block_id": sub1_children[-1], "block_type": 27, "image": {"token": ""}}]
        + [{"block_id": "b_top2", "block_type": 2, "children": sub2_children, "text": {"elements": []}}]
        + [{"block_id": cid, "block_type": 2, "text": {"elements": []}} for cid in sub2_children]
    )
    created_bodies: list[dict] = []
    descendant_calls = 0

    fake.handlers[("POST", "/open-apis/docx/v1/documents/blocks/convert")] = lambda req: json_resp(
        {"code": 0, "data": {"first_level_block_ids": top_ids, "blocks": raw_blocks}}
    )

    def handle_create(req: httpx.Request) -> httpx.Response:
        created_bodies.append(json.loads(req.content))
        return json_resp({"code": 0, "data": {"document": {"document_id": "doxcnCreated001", "title": "周报"}}})

    def handle_descendant(req: httpx.Request) -> httpx.Response:
        nonlocal descendant_calls
        descendant_calls += 1
        body = json.loads(req.content)
        # 校验只读字段已被清除、图片块已改为文本块
        for blk in body["descendants"]:
            assert blk.get("block_type") != 27
            assert "merge_info" not in json.dumps(blk)
        # 模拟第 2 批首次撞上应用级频控（HTTP 400 + 99991400），退避重试后成功
        if descendant_calls == 2:
            return json_resp({"code": 99991400, "msg": "rate limit"}, status=400)
        return json_resp({"code": 0, "data": {}})

    fake.handlers[("POST", "/open-apis/docx/v1/documents")] = handle_create
    fake.handlers[("POST", "/open-apis/docx/v1/documents/doxcnCreated001/blocks/doxcnCreated001/descendant")] = (
        handle_descendant
    )

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            res, headers = await mcp_rpc(
                http,
                "tools/call",
                {"name": "create_feishu_doc", "arguments": {"title": "周报", "markdown": "# 内容"}},
            )
            assert "x-upstream-calls" not in headers
            sc = res["structuredContent"]
            assert sc == {
                "ok": True,
                "document_id": "doxcnCreated001",
                "title": "周报",
                "url": "https://acme.feishu.cn/docx/doxcnCreated001",
                "written_blocks": 1102,
                "warnings": ["images_dropped"],
            }
            assert created_bodies == [{"title": "周报", "folder_token": DEFAULT_FOLDER}]
            assert descendant_calls == 3

    # 3. 第 2 批持续失败时返回 partial_write 并保留已写入块计数与文档链接
    batch_attempt = 0

    def fail_second_batch(_req: httpx.Request) -> httpx.Response:
        nonlocal batch_attempt
        batch_attempt += 1
        if batch_attempt == 1:
            return json_resp({"code": 0, "data": {}})
        return json_resp({"code": 500, "msg": "boom"}, status=500)

    fake.handlers[("POST", "/open-apis/docx/v1/documents/doxcnCreated001/blocks/doxcnCreated001/descendant")] = (
        fail_second_batch
    )
    app2 = create_app(make_settings(), transport=fake.transport())
    async with app2.router.lifespan_context(app2):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://feishu") as http:
            res_pw, _ = await mcp_rpc(
                http,
                "tools/call",
                {"name": "create_feishu_doc", "arguments": {"title": "周报", "markdown": "# 内容"}},
            )
            sc_pw = res_pw["structuredContent"]
            assert sc_pw["ok"] is False
            assert sc_pw["error"]["code"] == "partial_write"
            assert sc_pw["document_id"] == "doxcnCreated001"
            assert sc_pw["url"] == "https://acme.feishu.cn/docx/doxcnCreated001"
            assert sc_pw["written_blocks"] == 601
            assert sc_pw["total_blocks"] == 1102


async def test_create_feishu_doc_oversized_single_subtree_does_not_create_orphan_doc():
    fake = FakeFeishu()
    created = False
    huge_children = [f"c_{i}" for i in range(1000)]
    huge_blocks = [{"block_id": "root_tbl", "block_type": 31, "children": huge_children}] + [
        {"block_id": cid, "block_type": 2} for cid in huge_children
    ]
    fake.handlers[("POST", "/open-apis/docx/v1/documents/blocks/convert")] = lambda req: json_resp(
        {"code": 0, "data": {"first_level_block_ids": ["root_tbl"], "blocks": huge_blocks}}
    )

    def should_not_create(_req: httpx.Request) -> httpx.Response:
        nonlocal created
        created = True
        return json_resp({"code": 0, "data": {"document": {"document_id": "doxcnOrphan"}}})

    fake.handlers[("POST", "/open-apis/docx/v1/documents")] = should_not_create

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            res, _ = await mcp_rpc(
                http,
                "tools/call",
                {"name": "create_feishu_doc", "arguments": {"title": "超大表格", "markdown": "|a|"}},
            )
            assert res["structuredContent"]["error"]["code"] == "content_too_large"
            assert created is False


async def test_read_feishu_bitable_multi_table_list_and_filtered_search():
    fake = FakeFeishu()
    fake.handlers[("GET", "/open-apis/bitable/v1/apps/bascnMulti01/tables")] = lambda req: json_resp(
        {
            "code": 0,
            "data": {
                "items": [
                    {"table_id": "tblTasks01", "name": "任务表"},
                    {"table_id": "tblBugs02", "name": "缺陷表"},
                ],
                "has_more": False,
            },
        }
    )
    fake.handlers[("GET", "/open-apis/bitable/v1/apps/bascnMulti01/tables/tblTasks01/fields")] = lambda req: json_resp(
        {
            "code": 0,
            "data": {
                "items": [
                    {"field_id": "f1", "field_name": "任务名", "type": 1},
                    {"field_id": "f2", "field_name": "负责人", "type": 11},
                ],
                "has_more": False,
            },
        }
    )

    captured_search: dict[str, Any] = {}

    def handle_records_search(req: httpx.Request) -> httpx.Response:
        captured_search["query"] = dict(req.url.params)
        captured_search["body"] = json.loads(req.content)
        return json_resp(
            {
                "code": 0,
                "data": {
                    "items": [
                        {
                            "record_id": "rec_1",
                            "fields": {
                                "任务名": [{"text": "上线飞书 MCP", "type": "text"}],
                                "负责人": [{"id": "ou_owner12345", "name": "Sean"}],
                            },
                        }
                    ],
                    "total": 1,
                    "has_more": True,
                    "page_token": "page_next_2",
                },
            }
        )

    fake.handlers[("POST", "/open-apis/bitable/v1/apps/bascnMulti01/tables/tblTasks01/records/search")] = (
        handle_records_search
    )

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            # 1. 多子表未传 table_id -> 返回 table_list
            list_res, _ = await mcp_rpc(
                http,
                "tools/call",
                {"name": "read_feishu_bitable", "arguments": {"bitable": "bascnMulti01"}},
            )
            assert list_res["structuredContent"]["mode"] == "table_list"
            assert len(list_res["structuredContent"]["tables"]) == 2

            # 2. 对人员列传显示名 -> 预校验拦截 unsupported_filter_field，不打 records/search
            bad_filter_res, _ = await mcp_rpc(
                http,
                "tools/call",
                {
                    "name": "read_feishu_bitable",
                    "arguments": {
                        "bitable": "https://acme.feishu.cn/base/bascnMulti01?table=tblTasks01",
                        "filter": [{"field": "负责人", "operator": "is", "value": "Sean"}],
                    },
                },
            )
            assert bad_filter_res["structuredContent"]["error"]["code"] == "unsupported_filter_field"
            assert captured_search == {}

            # 3. 合法过滤 + 同时带 view_id 时回显 view_ignored=True + 分页参数走 URL query
            ok_res, _ = await mcp_rpc(
                http,
                "tools/call",
                {
                    "name": "read_feishu_bitable",
                    "arguments": {
                        "bitable": "https://acme.feishu.cn/base/bascnMulti01?table=tblTasks01&view=vewBoard01",
                        "filter": [{"field": "任务名", "operator": "is_not", "value": "取消"}],
                        "limit": 25,
                    },
                },
            )
            sc = ok_res["structuredContent"]
            assert sc["ok"] is True
            assert sc["view_ignored"] is True
            assert "view_id" not in captured_search["body"]
            assert sc["next_page_token"] == "page_next_2"
            assert sc["records"][0]["fields"]["任务名"] == "上线飞书 MCP"
            assert captured_search["query"]["page_size"] == "25"
            assert captured_search["body"]["filter"] == {
                "conjunction": "and",
                "conditions": [{"field_name": "任务名", "operator": "isNot", "value": ["取消"]}],
            }


async def test_search_feishu_docs_mode_a_free_rejection_and_mode_b_dual_dedup():
    fake = FakeFeishu()
    fake.handlers[("POST", "/open-apis/suite/docs-api/search/object")] = lambda req: json_resp(
        {
            "code": 0,
            "data": {
                "docs_entities": [
                    {"docs_token": "doxcnSameUnderlying1", "docs_type": "docx", "title": "架构评审（云盘命中）"},
                    {"docs_token": "bascnStandalone2", "docs_type": "bitable", "title": "项目排期表"},
                ]
            },
        }
    )
    fake.handlers[("POST", "/open-apis/wiki/v1/nodes/search")] = lambda req: json_resp(
        {
            "code": 0,
            "data": {
                "items": [
                    {
                        "node_id": "wikcnNode01",
                        "obj_token": "doxcnSameUnderlying1",
                        "obj_type": 8,
                        "title": "架构评审",
                        "url": "https://acme.feishu.cn/wiki/wikcnNode01",
                    }
                ]
            },
        }
    )

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            # 模式 A：不调上游，回写 x-upstream-calls: 0
            mode_a_res, mode_a_headers = await mcp_rpc(
                http,
                "tools/call",
                {"name": "search_feishu_docs", "arguments": {"query": "架构"}},
            )
            assert mode_a_headers.get("x-upstream-calls") == "0"
            assert mode_a_res["structuredContent"]["error"]["code"] == "user_token_required"
            assert fake.requests == []

            # 模式 B：并发查知识库与云空间，同一底层 docx 自动去重
            mode_b_res, mode_b_headers = await mcp_rpc(
                http,
                "tools/call",
                {"name": "search_feishu_docs", "arguments": {"query": "架构", "count": 10}},
                headers={"X-Feishu-User-Token": USER_JWT},
            )
            assert "x-upstream-calls" not in mode_b_headers
            sc = mode_b_res["structuredContent"]
            assert sc["ok"] is True
            assert sc["count"] == 2
            assert [item["token"] for item in sc["items"]] == ["wikcnNode01", "bascnStandalone2"]
            assert sc["items"][1]["url"] == "https://acme.feishu.cn/base/bascnStandalone2"

            # 单路限频/超时而另一路成功时，保留成功路结果并在 limitations 标注原因
            fake.handlers[("POST", "/open-apis/suite/docs-api/search/object")] = lambda req: json_resp(
                {"code": 99991400, "msg": "rate limit"}, status=429
            )
            degraded_res, _ = await mcp_rpc(
                http,
                "tools/call",
                {"name": "search_feishu_docs", "arguments": {"query": "架构", "count": 10}},
                headers={"X-Feishu-User-Token": USER_JWT},
            )
            sc_deg = degraded_res["structuredContent"]
            assert sc_deg["ok"] is True
            assert [item["token"] for item in sc_deg["items"]] == ["wikcnNode01"]
            assert sc_deg["limitations"] == ["drive_search_rate_limited"]


async def test_oauth_v3_token_exchange_and_refresh_endpoint():
    fake = FakeFeishu()
    captured_forms: list[dict[str, list[str]]] = []

    def handle_oauth_v3(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://accounts.feishu.cn/oauth/v3/token"
        # 绝不能带 Basic Auth 头，避免飞书报 20070
        assert "authorization" not in req.headers
        form = parse_qs(req.content.decode())
        captured_forms.append(form)
        grant = form["grant_type"][0]
        if grant == "authorization_code":
            if form.get("code") == ["bad_pkce"]:
                return json_resp({"code": 20049, "error": "invalid_grant", "error_description": "pkce"}, status=400)
            return json_resp(
                {
                    "code": 0,
                    "access_token": USER_JWT,
                    "token_type": "Bearer",
                    "expires_in": 7200,
                    "refresh_token": "eyJhbGciOiJFUzI1NiJ9.refresh_new_1.sig",
                    "refresh_token_expires_in": 604800,
                    "scope": "docx:document wiki:wiki:readonly offline_access",
                }
            )
        return json_resp(
            {
                "code": 0,
                "access_token": "eyJhbGciOiJFUzI1NiJ9.access_refreshed_2.sig",
                "token_type": "Bearer",
                "expires_in": 7199,
                "refresh_token": "eyJhbGciOiJFUzI1NiJ9.refresh_rotated_2.sig",
                "refresh_token_expires_in": 604800,
                "scope": "docx:document wiki:wiki:readonly offline_access",
            }
        )

    fake.handlers[("POST", "/oauth/v3/token")] = handle_oauth_v3
    fake.handlers[("GET", "/open-apis/authen/v1/user_info")] = lambda req: json_resp(
        {"code": 0, "data": {"open_id": "ou_sean_admin_01", "name": "Sean"}}
    )

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            # 1. 本地缺参拒绝 -> 带 x-upstream-calls: 0
            local_bad = await http.post("/v1/oauth/token", json={"grant_type": "authorization_code"})
            assert local_bad.status_code == 400
            assert local_bad.headers.get("x-upstream-calls") == "0"

            # 2. 授权码换票：原样透传 code_verifier 与 redirect_uri，并自动调 user_info 附上 open_id
            exch = await http.post(
                "/v1/oauth/token",
                json={
                    "grant_type": "authorization_code",
                    "code": "auth_code_once_123",
                    "code_verifier": "TxYmzM4PHLBlqm5NtnCmwxMH8mFlRWl_ipie3O0aVzo",
                    "redirect_uri": "https://fusion.example.com/api/feishu/callback",
                },
            )
            assert exch.status_code == 200
            assert exch.headers.get("cache-control") == "no-store"
            assert "x-upstream-calls" not in exch.headers
            data = exch.json()
            assert data["access_token"] == USER_JWT
            assert data["refresh_token"] == "eyJhbGciOiJFUzI1NiJ9.refresh_new_1.sig"
            assert data["open_id"] == "ou_sean_admin_01"
            assert captured_forms[0] == {
                "grant_type": ["authorization_code"],
                "client_id": [APP_ID],
                "client_secret": [APP_SECRET],
                "code": ["auth_code_once_123"],
                "code_verifier": ["TxYmzM4PHLBlqm5NtnCmwxMH8mFlRWl_ipie3O0aVzo"],
                "redirect_uri": ["https://fusion.example.com/api/feishu/callback"],
            }

            # 3. refresh_token 刷新：返回轮换后的新 refresh_token，不再多调 user_info
            before_count = len(fake.requests)
            ref = await http.post(
                "/v1/oauth/token",
                json={"grant_type": "refresh_token", "refresh_token": "eyJhbGciOiJFUzI1NiJ9.refresh_new_1.sig"},
            )
            assert ref.status_code == 200
            assert len(fake.requests) - before_count == 1
            assert ref.json()["refresh_token"] == "eyJhbGciOiJFUzI1NiJ9.refresh_rotated_2.sig"
            assert "open_id" not in ref.json()

            # 4. PKCE 校验失败 20049 映射
            pkce_err = await http.post(
                "/v1/oauth/token",
                json={"grant_type": "authorization_code", "code": "bad_pkce"},
            )
            assert pkce_err.status_code == 400
            assert pkce_err.json()["error"] == "pkce_verification_failed"
            assert pkce_err.json()["feishu_code"] == 20049

            # 5. 换票成功后若 user_info 失败（5xx/限频），绝不丢弃刚消费单次 code 换回的令牌，附带 warnings 返回
            fake.handlers[("GET", "/open-apis/authen/v1/user_info")] = lambda req: json_resp(
                {"code": 500, "msg": "temporary error"}, status=502
            )
            exch_warn = await http.post(
                "/v1/oauth/token",
                json={"grant_type": "authorization_code", "code": "auth_code_once_456"},
            )
            assert exch_warn.status_code == 200
            warn_body = exch_warn.json()
            assert warn_body["access_token"] == USER_JWT
            assert warn_body["refresh_token"] == "eyJhbGciOiJFUzI1NiJ9.refresh_new_1.sig"
            assert "open_id" not in warn_body
            assert warn_body["warnings"] == ["user_info_unavailable"]


async def test_shared_http_client_does_not_persist_cookies_across_requests():
    fake = FakeFeishu()
    seen_cookies: list[str | None] = []

    def handle_doc(req: httpx.Request) -> httpx.Response:
        seen_cookies.append(req.headers.get("cookie"))
        return json_resp(
            {"code": 0, "data": {"document": {"document_id": "doxcnCookieTest1", "title": "T"}}},
            headers={"set-cookie": "feishu_sid=should_not_persist; Path=/"},
        )

    fake.handlers[("GET", "/open-apis/docx/v1/documents/doxcnCookieTest1")] = handle_doc
    fake.handlers[("GET", "/open-apis/docs/v1/content")] = lambda req: json_resp({"code": 0, "data": {"content": "ok"}})

    app = create_app(make_settings(), transport=fake.transport())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feishu") as http:
            await mcp_rpc(http, "tools/call", {"name": "read_feishu_doc", "arguments": {"doc": "doxcnCookieTest1"}})
            await mcp_rpc(http, "tools/call", {"name": "read_feishu_doc", "arguments": {"doc": "doxcnCookieTest1"}})

    assert seen_cookies == [None, None]
