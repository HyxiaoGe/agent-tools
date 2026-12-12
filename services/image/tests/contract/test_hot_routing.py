"""Nano Banana 3 routing, storage/routing.json hot-switching, extra_models, and multi-provider cost accounting."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from fastmcp import Client

from src.config import SUPPORTED_MODELS
from src.mcp.owned import owned_mcp
from src.services.usage import gemini_estimate, qwen_estimate
from tests.conftest import FAKE_PNG_B64, make_gemini_response, make_seedream_response


def _write_routing(path: Path, data: dict | str, *, bump_ns: int = 1_000_000) -> None:
    raw = data if isinstance(data, str) else json.dumps(data)
    prev_ns = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(raw, encoding="utf-8")
    now_ns = path.stat().st_mtime_ns
    if now_ns <= prev_ns:
        os.utime(path, ns=(prev_ns + bump_ns, prev_ns + bump_ns))


def test_nano_banana_3_registered_with_full_ratios_and_web_image_grounding():
    info = SUPPORTED_MODELS["gemini-nano-banana-3"]
    assert info.provider == "Google"
    assert info.endpoint_type == "chat"
    assert info.search_types == ("web", "image")
    assert info.grounding is True
    assert "1:8" in info.aspect_ratios and "8:1" in info.aspect_ratios


@pytest.mark.asyncio
async def test_hot_switch_routing_file_updates_models_quality_fallbacks_and_quota_without_restart(client, app, routing):
    routing_path = app.state.settings.resolved_routing_path()
    routing.gemini = (200, make_gemini_response())
    routing.ark = (200, make_seedream_response())

    # 1. Baseline comes from Settings ("settings" source).
    initial_models = (await client.get("/v1/models")).json()
    assert initial_models["routing"]["source"] == "settings"
    assert initial_models["routing"]["default_model"] == "gemini-3-pro-image-preview"

    # 2. Write storage/routing.json -> hot-switch primary & both quality tiers to gemini-nano-banana-3,
    #    fallback to doubao-seedream-5-0-flash, and tighten google quota to 1.
    _write_routing(
        routing_path,
        {
            "default_model": "gemini-nano-banana-3",
            "quality_models": {
                "standard": "gemini-nano-banana-3",
                "high": "gemini-nano-banana-3",
            },
            "fallback_models": ["doubao-seedream-5-0-flash", "qwen-image-3.0"],
            "provider_daily_limits": {"google": 1, "volcano": 50, "alibaba": 20, "tavily": 30},
        },
    )

    switched = (await client.get("/v1/models")).json()
    assert switched["routing"] == {
        "source": "file",
        "default_model": "gemini-nano-banana-3",
        "quality_models": {"standard": "gemini-nano-banana-3", "high": "gemini-nano-banana-3"},
        "fallback_models": ["doubao-seedream-5-0-flash", "qwen-image-3.0"],
        "provider_daily_limits": {"google": 1, "volcano": 50, "alibaba": 20, "tavily": 30},
    }

    # First generation with quality=standard hits gemini-nano-banana-3 (uses the 1 daily google slot).
    r1 = await client.post("/v1/generate", json={"prompt": "first banana", "quality": "standard"})
    assert r1.status_code == 200
    assert r1.json()["requested_model"] == "gemini-nano-banana-3"
    assert r1.json()["model"] == "gemini-nano-banana-3"
    assert r1.json()["fallback_used"] is False

    # Second distinct generation hits google daily limit (1) and automatically falls back to Seedream!
    r2 = await client.post("/v1/generate", json={"prompt": "second banana", "quality": "high"})
    assert r2.status_code == 200
    assert r2.json()["requested_model"] == "gemini-nano-banana-3"
    assert r2.json()["model"] == "doubao-seedream-5-0-flash"
    assert r2.json()["fallback_used"] is True

    quota_resp = (await client.get("/v1/quota")).json()
    by_provider = {p["provider"]: p for p in quota_resp["providers"]}
    assert by_provider["google"]["limit"] == 1
    assert by_provider["google"]["used"] == 1
    assert by_provider["google"]["rejected"] == 1

    # 3. Deleting routing.json immediately reverts back to Settings baseline.
    routing_path.unlink()
    reverted = (await client.get("/v1/models")).json()
    assert reverted["routing"]["source"] == "settings"
    assert reverted["routing"]["default_model"] == "gemini-3-pro-image-preview"


@pytest.mark.asyncio
async def test_hot_switch_extra_models_and_fail_safe_on_bad_routing_file(client, app, routing):
    routing_path = app.state.settings.resolved_routing_path()
    routing.gemini = (200, make_gemini_response())

    # Register a brand-new future Gemini model without code deployment.
    _write_routing(
        routing_path,
        {
            "default_model": "gemini-nano-banana-4-exp",
            "quality_models": {"standard": "gemini-nano-banana-4-exp", "high": "gemini-nano-banana-4-exp"},
            "fallback_models": ["doubao-seedream-5-0-flash"],
            "extra_models": {
                "gemini-nano-banana-4-exp": {
                    "name": "Nano Banana 4 Experimental",
                    "provider": "Google",
                    "search_types": ["web", "image"],
                }
            },
        },
    )

    models_data = (await client.get("/v1/models")).json()
    ids = [m["id"] for m in models_data["models"]]
    assert "gemini-nano-banana-4-exp" in ids

    gen = await client.post("/v1/generate", json={"prompt": "future banana", "grounding": True})
    assert gen.status_code == 200
    assert gen.json()["model"] == "gemini-nano-banana-4-exp"
    assert gen.json()["grounding_used"] is True

    # Now write a broken routing.json (typo in model name) -> rejected, previous valid config stays active!
    _write_routing(routing_path, {"default_model": "non-existent-model-typo"}, bump_ns=2_000_000)

    still_working = await client.post("/v1/generate", json={"prompt": "still works after bad edit"})
    assert still_working.status_code == 200
    assert still_working.json()["model"] == "gemini-nano-banana-4-exp"

    # Malformed JSON also keeps the previous valid config alive.
    _write_routing(routing_path, "{broken json", bump_ns=4_000_000)
    still_working_2 = await client.post("/v1/generate", json={"prompt": "still works after syntax error"})
    assert still_working_2.status_code == 200
    assert still_working_2.json()["model"] == "gemini-nano-banana-4-exp"


@pytest.mark.asyncio
async def test_hot_switch_refreshes_owned_mcp_aspect_ratio_schema(app):
    routing_path = app.state.settings.resolved_routing_path()

    # Initial fixture default_model is gemini-3-pro-image-preview (10 ratios; no 1:8).
    async with Client(owned_mcp) as mcp_client:
        tools_before = await mcp_client.list_tools()
    schema_before = str(tools_before[0].input_schema["properties"]["aspect_ratio"])
    assert "1:8" not in schema_before

    # Hot-switch all tiers to 14-ratio / continuous models (gemini-nano-banana-3 + Seedream + Qwen 1:8..8:1).
    _write_routing(
        routing_path,
        {
            "default_model": "gemini-nano-banana-3",
            "quality_models": {"standard": "gemini-nano-banana-3", "high": "doubao-seedream-5-0-pro"},
            "fallback_models": ["doubao-seedream-5-0-flash", "qwen-image-3.0"],
        },
    )

    async with Client(owned_mcp) as mcp_client:
        tools_after = await mcp_client.list_tools()
    schema_after = str(tools_after[0].input_schema["properties"]["aspect_ratio"])
    assert "1:8" in schema_after and "8:1" in schema_after


@pytest.mark.asyncio
async def test_gemini_unsupported_location_400_falls_back_to_seedream(client, app, routing):
    app.state.settings.default_model = "gemini-nano-banana-3"
    app.state.settings.default_fallback_model = "doubao-seedream-5-0-flash"
    routing.gemini = (
        400,
        {
            "error": {
                "message": "GeminiException BadRequestError - User location is not supported for the API use.",
                "code": "400",
            }
        },
    )
    routing.ark = (200, make_seedream_response())

    resp = await client.post("/v1/generate", json={"prompt": "a lighthouse"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["requested_model"] == "gemini-nano-banana-3"
    assert data["model"] == "doubao-seedream-5-0-flash"
    assert data["fallback_used"] is True
    assert routing.calls == {"gemini": 1, "ark": 1}


@pytest.mark.asyncio
async def test_gemini_nano_banana_3_usage_cost_estimation_persists_usd_and_cny(client, app, monkeypatch):
    monkeypatch.setenv("TEST_SERVICE_KEY", "test-service-key")
    s = app.state.settings
    s.usage_enabled = True
    s.usage_db_path = s.storage_dir + "/usage.sqlite3"
    s.default_model = "gemini-nano-banana-3"

    body_with_usage = {
        **make_gemini_response(FAKE_PNG_B64),
        "usage": {
            "prompt_tokens": 11,
            "completion_tokens": 2794,
            "total_tokens": 2805,
            "completion_tokens_details": {
                "reasoning_tokens": 1674,
                "text_tokens": 0,
                "image_tokens": 1120,
            },
        },
    }
    app.state.http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=body_with_usage))
    )

    resp = await client.post("/v1/generate", json={"prompt": "lighthouse"})
    assert resp.status_code == 200
    report = (await client.get("/v1/usage")).json()
    assert report["estimate_complete"] is True
    assert report["unpriced_response_attempts"] == 0
    # 11*1.5e-6 + 1674*7.5e-6 + 1120*30e-6 = 0.0000165 + 0.012555 + 0.0336 = $0.0461715 -> 0.0462 USD
    assert report["estimated_cost_usd"] == "0.0462"
    assert float(report["estimated_cost_cny"]) > 0.30

    qwen_est = qwen_estimate(
        {"model": "qwen-image-3.0"},
        {"output": {"choices": [{"message": {"content": [{"image": "https://example.com/a.png"}]}}]}},
    )
    assert qwen_est["estimated_cost_cny"] == "0.15"
    assert gemini_estimate("gemini-nano-banana-3", {"choices": []}) == {}
