# image-service

AI image generation middleware. Wraps Google Gemini, Volcengine Seedream and Alibaba Qwen-Image behind a FastAPI REST + MCP interface with Redis caching, rate limiting, and Prometheus metrics.

## Architecture

- `src/api/` -- REST endpoints (generate, models, health)
- `src/services/` -- orchestration (generator, routing, cache, quota, metrics, references, reference_search)
- `src/services/providers/` -- provider adapters (`gemini.py`, `ark.py`, `dashscope.py`, `common.py`)
- `src/prompts/` -- built-in TOML prompts (`mcp_v2.toml`, `mcp_legacy.toml`, `reference_judge.toml`, and `models/{gemini,gemini-nano-banana-3,seedream,qwen}.toml`)
- `src/services/prompt_store.py` -- layered TOML loader (provider family base → model override → `storage/prompts/` mtime hot-override → eval `custom_toml`)
- `src/services/routing.py` -- unified `RoutingPolicy` + zero-restart `storage/routing.json` mtime hot-reload
- `src/middleware/` -- auth (product service key)
- `src/models/` -- Pydantic request/response schemas
- `src/mcp/` -- FastMCP tool servers: `/mcp` (generate_image, list_models; legacy contract, public static URLs) and `/v2/mcp` (`owned.py`: generate_image for products, images stored per product, id only)
- `src/services/image_store.py` -- `/v2/mcp` images: private dir + sqlite records (owner product, mime, size); products can also upload one (`POST /v1/images`, PNG/JPEG/WebP ≤ 4 MB, `model` = `upload`) to edit it later; fetched / deleted by id via `src/api/images.py` (`GET`/`DELETE /v1/images/{id}`, owner only)
- `src/config.py` -- Settings via pydantic-settings, supported model registry
- `src/main.py` -- App factory, lifespan, CORS, static files, metrics endpoint

## Key constraints

- Python 3.11+ required
- Redis required at runtime (caching + rate limiting + lock)
- LiteLLM Proxy required (`LITELLM_BASE_URL`, `LITELLM_API_KEY` env vars)
- Time budget: 135s per request across all models (see README "总等待预算与取消"); a timed-out model is never resent, connect errors retry within the budget
- Cache TTL: 7 days; thundering-herd protection via Redis locks
- Shared REST/MCP admission: 20 global / 20 per-product / 5 per-subject per 60s; concurrency 6 / 4 / 2, Redis atomic admission, bounded leases
- Per-provider daily quota (`PROVIDER_DAILY_LIMITS`, `src/services/quota.py`): reserve a slot right before every upstream request (cache hits don't); a used-up model provider raises `quota_exceeded` and falls back like `upstream_unavailable`; Tavily reference search is skipped. Redis errors fail closed. Never call a provider without going through `_call_model` / `find_references`, or the quota is skipped

## Dev commands

```bash
uv run uvicorn src.main:create_app --factory --reload --port 8090   # run dev server
uv run pytest                                                        # run tests
/opt/homebrew/bin/ruff check . && /opt/homebrew/bin/ruff format .     # lint + format
python scripts/check_architecture.py                                 # layer dependency check
```

## Config

Env vars loaded from `.env` (see `.env.example`), with optional zero-restart hot-switching via `storage/routing.json` (`ROUTING_FILE`). Key settings: `LITELLM_BASE_URL`, `LITELLM_API_KEY`, `REDIS_URL`, `DEFAULT_MODEL`, `QUALITY_STANDARD_MODEL`, `QUALITY_HIGH_MODEL`, `DEFAULT_FALLBACK_MODEL`, `PROVIDER_DAILY_LIMITS`, `PRODUCTS` (required product-key mapping), `SERVICE_BASE_URL`, `TAVILY_API_KEYS`.

## Docs index

- `docs/ARCHITECTURE.md` -- layer diagram and data flow
- `docs/CODING_CONVENTIONS.md` -- code style and project rules

## Deployment

Docker Compose on the dev server (self-hosted runner). CI runs ruff lint + architecture check before deploy. Port 8090.
