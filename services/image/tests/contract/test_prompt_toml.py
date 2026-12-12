"""TOML prompt extraction: layered family/model inheritance, per-model fallback isolation, hot-overrides, and MCP/judge prompts."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from fastmcp import Client

from src.mcp.owned import owned_mcp
from src.services.prompt_store import (
    BUILTIN_PROMPTS_DIR,
    load_mcp_legacy_prompts,
    load_mcp_v2_prompts,
    load_model_prompt,
    load_reference_judge_prompts,
)
from tests.conftest import FAKE_PNG_B64, make_gemini_response, make_seedream_response


def _write_toml(path: Path, content: str, *, bump_ns: int = 1_000_000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_ns = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(content, encoding="utf-8")
    now_ns = path.stat().st_mtime_ns
    if now_ns <= prev_ns:
        os.utime(path, ns=(prev_ns + bump_ns, prev_ns + bump_ns))


def test_all_builtin_prompt_tomls_load_and_support_family_inheritance(tmp_path: Path):
    assert (BUILTIN_PROMPTS_DIR / "mcp_v2.toml").is_file()
    assert (BUILTIN_PROMPTS_DIR / "mcp_legacy.toml").is_file()
    assert (BUILTIN_PROMPTS_DIR / "reference_judge.toml").is_file()

    mcp_v2, _ = load_mcp_v2_prompts(None)
    assert "uploaded by the user" in mcp_v2.parameters.source_image_id
    assert "Only images generated in this conversation can be edited" not in mcp_v2.parameters.source_image_id
    assert "quote exact text verbatim" in mcp_v2.parameters.prompt
    assert "Omit it when editing with source_image_id" in mcp_v2.parameters.style

    assert "quality=standard" in load_mcp_legacy_prompts(None).server.instructions
    judge = load_reference_judge_prompts(None)
    assert "vehicles, buildings, landmarks" in judge.judge.prompt

    # gemini-nano-banana-3 overrides style_template while gemini-2.5-flash-image inherits gemini.toml
    nb3 = load_model_prompt("gemini-nano-banana-3", "Google")
    g25 = load_model_prompt("gemini-2.5-flash-image", "Google")
    assert nb3.render("a cat", style="watercolor") == "a cat\nStyle: watercolor."
    assert g25.render("a cat", style="watercolor") == "a cat, style: watercolor"

    # Standalone evaluation custom_toml overrides specific fields cleanly
    candidate = tmp_path / "candidate_eval.toml"
    candidate.write_text('[prompt]\nsuffix = " [high-detail-eval]"\n', encoding="utf-8")
    eval_cfg = load_model_prompt("gemini-nano-banana-3", "Google", custom_toml=candidate)
    assert eval_cfg.render("a cat", style="ink") == "a cat\nStyle: ink. [high-detail-eval]"


@pytest.mark.asyncio
async def test_per_model_toml_formats_each_attempt_independently_on_fallback(monkeypatch, client, app):
    monkeypatch.setenv("TEST_ARK_API_KEY", "k")
    app.state.settings.default_model = "gemini-nano-banana-3"
    app.state.settings.default_fallback_model = "doubao-seedream-5-0-flash"

    seen: list[tuple[str, str]] = []

    async def transport_fn(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/chat/completions"):
            seen.append(("gemini", body["messages"][0]["content"]))
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "content_filter", "message": {"content": "blocked"}}]},
            )
        seen.append(("ark", body["prompt"]))
        return httpx.Response(200, json=make_seedream_response())

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(transport_fn))

    resp = await client.post("/v1/generate", json={"prompt": "a lighthouse", "style": "watercolor"})
    assert resp.status_code == 200
    assert resp.json()["fallback_used"] is True
    # Attempt 1 used gemini-nano-banana-3.toml; Attempt 2 used seedream.toml without cross-contamination!
    assert seen == [
        ("gemini", "a lighthouse\nStyle: watercolor."),
        ("ark", "a lighthouse, style: watercolor"),
    ]


@pytest.mark.asyncio
async def test_hot_override_model_and_mcp_toml_with_fail_safe_rejection(client, app):
    prompts_root = Path(app.state.settings.storage_dir).parent / "prompts"
    app.state.settings.default_model = "gemini-nano-banana-3"

    captured_prompts: list[str] = []

    async def transport_fn(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_prompts.append(body["messages"][0]["content"])
        return httpx.Response(200, json=make_gemini_response(FAKE_PNG_B64))

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(transport_fn))

    # 1. Hot-override gemini-nano-banana-3.toml in storage/prompts/models/
    nb3_override = prompts_root / "models" / "gemini-nano-banana-3.toml"
    _write_toml(nb3_override, '[prompt]\nsuffix = " [hot-v1]"\n')

    r1 = await client.post("/v1/generate", json={"prompt": "mountain", "no_cache": True})
    assert r1.status_code == 200
    assert captured_prompts[-1] == "mountain [hot-v1]"

    # 2. Write broken TOML syntax -> rejected safely, previous valid [hot-v1] stays active!
    _write_toml(nb3_override, "[prompt\nbroken =", bump_ns=2_000_000)
    r2 = await client.post("/v1/generate", json={"prompt": "river", "no_cache": True})
    assert r2.status_code == 200
    assert captured_prompts[-1] == "river [hot-v1]"

    # 3. Delete override -> reverts to built-in TOML immediately
    nb3_override.unlink()
    r3 = await client.post("/v1/generate", json={"prompt": "forest", "no_cache": True})
    assert r3.status_code == 200
    assert captured_prompts[-1] == "forest"

    # 4. Hot-override mcp_v2.toml -> owned_mcp list_tools immediately reflects updated description
    mcp_override = prompts_root / "mcp_v2.toml"
    _write_toml(mcp_override, '[tool]\ndescription = "Custom hot-reloaded MCP v2 tool description."\n')
    async with Client(owned_mcp) as mcp_client:
        (tool,) = await mcp_client.list_tools()
    assert tool.description == "Custom hot-reloaded MCP v2 tool description."

    mcp_override.unlink()
    async with Client(owned_mcp) as mcp_client:
        (tool_reverted,) = await mcp_client.list_tools()
    assert "Generate a new image from a text description" in tool_reverted.description
