# feishu

飞书云文档、知识库与多维表格 MCP 服务，架构与配置见 [README](README.md)。

- **防 SSRF 铁律**：严禁向调用方或模型传入的 URL 发起任何网络请求。所有分享链接只由 `app/convert.py` 用正则提取路径类型与字母数字 Token，出站请求只允许发往 `Settings.feishu_base_url` 与 `Settings.feishu_oauth_token_url`。
- **双模隔离铁律**：请求头带了 `X-Feishu-User-Token` 时必须全程使用该用户令牌；若令牌格式非法、过期或缺少 scope，直接返回对应错误（`invalid_user_token` / `user_token_expired` / `user_scope_missing`），**严禁回落到 `tenant_access_token`**。
- **配额免扣铁律**：`FastMCP.http_app` 必须保持 `json_response=True`，所有实际出站 HTTP 调用统一走 `FeishuClient._raw_send`（触发 `mark_upstream_called()`），确保未调上游的本地拦截响应必带 `x-upstream-calls: 0`。
- **日志脱敏铁律**：飞书 OAuth v3 用户令牌与 `refresh_token` 是 `eyJ...` 长串而非 `u-` 前缀。`app/redaction.py` 按字段名、请求头名及 JWT / `Bearer` / `t-` 特征全量脱敏，且锁定 `fastmcp.settings.log_enabled = False` 并接管 `uvicorn` 的 `log_config`。严禁打印文档正文、查询词或任何令牌原文。
- **离线测试**：`tests/` 使用 `httpx.MockTransport` 离线验证各接口契约、分批边界、`partial_write`、列类型预校验、换票与日志脱敏，不请求真实飞书接口。
