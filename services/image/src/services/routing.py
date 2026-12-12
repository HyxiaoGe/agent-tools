"""统一生图路由策略（RoutingPolicy）与基于 storage/routing.json 的零重启热切换。

设计原则：
1. `.env` / `Settings` 作为启动基线默认值；未放置 `routing.json` 时完全按 `Settings` 动态计算。
2. `storage/routing.json` 存在时，按文件 `(st_mtime_ns, st_size)` 自动热加载并覆盖对应字段：
   - 支持热切 `default_model`、`quality_models`（`standard` / `high`）、`fallback_models`、`provider_daily_limits`；
   - 支持 `extra_models` 动态注册新模型（例如新发布的 Gemini / Seedream 模型 ID），无需改代码重新发版即可上线试用；
   - 新文件格式错误或模型名非法时，打告警日志并继续保留上一版合法配置，绝不中断线上流量；
   - 删除 `routing.json` 自动回退至 `.env` 基线配置。
3. 路由变更导致 `/v2/mcp` 可用比例集合变化时，自动触发监听器热更新 FastMCP 工具 Schema。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.config import (
    GEMINI_FLASH_31_ASPECT_RATIOS,
    PROVIDER_NAMES,
    QUOTA_PROVIDERS,
    SUPPORTED_MODELS,
    EndpointType,
    ModelInfo,
    SearchType,
    Settings,
    parse_provider_limits,
)
from src.services.providers import supports_info_aspect_ratio

logger = structlog.get_logger()

MODEL_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_.-]{1,120}$")


class ExtraModelSpec(BaseModel):
    """运行时通过 routing.json 动态登记的新模型定义。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    provider: Literal["Google", "Volcano", "Alibaba"]
    endpoint_type: EndpointType | None = None
    aspect_ratios: list[str] | None = None
    search_types: list[SearchType] = Field(default_factory=list)
    ark_model_id: str | None = None
    sequential_param: bool = False
    ark_min_pixels: int = Field(3_686_400, gt=0)
    ark_max_pixels: int = Field(16_777_216, gt=0)

    def to_model_info(self, model_id: str) -> ModelInfo:
        if not MODEL_ID_PATTERN.fullmatch(model_id):
            raise ValueError(f"Invalid extra_models id {model_id!r}")
        if self.ark_min_pixels > self.ark_max_pixels:
            raise ValueError(f"extra_models[{model_id!r}]: ark_min_pixels cannot exceed ark_max_pixels")
        default_endpoint: EndpointType = (
            "images" if self.provider == "Volcano" else ("dashscope" if self.provider == "Alibaba" else "chat")
        )
        endpoint = self.endpoint_type or default_endpoint
        ratios: tuple[str, ...] | None
        if self.aspect_ratios is not None:
            for r in self.aspect_ratios:
                if not re.fullmatch(r"\d{1,5}:\d{1,5}", r) or any(int(s) == 0 for s in r.split(":")):
                    raise ValueError(f"extra_models[{model_id!r}] has invalid aspect_ratio {r!r}")
            ratios = tuple(self.aspect_ratios)
        elif endpoint == "chat":
            ratios = GEMINI_FLASH_31_ASPECT_RATIOS
        else:
            ratios = None
        return ModelInfo(
            id=model_id,
            name=self.name,
            provider=self.provider,
            endpoint_type=endpoint,
            aspect_ratios=ratios,
            search_types=tuple(self.search_types),
            ark_model_id=self.ark_model_id,
            sequential_param=self.sequential_param,
            ark_min_pixels=self.ark_min_pixels,
            ark_max_pixels=self.ark_max_pixels,
        )


class QualityModelsOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    standard: str | None = None
    high: str | None = None


class RoutingOverrideFile(BaseModel):
    """storage/routing.json 的校验结构（未填写的字段继承 Settings/.env）。"""

    model_config = ConfigDict(extra="forbid")

    default_model: str | None = None
    quality_models: QualityModelsOverride | None = None
    fallback_models: list[str] | str | None = None
    provider_daily_limits: dict[str, int] | str | None = None
    extra_models: dict[str, ExtraModelSpec] = Field(default_factory=dict)

    @field_validator("fallback_models")
    @classmethod
    def _parse_fallbacks(cls, v: list[str] | str | None) -> list[str] | None:
        if v is None:
            return None
        items = v.split(",") if isinstance(v, str) else v
        return [m.strip() for m in items if m and m.strip()]

    @field_validator("provider_daily_limits")
    @classmethod
    def _parse_limits(cls, v: dict[str, int] | str | None) -> dict[str, int] | None:
        if v is None:
            return None
        if isinstance(v, str):
            return parse_provider_limits(v)
        parsed: dict[str, int] = {}
        for raw_name, count in v.items():
            name = raw_name.strip().lower()
            if name not in QUOTA_PROVIDERS:
                raise ValueError(f"Unknown provider {raw_name!r}; use {', '.join(QUOTA_PROVIDERS)}")
            if type(count) is not int or count < 0:
                raise ValueError(f"Daily limit for {name!r} must be a non-negative integer")
            parsed[name] = count
        return parsed


@dataclass(frozen=True)
class RoutingPolicy:
    default_model: str
    quality_models: dict[str, str]
    fallback_models: tuple[str, ...]
    daily_limits: dict[str, int]
    models: dict[str, ModelInfo]
    source: Literal["settings", "file"] = "settings"

    @classmethod
    def from_settings(cls, settings: Settings) -> RoutingPolicy:
        return cls(
            default_model=settings.default_model,
            quality_models={
                "standard": settings.quality_standard_model,
                "high": settings.quality_high_model,
            },
            fallback_models=settings.default_fallback_models,
            daily_limits=settings.daily_limits(),
            models=dict(SUPPORTED_MODELS),
            source="settings",
        )

    def resolve_initial_model(self, model: str | None, quality: str | None) -> tuple[str, str]:
        if model:
            return model, "model"
        if quality is not None:
            return self.quality_models[quality], "quality"
        return self.default_model, "default"

    def provider_for_model(self, model: str) -> str:
        return PROVIDER_NAMES[self.models[model].provider]

    def supports_aspect_ratio(self, model: str, aspect_ratio: str) -> bool:
        return supports_info_aspect_ratio(self.models[model], aspect_ratio)

    def tool_aspect_ratios(self) -> tuple[str, ...]:
        chain = {self.default_model, *self.quality_models.values(), *self.fallback_models}
        active = [m for m in chain if m in self.models]
        ratios = tuple(
            r for r in GEMINI_FLASH_31_ASPECT_RATIOS if all(self.supports_aspect_ratio(m, r) for m in active)
        )
        return ratios or ("1:1",)

    def snapshot(self) -> dict[str, object]:
        return {
            "source": self.source,
            "default_model": self.default_model,
            "quality_models": dict(self.quality_models),
            "fallback_models": list(self.fallback_models),
            "provider_daily_limits": dict(self.daily_limits),
        }


def build_override_policy(settings: Settings, raw_text: str) -> RoutingPolicy:
    """解析并校验 routing.json 内容，叠加在 Settings 基线之上生成新的 RoutingPolicy。"""
    payload = json.loads(raw_text)
    if not isinstance(payload, dict):
        raise ValueError("routing.json root must be a JSON object")
    override = RoutingOverrideFile.model_validate(payload)

    models = dict(SUPPORTED_MODELS)
    for model_id, spec in override.extra_models.items():
        models[model_id] = spec.to_model_info(model_id)

    default_model = (override.default_model or settings.default_model).strip()
    q_override = override.quality_models
    standard_model = (
        q_override.standard.strip() if q_override and q_override.standard else settings.quality_standard_model
    )
    high_model = q_override.high.strip() if q_override and q_override.high else settings.quality_high_model

    for label, mid in (
        ("default_model", default_model),
        ("quality_models.standard", standard_model),
        ("quality_models.high", high_model),
    ):
        if mid not in models:
            raise ValueError(f"{label} {mid!r} is not in supported or extra models")

    if override.fallback_models is not None:
        assert isinstance(override.fallback_models, list)
        fallbacks = tuple(override.fallback_models)
    else:
        # 未覆盖 fallback_models 时沿用 Settings，但自动剔除与新 default_model 重合的那一项
        fallbacks = tuple(m for m in settings.default_fallback_models if m != default_model)

    for fb in fallbacks:
        if fb not in models:
            raise ValueError(f"fallback_models entry {fb!r} is not in supported or extra models")
    if len(set(fallbacks)) != len(fallbacks):
        raise ValueError("fallback_models must not contain duplicates")

    limits = (
        dict(override.provider_daily_limits)
        if isinstance(override.provider_daily_limits, dict)
        else settings.daily_limits()
    )

    return RoutingPolicy(
        default_model=default_model,
        quality_models={"standard": standard_model, "high": high_model},
        fallback_models=fallbacks,
        daily_limits=limits,
        models=models,
        source="file",
    )


def _settings_signature(settings: Settings) -> tuple[object, ...]:
    return (
        settings.default_model,
        settings.quality_standard_model,
        settings.quality_high_model,
        settings.default_fallback_model,
        settings.provider_daily_limits,
    )


class RoutingWatcher:
    """按路径追踪 routing.json 的 mtime/size，变更时原子替换并在比例变化时通知回调。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file_sig: tuple[int, int] | None = None
        self._failed_sig: tuple[int, int] | None = None
        self._settings_sig: tuple[object, ...] | None = None
        self._file_policy: RoutingPolicy | None = None
        self._last_ratios: tuple[str, ...] | None = None
        self._listeners: dict[str, Callable[[RoutingPolicy], None]] = {}

    def set_listener(self, name: str, callback: Callable[[RoutingPolicy], None]) -> None:
        self._listeners[name] = callback

    def current(self, settings: Settings) -> RoutingPolicy:
        s_sig = _settings_signature(settings)
        try:
            st = self.path.stat()
            file_sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            file_sig = None

        reloaded = False
        if file_sig is None:
            if self._file_policy is not None or self._file_sig is not None:
                self._file_policy = None
                self._file_sig = None
                self._failed_sig = None
                logger.info("routing_override_removed", path=str(self.path))
                reloaded = True
            policy = RoutingPolicy.from_settings(settings)
        elif file_sig == self._file_sig and s_sig == self._settings_sig and self._file_policy is not None:
            policy = self._file_policy
        elif file_sig == self._failed_sig and s_sig == self._settings_sig:
            # 同一份坏文件不重复刷屏报错，沿用上一版合法策略或 Settings 基线。
            policy = self._file_policy or RoutingPolicy.from_settings(settings)
        else:
            try:
                raw_text = self.path.read_text(encoding="utf-8")
                policy = build_override_policy(settings, raw_text)
            except Exception as exc:
                self._failed_sig = file_sig
                self._settings_sig = s_sig
                logger.error("routing_reload_rejected", path=str(self.path), error=str(exc))
                policy = self._file_policy or RoutingPolicy.from_settings(settings)
            else:
                self._file_policy = policy
                self._file_sig = file_sig
                self._failed_sig = None
                self._settings_sig = s_sig
                reloaded = True
                logger.info(
                    "routing_reloaded",
                    path=str(self.path),
                    default_model=policy.default_model,
                    quality_models=policy.quality_models,
                    fallback_models=list(policy.fallback_models),
                    provider_daily_limits=policy.daily_limits,
                    extra_models=sorted(set(policy.models) - set(SUPPORTED_MODELS)),
                )

        self._settings_sig = s_sig
        ratios = policy.tool_aspect_ratios()
        if self._last_ratios is not None and ratios != self._last_ratios or reloaded:
            self._last_ratios = ratios
            for listener in list(self._listeners.values()):
                try:
                    listener(policy)
                except Exception:
                    logger.exception("routing_listener_failed", path=str(self.path))
        elif self._last_ratios is None:
            self._last_ratios = ratios
        return policy


_watchers: dict[str, RoutingWatcher] = {}


def get_watcher(settings: Settings) -> RoutingWatcher:
    key = str(settings.resolved_routing_path())
    watcher = _watchers.get(key)
    if watcher is None:
        watcher = RoutingWatcher(Path(key))
        _watchers[key] = watcher
    return watcher


def current_policy(settings: Settings) -> RoutingPolicy:
    return get_watcher(settings).current(settings)
