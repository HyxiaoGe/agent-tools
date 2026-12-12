"""分层 TOML 提示词加载、模型家族继承、热覆盖与模板渲染模块。

目录层级：
- 内置基线：`src/prompts/`（随 Git 版本控制与 Docker 镜像发布）
  - `mcp_v2.toml`：产品侧 `/v2/mcp` 工具说明、参数契约与防幻觉返回话术
  - `mcp_legacy.toml`：旧版 `/mcp` 工具服务级说明
  - `reference_judge.toml`：`reference_subject` 搜索词与视觉评审 Prompt
  - `models/{gemini,seedream,qwen}.toml`：按供应商家族的生图提示词基线
  - `models/<model_id>.toml`：可选的单模型精细覆盖（仅写差异字段，其余继承家族基线）
- 运行期热覆盖：`storage/prompts/`（或 `Settings.prompts_dir`）
  - 放置与 `src/prompts/` 同相对路径的 `.toml` 文件，按 `(st_mtime_ns, st_size)` 秒级零重启热加载；
  - 新文件存在 TOML 语法或字段校验错误时自动打告警日志并保留上一版合法配置，不中断线上请求；
  - 离线评测可直接向 `load_model_prompt(..., custom_toml=Path(...))` 传入候选 TOML 文件对比效果。
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict

from src.config import Settings

logger = structlog.get_logger()

BUILTIN_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
PROVIDER_FAMILY = {
    "Google": "gemini",
    "Volcano": "seedream",
    "Alibaba": "qwen",
}


def _strip_block(text: str) -> str:
    """去掉 TOML 多行字符串首尾换行并压缩多余空白为单行（保留显式段落结构的模板除外）。"""
    return " ".join(text.strip().split())


class McpServerSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instructions: str


class McpToolSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str


class McpParametersSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str
    aspect_ratio: str
    style: str
    regenerate: str
    reference_subject: str
    quality: str
    source_image_id: str


class McpResponsesSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    no_image_suffix: str
    success_generated: str
    success_edited: str
    reference_missing_note: str
    success_closing_generated: str
    success_closing_edited: str
    failure_source_image_unavailable: str
    failure_content_filtered_single: str
    failure_content_filtered_both: str
    failure_content_filtered_guidance: str
    failure_after_primary_filtered: str
    failure_retry_later: str
    failure_quota_exceeded: str
    failure_invalid_params: str
    failure_retryable: str
    failure_non_retryable: str


class McpV2Prompts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server: McpServerSection
    tool: McpToolSection
    parameters: McpParametersSection
    responses: McpResponsesSection


class McpLegacyPrompts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server: McpServerSection


class JudgeSearchSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query_template: str


class JudgePromptSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str


class ReferenceJudgePrompts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search: JudgeSearchSection
    judge: JudgePromptSection


class ModelPromptSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prefix: str = ""
    suffix: str = ""
    style_template: str = "{prompt}, style: {style}"
    edit_apply_style: bool = True
    edit_template: str = "{prompt}"


class ModelReferencesSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    single_hint: str = "参考图是 {subject} 的真实照片，外观以它为准。"
    with_edit_source_hint: str = "图1是要修改的原图；图{subject_index}是 {subject} 的真实照片，外观以它为准。"


class ModelParametersSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt_extend: bool = False


class ModelPromptConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: ModelPromptSection = ModelPromptSection()
    references: ModelReferencesSection = ModelReferencesSection()
    parameters: ModelParametersSection = ModelParametersSection()

    def render(
        self,
        raw_prompt: str,
        *,
        style: str | None = None,
        is_edit: bool = False,
        reference_subject: str | None = None,
        has_found_references: bool = False,
        subject_start_index: int = 1,
    ) -> str:
        """按当前生图模型的 TOML 模板渲染最终发往上游的文本提示词（不影响缓存 key）。"""
        text = raw_prompt.strip()
        if is_edit:
            text = self.prompt.edit_template.format(prompt=text)
        if self.prompt.prefix:
            text = f"{self.prompt.prefix}{text}"
        if style and (not is_edit or self.prompt.edit_apply_style):
            text = self.prompt.style_template.format(prompt=text, style=style)
        if self.prompt.suffix:
            text = f"{text}{self.prompt.suffix}"
        if has_found_references and reference_subject:
            if is_edit and subject_start_index >= 2:
                hint = self.references.with_edit_source_hint.format(
                    subject=reference_subject,
                    subject_index=subject_start_index,
                )
            else:
                hint = self.references.single_hint.format(
                    subject=reference_subject,
                    subject_index=subject_start_index,
                )
            if hint:
                text = f"{text.rstrip()}\n{hint}"
        return text


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


_SAFE_NAME = re.compile(r"^[a-zA-Z0-9_.-]{1,120}$")


def _contained_path(root_dir: Path, rel_path: str) -> Path:
    """校验解析后的真实路径仍在指定提示词根目录内（防目录穿越与外部符号链接）。"""
    root = os.path.realpath(root_dir)
    full = os.path.realpath(os.path.join(root, rel_path))
    if not full.startswith(root + os.sep):
        raise ValueError("Prompt path escapes prompts directory")
    return Path(full)


def _read_toml(root_dir: Path, rel_path: str) -> dict[str, Any]:
    safe_path = _contained_path(root_dir, rel_path)
    with safe_path.open("rb") as f:
        data = tomllib.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"TOML root in {safe_path} must be a table")
    return data


def _file_sig(root_dir: Path, rel_path: str) -> tuple[int, int] | None:
    try:
        safe_path = _contained_path(root_dir, rel_path)
        st = safe_path.stat()
        return (st.st_mtime_ns, st.st_size)
    except (FileNotFoundError, ValueError):
        return None


def _override_dir(settings: Settings | None) -> Path | None:
    if settings is None:
        return None
    if settings.prompts_dir:
        return Path(settings.prompts_dir)
    return Path(settings.storage_dir).parent / "prompts"


class _CachedLayerLoader:
    """缓存内置 + 可选热覆盖目录的 TOML 合并结果，文件变化时自动热更，损坏时安全回退。"""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, ...], tuple[tuple[Any, ...], Any]] = {}
        self._failed_sigs: dict[tuple[str, ...], tuple[Any, ...]] = {}

    def load(
        self,
        cache_key: tuple[str, ...],
        layers: list[tuple[Path, str, bool]],
        validator: type[BaseModel],
    ) -> Any:
        """layers: [(root_dir, rel_path, is_required), ...]，按顺序深合并并用 validator 校验。"""
        sig = tuple((str(root), rel, _file_sig(root, rel)) for root, rel, _ in layers)
        cached = self._cache.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]
        if self._failed_sigs.get(cache_key) == sig and cached is not None:
            return cached[1]

        try:
            merged: dict[str, Any] = {}
            for root, rel, required in layers:
                if required or _contained_path(root, rel).is_file():
                    merged = _deep_merge(merged, _read_toml(root, rel))
            parsed = validator.model_validate(merged)
        except Exception as exc:
            self._failed_sigs[cache_key] = sig
            logger.error("prompt_toml_reload_rejected", key="/".join(cache_key), error=str(exc))
            if cached is not None:
                return cached[1]
            # 首次加载时若热覆盖文件就坏了，退回纯内置层保底，绝不让服务不可用
            builtin_only: dict[str, Any] = {}
            for root, rel, required in layers:
                if root == BUILTIN_PROMPTS_DIR and (required or _contained_path(root, rel).is_file()):
                    builtin_only = _deep_merge(builtin_only, _read_toml(root, rel))
            parsed = validator.model_validate(builtin_only)
            self._cache[cache_key] = (sig, parsed)
            return parsed

        if cached is not None and cached[0] != sig:
            logger.info("prompt_toml_reloaded", key="/".join(cache_key))
        self._failed_sigs.pop(cache_key, None)
        self._cache[cache_key] = (sig, parsed)
        return parsed


_loader = _CachedLayerLoader()


def load_mcp_v2_prompts(settings: Settings | None = None) -> tuple[McpV2Prompts, tuple[int, int] | None]:
    """加载 /v2/mcp 提示词配置，并一并返回热覆盖文件签名供 FastMCP 判断是否需要重注册工具。"""
    ov_dir = _override_dir(settings)
    layers: list[tuple[Path, str, bool]] = [(BUILTIN_PROMPTS_DIR, "mcp_v2.toml", True)]
    ov_sig = None
    if ov_dir is not None:
        ov_sig = _file_sig(ov_dir, "mcp_v2.toml")
        layers.append((ov_dir, "mcp_v2.toml", False))
    key = ("mcp_v2", str(ov_dir or ""))
    return _loader.load(key, layers, McpV2Prompts), ov_sig


def load_mcp_legacy_prompts(settings: Settings | None = None) -> McpLegacyPrompts:
    ov_dir = _override_dir(settings)
    layers: list[tuple[Path, str, bool]] = [(BUILTIN_PROMPTS_DIR, "mcp_legacy.toml", True)]
    if ov_dir is not None:
        layers.append((ov_dir, "mcp_legacy.toml", False))
    return _loader.load(("mcp_legacy", str(ov_dir or "")), layers, McpLegacyPrompts)


def load_reference_judge_prompts(settings: Settings | None = None) -> ReferenceJudgePrompts:
    ov_dir = _override_dir(settings)
    layers: list[tuple[Path, str, bool]] = [(BUILTIN_PROMPTS_DIR, "reference_judge.toml", True)]
    if ov_dir is not None:
        layers.append((ov_dir, "reference_judge.toml", False))
    return _loader.load(("reference_judge", str(ov_dir or "")), layers, ReferenceJudgePrompts)


def load_model_prompt(
    model_id: str,
    provider: str,
    settings: Settings | None = None,
    *,
    custom_toml: Path | None = None,
) -> ModelPromptConfig:
    """按「家族基线 -> 内置单模型覆盖 -> 运行期家族覆盖 -> 运行期单模型覆盖 -> 评测指定 custom_toml」顺序加载。"""
    if not _SAFE_NAME.fullmatch(model_id):
        raise ValueError("Invalid model_id for prompt loading")
    family = PROVIDER_FAMILY.get(provider, "gemini")
    family_rel = os.path.join("models", f"{family}.toml")
    model_rel = os.path.join("models", f"{model_id}.toml")
    layers: list[tuple[Path, str, bool]] = [
        (BUILTIN_PROMPTS_DIR, family_rel, True),
        (BUILTIN_PROMPTS_DIR, model_rel, False),
    ]
    ov_dir = _override_dir(settings)
    if ov_dir is not None:
        layers.append((ov_dir, family_rel, False))
        layers.append((ov_dir, model_rel, False))
    if custom_toml is not None:
        layers.append((custom_toml.parent, custom_toml.name, True))
    key = ("model", family, model_id, str(ov_dir or ""), str(custom_toml or ""))
    return _loader.load(key, layers, ModelPromptConfig)


def clean_text(text: str) -> str:
    return _strip_block(text)
