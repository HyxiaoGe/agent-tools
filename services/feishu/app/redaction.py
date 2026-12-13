"""全链路日志脱敏：覆盖根 logger、uvicorn 独立 handler 与 fastmcp。

飞书 OAuth v3 的 `user_access_token` / `refresh_token` 为 `eyJ...` 结构的长令牌（1~2KB，非 `u-` 前缀），
因此脱敏以请求头名和字段名匹配为主，同时叠加 `Bearer`、JWT 与 `t-`/`u-`/`ur-` 令牌特征及 `APP_SECRET` 原文兜底。
"""

from __future__ import annotations

import logging
import re
from typing import Any

import fastmcp

HTTP_CLIENT_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2")
MCP_LOGGERS = ("mcp.server.streamable_http", "mcp.server.streamable_http_manager")

_SENSITIVE_FIELD_NAMES = (
    r"client_secret|app_secret|feishu_app_secret|access_token|refresh_token|"
    r"tenant_access_token|user_access_token|x-feishu-user-token|x_feishu_user_token|"
    r"code_verifier|authorization"
)

# JSON / Python dict 字符串字段："access_token": "..." 或 'access_token': '...'
_JSON_KV_RE = re.compile(
    rf"""(?i)(["'](?:{_SENSITIVE_FIELD_NAMES}|code)["']\s*:\s*["'])([^"']*)(["'])""",
)
# HTTP 头行或日志键值：Authorization: Bearer xxx / X-Feishu-User-Token: xxx / client_secret=xxx
_HEADER_OR_FORM_RE = re.compile(
    rf"""(?i)\b({_SENSITIVE_FIELD_NAMES})(\s*[:=]\s*)(?:bearer\s+)?([^\s,&"'<>}}\]]+)""",
)
# URL 查询或表单里的 code=xxx（排除纯数字错误码，如 code=20010 保留可读性，授权码均为字母数字长串）
_CODE_PARAM_RE = re.compile(r"""(?i)(?<![A-Za-z0-9_])(code=)(?![0-9]{1,6}\b)([^&\s"'<>]+)""")
# 裸 Bearer 令牌、三段式 JWT（eyJ...）以及飞书 t-/u-/ur- 前缀令牌兜底
_BEARER_RE = re.compile(r"""(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}""")
_JWT_RE = re.compile(r"""\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b""")
_FEISHU_PREFIX_TOKEN_RE = re.compile(r"""\b(?:t|u|ur)-[A-Za-z0-9._-]{12,}\b""")


def redact_text(text: str, secrets: tuple[str, ...] = ()) -> str:
    """将文本中的密钥原文、敏感请求头、OAuth 字段与令牌统一替换为 `<redacted>`。"""
    if not text:
        return text
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    text = _JSON_KV_RE.sub(r"\1<redacted>\3", text)
    text = _HEADER_OR_FORM_RE.sub(r"\1\2<redacted>", text)
    text = _CODE_PARAM_RE.sub(r"\1<redacted>", text)
    text = _BEARER_RE.sub(r"\1<redacted>", text)
    text = _JWT_RE.sub("<redacted>", text)
    text = _FEISHU_PREFIX_TOKEN_RE.sub("<redacted>", text)
    return text


class RedactSecrets(logging.Filter):
    """挂载在所有日志 handler 上，清洗日志正文、格式化参数与异常堆栈。"""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def clean(self, text: str) -> str:
        return redact_text(text, self._secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.clean(record.getMessage())
        record.args = None
        if record.exc_info:
            record.exc_text = self.clean(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.clean(record.exc_text)
        if record.stack_info:
            record.stack_info = self.clean(record.stack_info)
        return True


class RedactingFormatter(logging.Formatter):
    def __init__(
        self,
        secrets: tuple[str, ...] = (),
        fmt: str = "%(levelname)s %(name)s %(message)s",
    ) -> None:
        super().__init__(fmt)
        self._redact = RedactSecrets(secrets)

    def format(self, record: logging.LogRecord) -> str:
        return self._redact.clean(super().format(record))


def uvicorn_log_config(secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    """覆盖 uvicorn 默认 dictConfig，确保 uvicorn.error / uvicorn.access 独立 handler 同样经过脱敏。"""
    clean_secrets = tuple(s for s in secrets if s)
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"redacting": {"()": RedactingFormatter, "secrets": clean_secrets}},
        "filters": {"redact_secrets": {"()": RedactSecrets, "secrets": clean_secrets}},
        "handlers": {
            "default": {
                "class": "logging.StreamHandler",
                "formatter": "redacting",
                "filters": ["redact_secrets"],
                "stream": "ext://sys.stderr",
            }
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {"handlers": ["default"], "level": "WARNING", "propagate": False},
        },
    }


def configure_logging(secrets: tuple[str, ...] = ()) -> None:
    clean_secrets = tuple(s for s in secrets if s)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    for name in (*HTTP_CLIENT_LOGGERS, *MCP_LOGGERS):
        logging.getLogger(name).setLevel(logging.WARNING)

    # 锁定 fastmcp 自带日志开关并清空独立 RichHandler，统一冒泡到根 logger 脱敏。
    fastmcp.settings.log_enabled = False
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.handlers.clear()
    fastmcp_logger.propagate = True
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and name.startswith("fastmcp."):
            obj.handlers.clear()
            obj.propagate = True

    formatter = RedactingFormatter(clean_secrets)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
        handler.filters = [f for f in handler.filters if not isinstance(f, RedactSecrets)]
        handler.addFilter(RedactSecrets(clean_secrets))
