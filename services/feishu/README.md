# feishu

飞书云文档（新版 `docx`）、知识库（`wiki`）与多维表格（`bitable`）MCP 服务。产品不直接持有飞书自建应用密钥，统一经网关 `/feishu/mcp` 给模型提供 4 个工具，同时在 `/feishu/v1/oauth/token` 提供内部 OAuth v3 换票与续期接口。

## 双模身份与数据边界

1. **模式 A（默认：企业自建应用身份 `tenant_access_token`）**
   - 请求头不带 `X-Feishu-User-Token` 时使用。服务自动换取并在内存缓存 `tenant_access_token`（有效期 2 小时，提前 5 分钟单飞刷新；遇到令牌失效错误码自动强制刷新并重试一次）。
   - **数据隔离边界**：模式 A 下所有调用方共用同一个应用身份。应用被授权过的文档、知识空间、多维表格对所有获准访问 `feishu` 的产品可见；写出的文档统一落在共享导出文件夹内。**只给应用授权允许对所有调用方公开的空间与文件夹**，敏感个人文档走模式 B。
2. **模式 B（用户身份透传 `X-Feishu-User-Token`）**
   - 业务产品后端将当前已登录用户的飞书 `user_access_token`（OAuth v3 签发的 `eyJ...` 令牌，长度一般 1~2KB，网关按 4KB+ 放行）放入 `X-Feishu-User-Token`，网关校验产品白名单与令牌字符集后仅对 `feishu-service` 透传。
   - 每次调用严格以该用户自己的飞书权限访问资源；令牌过期或缺少 scope 时直接返回 `user_token_expired` / `user_scope_missing`，**绝不静默回落到模式 A**。

## 飞书开放平台配置要点

1. **创建企业自建应用**，记录 `App ID` 与 `App Secret`，在「添加应用能力」中开启 **「机器人」**（无需配回调地址），发布版本。
2. **最小权限集**：
   - 应用身份（模式 A 必选）：`docs:document.content:read`、`docx:document`、`docx:document.block:convert`、`wiki:wiki:readonly`、`bitable:app:readonly`。
   - 用户身份（模式 B 按需）：上述 5 项 + `search:docs:read`（不要用范围过大的 `drive:drive:readonly`）+ `offline_access`（换取 `refresh_token` 必选）。同时把要授权的账号加入应用「可用范围」（否则换票报 `20010`），确认安全设置中「刷新 `user_access_token`」开关开启。
3. **模式 A 资源授权方式**：
   - **单篇文档 / 多维表格**：右上角「… → 添加文档应用」（或分享添加协作者）加入该应用。
   - **云盘文件夹（含导出落点文件夹 `FEISHU_DEFAULT_FOLDER_TOKEN`）**：飞书个人云盘文件夹不能直接搜应用加协作者。需新建一个飞书群并把应用群机器人拉进群，再将该文件夹**分享给这个群**，权限设为「可编辑」。模式 A 下 `FEISHU_DEFAULT_FOLDER_TOKEN` 必填，未配置时 `create_feishu_doc` 直接返回 `folder_not_configured`（不调上游、不占配额）。
   - **知识空间**：知识空间设置 → 成员设置中添加应用（或上述群）。

## MCP 工具（`/mcp`，无状态 JSON 响应）

开启 `stateless_http=True, json_response=True`。只要本次请求未向飞书发出过任何 HTTP 请求（如本地参数校验失败、模式 A 未配文件夹、模式 A 调搜索工具），ASGI 中间件自动追加 `x-upstream-calls: 0`，网关记为 `rejected` 不扣每日限额。

- **`read_feishu_doc`**：输入 `/docx/<token>`、`/wiki/<token>` 链接或裸 Token（只用正则提 Token，固定请求 `FEISHU_BASE_URL`，防 SSRF），支持 `offset` / `max_chars`（默认 12000，上限 30000）分段读取官方导出的 Markdown。若知识库节点底层为多维表格，结构化引导模型改调 `read_feishu_bitable`。
- **`create_feishu_doc`**：先调 `blocks/convert` 将 Markdown 转块，自动剥离表格只读 `merge_info`、将 `image` 块（`block_type=27`）原地替换为普通文本块 `[图片已略过]`（保留 `block_id`，防父容器悬空引用或空单元格 400，附 `warnings: ["images_dropped"]`），按顶层子树边界（单批 `<= 1000` 块）分批串行写入 `descendant`。中途超时或限频耗尽时返回 `partial_write` 及已建文档链接。
- **`read_feishu_bitable`**：支持 `/base/<app_token>?table=tbl...`、`/wiki/<node_token>` 或裸 `app_token`。多子表未指定 `table_id` 时先返回子表清单；拉取字段后在本地预校验 `filter` 列类型与算子兼容性（驼峰算子映射、`YYYY-MM-DD -> ["ExactDate", "<ms>"]` 转换、拦截公式/查找引用等不可筛列），并将深层嵌套单元格拍平为扁平 JSON。
- **`search_feishu_docs`**：仅模式 B 可用，并发检索云空间（`suite/docs-api/search/object`）与知识库节点（`wiki/v1/nodes/search`）并按底层文档去重合并；模式 A 下返回 `user_token_required` 且不扣配额。

## 模式 B 内部换票接口（`POST /v1/oauth/token`）

经网关 `/feishu/v1/oauth/token` 供已授权业务产品后端调用，使 `FEISHU_APP_SECRET` 不离开本服务：
- 上游统一调用飞书 OAuth v3 端点 `POST https://accounts.feishu.cn/oauth/v3/token`（表单提交 `client_id` 与 `client_secret`）。
- `grant_type="authorization_code"`：原样透传调用方的 `code`、`code_verifier`、`redirect_uri`，换票成功后自动调一次 `authen/v1/user_info` 附带 `open_id` 返回。
- `grant_type="refresh_token"`：消费单次有效的 `refresh_token` 返回新 `access_token` 与新 `refresh_token`（业务侧需加锁并在同一事务内覆盖旧 `refresh_token`）。

## 运行与测试

```bash
cp .env.example .env
uv sync --frozen && uv run python -m app.main
uv run pytest -q && uv run ruff check . && uv run ruff format --check .
```
