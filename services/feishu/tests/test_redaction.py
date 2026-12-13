from __future__ import annotations

import logging

import fastmcp
from fastmcp.utilities.logging import temporary_log_level

from app.redaction import configure_logging, redact_text, uvicorn_log_config


def test_redact_text_covers_headers_json_fields_jwts_and_app_secret():
    app_secret = "sec_MyUltraSecretAppKey9988"
    jwt_access = "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9." + ("a" * 1200) + ".signaturePart123"
    jwt_refresh = "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9." + ("b" * 1200) + ".refreshSigPart456"
    tenant_tok = "t-caecc734c2e3328a62489fe0648c4b98779515d3"
    oauth_code = "a61hb967bd094dge949h79bbexd16dfe"
    verifier = "TxYmzM4PHLBlqm5NtnCmwxMH8mFlRWl_ipie3O0aVzo"

    sample = (
        f"secret={app_secret} "
        f"Authorization: Bearer {jwt_access} "
        f"X-Feishu-User-Token: {jwt_access} "
        f'{{"access_token": "{jwt_access}", "refresh_token": "{jwt_refresh}", '
        f'"tenant_access_token": "{tenant_tok}", "code": "{oauth_code}", '
        f'"code_verifier": "{verifier}", "client_secret": "other_sec_123", "code": 20010}} '
        f"https://example.com/cb?code={oauth_code}&feishu_code=20010"
    )
    cleaned = redact_text(sample, secrets=(app_secret,))
    for sensitive in (app_secret, jwt_access, jwt_refresh, tenant_tok, oauth_code, verifier, "other_sec_123"):
        assert sensitive not in cleaned
    # 纯数字错误码仍保留可读性，方便线上排查
    assert "20010" in cleaned


def test_logging_redaction_covers_root_uvicorn_and_fastmcp_even_after_temporary_log_level(capsys):
    app_secret = "sec_LiveSecretForLoggerTest"
    jwt_token = "eyJhbGciOiJFUzI1NiJ9.payload1234567890.signature1234567890"

    configure_logging((app_secret,))
    logging.config.dictConfig(uvicorn_log_config((app_secret,)))

    # 即使外部调用 temporary_log_level("DEBUG")，fastmcp.settings.log_enabled=False 也能阻止它重挂 RichHandler
    assert fastmcp.settings.log_enabled is False
    with temporary_log_level("DEBUG"):
        assert logging.getLogger("fastmcp").handlers == []
        assert logging.getLogger("fastmcp").propagate is True

    for logger_name in ("feishu", "fastmcp.server.server", "uvicorn.error", "uvicorn.access", "httpx"):
        log = logging.getLogger(logger_name)
        try:
            raise RuntimeError(f"boom secret={app_secret} X-Feishu-User-Token: {jwt_token}")
        except RuntimeError:
            log.exception("failed on %s with Authorization: Bearer %s", logger_name, jwt_token)

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert app_secret not in combined
    assert jwt_token not in combined
    assert "<redacted>" in combined
