from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EndpointType = Literal["chat", "images", "dashscope"]
SearchType = Literal["web", "image"]


# Aspect ratios Gemini image models accept via imageConfig.aspectRatio, verified
# against the live API on 2026-10-10 (unsupported ratios return HTTP 400).
GEMINI_ASPECT_RATIOS: tuple[str, ...] = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")
# 3.1 Flash additionally accepts the extreme ratios, and so do the GA models
# (nano-banana-3, nano-banana-2.1, 3.1-flash-image, 3-pro-image).
GEMINI_FLASH_31_ASPECT_RATIOS: tuple[str, ...] = (*GEMINI_ASPECT_RATIOS, "1:4", "4:1", "1:8", "8:1")


@dataclass(frozen=True)
class ModelInfo:
    id: str
    name: str
    provider: str
    endpoint_type: EndpointType = "chat"
    # None = continuous ratios, subject to the provider's limits.
    aspect_ratios: tuple[str, ...] | None = None
    # Google Search types the model accepts for grounding.
    search_types: tuple[SearchType, ...] = ()
    # Seedream only: pinned Ark wire id; None runs Settings.ark_model_id.
    ark_model_id: str | None = None
    # Pro / Flash reject sequential_image_generation; 4.x and Lite support it.
    sequential_param: bool = False
    ark_min_pixels: int = 3_686_400
    ark_max_pixels: int = 16_777_216

    @property
    def grounding(self) -> bool:
        return bool(self.search_types)


SUPPORTED_MODELS: dict[str, ModelInfo] = {
    "gemini-nano-banana-3": ModelInfo(
        id="gemini-nano-banana-3",
        name="Nano Banana 3",
        provider="Google",
        aspect_ratios=GEMINI_FLASH_31_ASPECT_RATIOS,
        search_types=("web", "image"),
    ),
    "gemini-nano-banana-2.1": ModelInfo(
        id="gemini-nano-banana-2.1",
        name="Nano Banana 2.1",
        provider="Google",
        aspect_ratios=GEMINI_FLASH_31_ASPECT_RATIOS,
        search_types=("web", "image"),
    ),
    "gemini-3.1-flash-image": ModelInfo(
        id="gemini-3.1-flash-image",
        name="Gemini 3.1 Flash Image (Nano Banana 2)",
        provider="Google",
        aspect_ratios=GEMINI_FLASH_31_ASPECT_RATIOS,
        search_types=("web", "image"),
    ),
    "gemini-3-pro-image": ModelInfo(
        id="gemini-3-pro-image",
        name="Gemini 3 Pro Image (Nano Banana Pro)",
        provider="Google",
        aspect_ratios=GEMINI_FLASH_31_ASPECT_RATIOS,
        search_types=("web",),
    ),
    # Google preview ids: past their earliest shutdown date (2026-06-25) and may
    # stop working at any time; kept for callers that still pass them.
    "nano-banana-pro-preview": ModelInfo(
        id="nano-banana-pro-preview",
        name="Nano Banana Pro",
        provider="Google",
        aspect_ratios=GEMINI_ASPECT_RATIOS,
        search_types=("web",),
    ),
    "gemini-3-pro-image-preview": ModelInfo(
        id="gemini-3-pro-image-preview",
        name="Gemini 3 Pro Image",
        provider="Google",
        aspect_ratios=GEMINI_ASPECT_RATIOS,
        search_types=("web",),
    ),
    "gemini-3.1-flash-image-preview": ModelInfo(
        id="gemini-3.1-flash-image-preview",
        name="Gemini 3.1 Flash Image",
        provider="Google",
        aspect_ratios=GEMINI_FLASH_31_ASPECT_RATIOS,
        search_types=("web", "image"),
    ),
    "gemini-2.5-flash-image": ModelInfo(
        id="gemini-2.5-flash-image",
        name="Gemini 2.5 Flash Image",
        provider="Google",
        aspect_ratios=GEMINI_ASPECT_RATIOS,
    ),
    "doubao-seedream-5-0-pro": ModelInfo(
        id="doubao-seedream-5-0-pro",
        name="Doubao Seedream 5.0 Pro",
        provider="Volcano",
        endpoint_type="images",
        ark_model_id="doubao-seedream-5-0-pro-260628",
        ark_min_pixels=921_600,
        ark_max_pixels=4_624_220,
    ),
    "doubao-seedream-5-0-flash": ModelInfo(
        id="doubao-seedream-5-0-flash",
        name="Doubao Seedream 5.0 Flash",
        provider="Volcano",
        endpoint_type="images",
        ark_model_id="doubao-seedream-5-0-flash-260915",
        ark_min_pixels=921_600,
        ark_max_pixels=4_624_220,
    ),
    "doubao-seedream-5-0-lite": ModelInfo(
        id="doubao-seedream-5-0-lite",
        name="Doubao Seedream 5.0 Lite",
        provider="Volcano",
        endpoint_type="images",
        ark_model_id="doubao-seedream-5-0-260128",
    ),
    # Alibaba Bailian (DashScope native multimodal-generation API).
    "qwen-image-3.0-pro": ModelInfo(
        id="qwen-image-3.0-pro",
        name="Qwen-Image 3.0 Pro",
        provider="Alibaba",
        endpoint_type="dashscope",
    ),
    "qwen-image-3.0": ModelInfo(
        id="qwen-image-3.0",
        name="Qwen-Image 3.0",
        provider="Alibaba",
        endpoint_type="dashscope",
    ),
    # Both 4.x aliases run Settings.ark_model_id (4.5 by default).
    "doubao-seedream-4-5": ModelInfo(
        id="doubao-seedream-4-5",
        name="Doubao Seedream 4.5",
        provider="Volcano",
        endpoint_type="images",
        sequential_param=True,
    ),
    "doubao-seedream-4-0": ModelInfo(
        id="doubao-seedream-4-0",
        name="Doubao Seedream 4.0",
        provider="Volcano",
        endpoint_type="images",
        sequential_param=True,
    ),
}

# 每日额度按上游计：模型的 provider → 额度名；tavily 是参考图搜索。
PROVIDER_NAMES = {"Volcano": "volcano", "Google": "google", "Alibaba": "alibaba"}
QUOTA_PROVIDERS = (*PROVIDER_NAMES.values(), "tavily")


def parse_provider_limits(raw: str) -> dict[str, int]:
    """解析 `volcano=100,google=100`；未列出的上游不限，0 表示当天不调。"""
    limits: dict[str, int] = {}
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        name, sep, value = entry.partition("=")
        name = name.strip().lower()
        if not sep or not name:
            raise ValueError(f"PROVIDER_DAILY_LIMITS entries must look like provider=count: {entry!r}")
        if name not in QUOTA_PROVIDERS:
            raise ValueError(f"PROVIDER_DAILY_LIMITS has unknown provider {name!r}; use {', '.join(QUOTA_PROVIDERS)}")
        try:
            limit = int(value.strip())
        except ValueError:
            raise ValueError(f"PROVIDER_DAILY_LIMITS count must be an integer: {entry!r}") from None
        if limit < 0:
            raise ValueError(f"PROVIDER_DAILY_LIMITS count must not be negative: {entry!r}")
        limits[name] = limit
    return limits


class ProductConfig(BaseModel):
    """凭证仅引用服务端环境变量；别名可安全用于日志和分账。"""

    service_key_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,127}$")
    ark_key_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,127}$")
    ark_key_alias: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,80}$")
    ark_resource_id: str | None = Field(None, max_length=128)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    litellm_base_url: str = Field("http://localhost:4000", description="LiteLLM Proxy URL")
    litellm_api_key: str = Field("", description="LiteLLM Virtual Key")
    # 默认主力、两档 quality 映射及备用链；运行期也可通过 storage/routing.json 零重启热切换。
    default_model: str = "gemini-nano-banana-3"
    quality_standard_model: str = "gemini-nano-banana-3"
    quality_high_model: str = "gemini-nano-banana-3"
    default_fallback_model: str | None = Field(
        "doubao-seedream-5-0-flash,qwen-image-3.0",
        description="Comma-separated backup models, tried in order when the caller passes no fallback_model; "
        "empty disables",
    )
    # 留空时默认取 STORAGE_DIR 的上一级 + /routing.json（即 storage/routing.json）；文件存在时按 mtime 自动热加载。
    routing_file: str | None = None
    # 留空时默认取 STORAGE_DIR 的上一级 + /prompts（即 storage/prompts）；同名 TOML 存在时按 mtime 热覆盖 src/prompts/。
    prompts_dir: str | None = None
    redis_url: str = "redis://redis:6379/0"
    storage_dir: str = "storage/images"
    static_url_prefix: str = "/static/images"
    owned_storage_dir: str | None = None
    image_db_path: str | None = None
    host: str = "0.0.0.0"
    port: int = 8090
    service_base_url: str = "http://localhost:8090"
    auth_mode: Literal["required"] = "required"
    products: dict[str, ProductConfig] = Field(default_factory=dict)
    usage_enabled: bool = True
    usage_db_path: str | None = None
    usage_retention_days: int = Field(90, ge=90)
    ark_billing_enabled: bool = False
    ark_billing_access_key: SecretStr = SecretStr("")
    ark_billing_secret_key: SecretStr = SecretStr("")
    ark_billing_region: str = Field("cn-beijing", pattern=r"^[a-z0-9-]{1,40}$")
    ark_billing_product_code: str = Field("Doubao-Seedream", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    rate_limit_global: int = Field(20, ge=1)
    rate_limit_product: int = Field(20, ge=1)
    rate_limit_user: int = Field(5, ge=1)
    rate_limit_window: int = Field(60, ge=1, le=3600)
    max_concurrent_global: int = Field(6, ge=1)
    max_concurrent_product: int = Field(4, ge=1)
    max_concurrent_user: int = Field(2, ge=1)
    cache_ttl_seconds: int = 604800  # 7 days
    generation_timeout_seconds: float = Field(135, gt=0, allow_inf_nan=False)
    model_timeout_seconds: float = Field(60, gt=0, allow_inf_nan=False)
    seedream_pro_timeout_seconds: float = Field(105, gt=0, allow_inf_nan=False)
    fallback_reserve_seconds: float = Field(30, ge=0, allow_inf_nan=False)
    min_model_budget_seconds: float = Field(5, gt=0, allow_inf_nan=False)
    ark_base_url: str = Field(
        "https://ark.cn-beijing.volces.com/api/v3",
        description="Ark OpenAI-compatible base URL",
    )
    ark_model_id: str = Field(
        "doubao-seedream-4-5-251128",
        description="Ark Seedream wire model id (version-pinned)",
    )
    dashscope_api_key: str = Field("", description="Alibaba Bailian (DashScope) API key (Qwen-Image)")
    dashscope_base_url: str = Field(
        "https://dashscope.aliyuncs.com/api/v1",
        description="DashScope native API base URL",
    )

    tavily_api_keys: str = Field("", description="Comma-separated Tavily API keys; empty disables reference search")
    reference_judge_model: str = Field("gemini-3.8-flash", description="LiteLLM model judging reference candidates")
    reference_search_images: int = Field(1, ge=1, le=2, description="Found reference images passed to the model")
    provider_daily_limits: str = "google=100,volcano=100,alibaba=50,tavily=100"
    quota_alert_ratio: float = Field(0.8, gt=0, lt=1)
    quota_alert_webhook: SecretStr = SecretStr("")
    quota_alert_sign_secret: SecretStr = SecretStr("")

    @field_validator("provider_daily_limits")
    @classmethod
    def _validate_provider_limits(cls, v: str) -> str:
        parse_provider_limits(v)
        return v

    def daily_limits(self) -> dict[str, int]:
        return parse_provider_limits(self.provider_daily_limits)

    def resolved_routing_path(self) -> Path:
        return Path(self.routing_file) if self.routing_file else Path(self.storage_dir).parent / "routing.json"

    @field_validator("default_fallback_model", mode="before")
    @classmethod
    def _normalize_fallback(cls, v: object) -> object:
        if not isinstance(v, str):
            return v
        models = [m.strip() for m in v.split(",") if m.strip()]
        return ",".join(models) or None

    @property
    def default_fallback_models(self) -> tuple[str, ...]:
        return tuple(self.default_fallback_model.split(",")) if self.default_fallback_model else ()

    @model_validator(mode="after")
    def _check_default_models(self) -> Settings:
        for app_id in self.products:
            if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", app_id):
                raise ValueError("PRODUCTS contains an invalid application identifier")
        key_envs = [product.service_key_env for product in self.products.values()]
        if len(set(key_envs)) != len(key_envs):
            raise ValueError("PRODUCTS must not share a service key")
        for field_name, model_id in (
            ("DEFAULT_MODEL", self.default_model),
            ("QUALITY_STANDARD_MODEL", self.quality_standard_model),
            ("QUALITY_HIGH_MODEL", self.quality_high_model),
        ):
            if model_id not in SUPPORTED_MODELS:
                raise ValueError(f"{field_name} '{model_id}' is not a supported model")
        chain = self.default_fallback_models
        if self.default_model in chain and "default_fallback_model" not in self.model_fields_set:
            chain = tuple(m for m in chain if m != self.default_model)
            self.default_fallback_model = ",".join(chain) or None
        for fallback in chain:
            if fallback not in SUPPORTED_MODELS:
                raise ValueError(f"DEFAULT_FALLBACK_MODEL '{fallback}' is not a supported model")
            if fallback == self.default_model:
                raise ValueError("DEFAULT_FALLBACK_MODEL must differ from DEFAULT_MODEL")
        if len(set(chain)) != len(chain):
            raise ValueError("DEFAULT_FALLBACK_MODEL lists a model twice")
        return self
