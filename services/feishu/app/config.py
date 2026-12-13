"""飞书 MCP 服务配置。

出站网络请求只发往这里配置的 `feishu_base_url`（开放平台 OpenAPI）与 `feishu_oauth_token_url`（OAuth v3 换票），
绝不访问调用方传入的 URL 域名。未配置凭证时容器照常启动，由 `/health` 报告 `configured: false`。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_FOLDER_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,64}$")
# 飞书通用裸域名不能稳定打开租户私有云文档，要求配置为具体租户域名（如 https://xxx.feishu.cn）。
_DISALLOWED_GENERIC_DOC_HOSTS = frozenset({"feishu.cn", "www.feishu.cn", "larksuite.com", "www.larksuite.com"})


def _normalize_base_url(raw: str, *, field_name: str, disallow_generic_doc_host: bool = False) -> str:
    value = raw.strip().rstrip("/")
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in {"https", "http"} or not parts.netloc or parts.username or parts.password:
        raise ValueError(f"{field_name} must be a valid HTTP(S) URL without credentials")
    if parts.query or parts.fragment:
        raise ValueError(f"{field_name} must not contain query or fragment")
    host = (parts.hostname or "").lower()
    if disallow_generic_doc_host and host in _DISALLOWED_GENERIC_DOC_HOSTS:
        raise ValueError(f"{field_name} must use a tenant subdomain such as https://your-team.feishu.cn")
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    port: int = Field(default=8096, ge=1, le=65535)
    feishu_app_id: str = ""
    feishu_app_secret: SecretStr = SecretStr("")
    feishu_base_url: str = "https://open.feishu.cn"
    feishu_oauth_token_url: str = "https://accounts.feishu.cn/oauth/v3/token"
    # 模式 A 导出云文档的目标共享文件夹 Token；未配置时模式 A 拒绝创建，避免建出无人能打开的孤儿文档。
    feishu_default_folder_token: str = ""
    # 租户文档域名，例如 https://xxx.feishu.cn，用于拼接返回给用户或模型的文档链接。
    feishu_doc_base_url: str = ""

    upstream_timeout_seconds: float = Field(default=15.0, ge=1.0, le=120.0)
    # 网关对 feishu 默认超时 45s；长文档多批写入控制在此预算内，超时按 partial_write 结构化返回。
    write_total_timeout_seconds: float = Field(default=40.0, ge=2.0, le=120.0)
    # 单文档编辑官方限频 3 次/秒，多批连续写入时默认留 0.35s 间隔降低撞限概率。
    write_batch_interval_seconds: float = Field(default=0.35, ge=0.0, le=5.0)

    @field_validator("feishu_base_url")
    @classmethod
    def _check_base_url(cls, v: str) -> str:
        normalized = _normalize_base_url(v, field_name="FEISHU_BASE_URL")
        if not normalized:
            raise ValueError("FEISHU_BASE_URL must not be empty")
        return normalized

    @field_validator("feishu_oauth_token_url")
    @classmethod
    def _check_oauth_url(cls, v: str) -> str:
        normalized = _normalize_base_url(v, field_name="FEISHU_OAUTH_TOKEN_URL")
        if not normalized:
            raise ValueError("FEISHU_OAUTH_TOKEN_URL must not be empty")
        return normalized

    @field_validator("feishu_doc_base_url")
    @classmethod
    def _check_doc_base_url(cls, v: str) -> str:
        if not v.strip():
            return ""
        parts = urlsplit(v.strip().rstrip("/"))
        if parts.path not in {"", "/"}:
            raise ValueError("FEISHU_DOC_BASE_URL must be a tenant origin without path, e.g. https://xxx.feishu.cn")
        return _normalize_base_url(v, field_name="FEISHU_DOC_BASE_URL", disallow_generic_doc_host=True)

    @field_validator("feishu_default_folder_token")
    @classmethod
    def _check_folder_token(cls, v: str) -> str:
        cleaned = v.strip()
        if cleaned and not _FOLDER_TOKEN_PATTERN.fullmatch(cleaned):
            raise ValueError("FEISHU_DEFAULT_FOLDER_TOKEN has an invalid format")
        return cleaned

    @property
    def app_credentials_configured(self) -> bool:
        return bool(self.feishu_app_id.strip() and self.feishu_app_secret.get_secret_value().strip())

    @property
    def default_folder_configured(self) -> bool:
        return bool(self.feishu_default_folder_token)

    @property
    def doc_base_configured(self) -> bool:
        return bool(self.feishu_doc_base_url)

    @property
    def configured(self) -> bool:
        return self.app_credentials_configured and self.doc_base_configured
