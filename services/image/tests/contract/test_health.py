"""Contract tests for GET /v1/health."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest


@pytest.mark.asyncio
async def test_health_healthy(client: httpx.AsyncClient):
    """T034: Returns healthy status when all deps OK."""
    resp = await client.get("/v1/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert "version" in data
    assert "checks" in data
    assert data["checks"]["redis"] == "ok"
    assert data["checks"]["storage"] == "ok"


@pytest.mark.asyncio
async def test_health_degraded_redis(client: httpx.AsyncClient, app):
    """T035: Returns 503 degraded when Redis is unavailable and hides raw exception text."""
    original_ping = app.state.cache.ping
    app.state.cache.ping = AsyncMock(side_effect=RuntimeError("redis://:secret-pass@10.0.0.5:6379 refused"))
    try:
        resp = await client.get("/v1/health")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "degraded"
        assert data["checks"]["redis"] == "error: redis unavailable"
        assert "secret-pass" not in resp.text
    finally:
        app.state.cache.ping = original_ping


@pytest.mark.asyncio
async def test_lifespan_creates_cookie_free_shared_http_client_and_cleans_up(tmp_path):
    """Lifespan auto-creates a shared AsyncClient that discards Set-Cookie and cleans up on shutdown."""
    from src.config import Settings
    from src.main import create_app

    settings = Settings(_env_file=None, storage_dir=str(tmp_path / "images"), usage_enabled=False)
    fresh_app = create_app(settings)
    assert not hasattr(fresh_app.state, "http_client")
    async with fresh_app.router.lifespan_context(fresh_app):
        client = fresh_app.state.http_client
        assert isinstance(client, httpx.AsyncClient)
        resp = httpx.Response(
            200, headers={"set-cookie": "sid=secret; Path=/"}, request=httpx.Request("GET", "https://example.com/a")
        )
        client.cookies.extract_cookies(resp)
        assert len(client.cookies) == 0
    assert not hasattr(fresh_app.state, "http_client")
