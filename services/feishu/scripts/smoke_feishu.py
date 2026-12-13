"""部署冒烟：在 feishu-service 容器内校验健康检查、MCP 工具清单与 `x-upstream-calls: 0` 回写；
若容器已配置飞书自建应用凭证，进一步实测换取一次 `tenant_access_token` 确认与开放平台连通且密钥有效。

用法：docker exec -i feishu-service python - < scripts/smoke_feishu.py
"""

import asyncio
import json
import sys
import urllib.request

BASE = "http://localhost:8096"
EXPECTED_TOOLS = ["create_feishu_doc", "read_feishu_bitable", "read_feishu_doc", "search_feishu_docs"]


def get(path: str) -> tuple[dict, dict[str, str]]:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=15) as response:
        headers = {k.lower(): v for k, v in response.headers.items()}
        return json.loads(response.read().decode()), headers


def rpc(method: str, params: dict | None = None) -> tuple[dict, dict[str, str]]:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    request = urllib.request.Request(
        f"{BASE}/mcp",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "x-caller-app": "smoke",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        headers = {k.lower(): v for k, v in response.headers.items()}
        text = response.read().decode()
    reply = json.loads(text)
    if "result" not in reply:
        sys.exit(f"MCP {method} failed: {text[:300]}")
    return reply["result"], headers


async def check_tenant_token() -> None:
    import httpx

    from app.client import FeishuClient, build_no_cookie_http_client
    from app.config import Settings

    settings = Settings()
    http: httpx.AsyncClient = build_no_cookie_http_client(settings.upstream_timeout_seconds)
    try:
        client = FeishuClient(settings, http)
        token = await client.get_tenant_access_token()
        if not token:
            sys.exit("tenant_access_token was empty")
    finally:
        await http.aclose()


def main() -> None:
    health, health_headers = get("/health")
    if health.get("status") != "ok" or health_headers.get("x-upstream-calls") != "0":
        sys.exit(f"unexpected /health response: {health}, headers={health_headers}")

    tools_res, _ = rpc("tools/list")
    tools = sorted(t["name"] for t in tools_res.get("tools", []))
    if tools != EXPECTED_TOOLS:
        sys.exit(f"unexpected MCP tools: {tools}")

    # 模式 A 下调 search_feishu_docs 不打上游，必须返回 user_token_required 且带 x-upstream-calls: 0
    call_res, call_headers = rpc("tools/call", {"name": "search_feishu_docs", "arguments": {"query": "smoke"}})
    structured = call_res.get("structuredContent") or {}
    err_code = (structured.get("error") or {}).get("code")
    if err_code != "user_token_required" or call_headers.get("x-upstream-calls") != "0":
        sys.exit(f"unexpected mode-A search response: {structured}, headers={call_headers}")

    print(f"mcp contract ok: tools={tools}, configured={health.get('configured')}")

    if health.get("app_credentials_configured"):
        asyncio.run(check_tenant_token())
        print("feishu live tenant_access_token check ok")
    else:
        print("feishu credentials not configured yet; skipped live tenant_access_token check")


main()
