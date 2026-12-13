"""飞书 MCP 工具层：read_feishu_doc、create_feishu_doc、read_feishu_bitable、search_feishu_docs。

工具说明使用英文供模型阅读；业务失败统一返回 `isError=False` 与 `structuredContent={"ok": False, "error": {...}}`，
与 `services/maps` 保持一致。未触发上游飞书 HTTP 请求时，外层 ASGI 中间件会自动附加 `x-upstream-calls: 0`。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from fastmcp.tools import ToolResult
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from app.client import FeishuClient, FeishuError
from app.convert import (
    build_bitable_filter,
    build_doc_url,
    flatten_bitable_records,
    normalize_wiki_obj_type,
    parse_bitable_input,
    parse_doc_input,
    parse_folder_token,
    prepare_docx_batches,
    summarize_bitable_fields,
)

logger = logging.getLogger("feishu")

USER_TOKEN_HEADER = "x-feishu-user-token"
# 飞书 OAuth v3 用户令牌一般 1~2KB，官方建议预留 4KB，这里允许最大 8KB 的无空白可见令牌字符。
_USER_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{8,8192}$")
_PAGE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,512}$")

READ_DOC_TOOL = "read_feishu_doc"
CREATE_DOC_TOOL = "create_feishu_doc"
READ_BITABLE_TOOL = "read_feishu_bitable"
SEARCH_DOCS_TOOL = "search_feishu_docs"

READ_DOC_DESCRIPTION = """Read a Feishu modern cloud document (docx) or wiki-hosted docx page as clean Markdown.

Arguments:
- doc: required. A Feishu document URL (supporting /docx/<token> or /wiki/<token>) or a bare docx document_id token.
- offset: optional character offset for paginated reading of long documents (default 0).
- max_chars: optional maximum characters to return per call (default 12000, max 30000).

Behavior and result:
- If a /wiki/<token> URL points to a Feishu Bitable instead of a document, the tool returns ok=false with error.code="use_bitable_tool" and app_token so you can call read_feishu_bitable directly.
- Legacy doc, sheet, slides, mindnote, and raw file nodes are not supported and return error.code="unsupported_doc_type".
- Returns JSON with title, document_id, content, offset, total_chars, truncated, and next_offset (when truncated is true). Pass offset=next_offset to read subsequent sections.
- Refer only to text actually returned in content; do not guess unread sections when truncated is true."""

CREATE_DOC_DESCRIPTION = """Create a new Feishu cloud document (docx) from Markdown content (headings, lists, code blocks, quotes, tables).

Arguments:
- title: required document title (1 to 200 characters).
- markdown: required Markdown body (up to 100000 characters).
- folder_token: optional target Feishu Drive folder token (or /drive/folder/<token> URL). When omitted, app-identity mode writes into the server's configured shared export folder, and user-identity mode writes into the user's personal Drive root.

Behavior and result:
- Images in Markdown are not uploaded in v1; image blocks are replaced in-place with "[图片已略过]" text placeholders and reported via warnings=["images_dropped"].
- Large documents are written sequentially in top-level block batches of up to 1000 blocks. If a single top-level block (such as an oversized table) exceeds 1000 blocks, error.code="content_too_large" is returned without creating an empty document.
- If writing is interrupted mid-way after the document is created, error.code="partial_write" is returned along with document_id, url, written_blocks, and total_blocks.
- Returns JSON with document_id, title, url, written_blocks, and optional warnings."""

READ_BITABLE_DESCRIPTION = """Inspect table/field schema and query flattened records from a Feishu Bitable (multi-dimensional table), including Bitables embedded in a Feishu Wiki.

Arguments:
- bitable: required. A Feishu /base/<app_token> URL (optionally containing ?table=tbl...&view=vew...), a /wiki/<node_token> URL pointing to a Bitable, or a bare app_token.
- table_id: optional table ID (tbl...). Extracted automatically when present in the URL query. When omitted and multiple tables exist in the Bitable, the tool returns mode="table_list" with all available tables so you can pick a table_id.
- view_id: optional view ID (vew...) applied when filter is omitted. When filter is also provided, Feishu ignores view_id and the response includes view_ignored=true.
- filter: optional list of structured filter conditions [{field, operator, value}], combined with AND.
  - Allowed operators: "contains" (default), "is", "is_not", "is_empty", "is_not_empty".
  - Pre-validated against actual column types: Formula and Lookup columns cannot be filtered; Checkbox only supports "is" ("true"/"false"); Attachment only supports "is_empty"/"is_not_empty"; Date/CreatedTime/ModifiedTime only support "is" (pass "YYYY-MM-DD" or Today/Yesterday/CurrentWeek/CurrentMonth), "is_empty", or "is_not_empty"; Number only supports "is", "is_not", "is_empty", or "is_not_empty"; Person/CreatedUser/ModifiedUser require a Feishu OpenID ("ou_..."); GroupChat requires a chat ID ("oc_...").
- limit: optional page size (default 50, max 200).
- page_token: optional pagination cursor from a previous response's next_page_token.

Returns JSON with app_token, table_id, fields (schema summary with select options), records (flattened cell values), total, has_more, and next_page_token."""

SEARCH_DOCS_DESCRIPTION = """Search Feishu cloud documents, Bitables, and Wiki nodes visible to the authorized user.

Arguments:
- query: required search keyword (1 to 200 characters).
- count: optional maximum number of merged results to return (default 10, max 20).

Behavior:
- Works only when user authorization is active (Mode B). In app-identity mode (Mode A), returns error.code="user_token_required" without consuming quota; ask the user to share the Feishu document, wiki, or Bitable link directly."""


class BitableFilterCondition(BaseModel):
    field: str = Field(description="Exact column name in the Bitable table.", min_length=1, max_length=200)
    operator: Literal["contains", "is", "is_not", "is_empty", "is_not_empty"] = Field(
        default="contains",
        description="Comparison operator: contains, is, is_not, is_empty, or is_not_empty.",
    )
    value: str | int | float | bool | None = Field(
        default=None,
        description="Target value (omit or null for is_empty / is_not_empty; YYYY-MM-DD for date 'is'; true/false for checkbox).",
    )


def _extract_user_token() -> str | None:
    raw = get_http_headers().get(USER_TOKEN_HEADER)
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _USER_TOKEN_RE.fullmatch(cleaned):
        raise FeishuError(
            "invalid_user_token",
            "Malformed X-Feishu-User-Token header.",
            retryable=False,
            status_code=401,
        )
    return cleaned


def _success(payload: dict[str, Any]) -> ToolResult:
    model_view = {k: v for k, v in payload.items() if k != "ok"}
    text = json.dumps(model_view, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(content=text, structured_content=payload)


def _failure(error: FeishuError) -> ToolResult:
    structured = error.to_tool_error()
    text = json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(content=text, structured_content=structured)


def _remaining_timeout(deadline: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise FeishuError("timeout", "Document write exceeded the time budget.", retryable=True, status_code=504)
    return rem


class FeishuService:
    """编排 4 个飞书 MCP 工具的业务逻辑。"""

    def __init__(self, client: FeishuClient) -> None:
        self._client = client

    @property
    def client(self) -> FeishuClient:
        return self._client

    def _ensure_mode_a_credentials_if_needed(self, user_token: str | None) -> None:
        if user_token is None and not self._client.settings.app_credentials_configured:
            raise FeishuError(
                "service_not_configured",
                "Feishu app credentials are not configured on the server.",
                retryable=False,
                status_code=503,
            )

    async def read_doc(
        self,
        *,
        doc: str,
        offset: int = 0,
        max_chars: int = 12000,
        user_token: str | None = None,
    ) -> dict[str, Any]:
        if offset < 0:
            raise FeishuError("invalid_arguments", "offset must be >= 0.")
        if max_chars < 1 or max_chars > 30000:
            raise FeishuError("invalid_arguments", "max_chars must be between 1 and 30000.")

        ref = parse_doc_input(doc)
        self._ensure_mode_a_credentials_if_needed(user_token)

        wiki_title = ""
        document_id = ref.token
        if ref.kind == "wiki":
            node = await self._client.get_wiki_node(ref.token, user_token=user_token)
            obj_type = normalize_wiki_obj_type(node.get("obj_type"))
            obj_token = str(node.get("obj_token") or "").strip()
            wiki_title = str(node.get("title") or "").strip()
            if obj_type == "bitable":
                raise FeishuError(
                    "use_bitable_tool",
                    f"This wiki node is a Feishu Bitable (app_token={obj_token}); call read_feishu_bitable with bitable='{obj_token}'.",
                    extra={"obj_type": "bitable", "app_token": obj_token},
                )
            if obj_type != "docx" or not obj_token:
                raise FeishuError(
                    "unsupported_doc_type",
                    f"Wiki node underlying type is '{obj_type}'; read_feishu_doc only supports modern 'docx' documents.",
                    extra={"obj_type": obj_type, "obj_token": obj_token},
                )
            document_id = obj_token

        meta, markdown = await asyncio.gather(
            self._client.get_docx_metadata(document_id, user_token=user_token),
            self._client.get_docx_markdown(document_id, user_token=user_token),
        )
        title = str(meta.get("title") or wiki_title or "").strip()
        total_chars = len(markdown)
        chunk = markdown[offset : offset + max_chars]
        next_end = offset + len(chunk)
        truncated = next_end < total_chars

        result: dict[str, Any] = {
            "ok": True,
            "document_id": document_id,
            "title": title,
            "content": chunk,
            "offset": offset,
            "total_chars": total_chars,
            "truncated": truncated,
        }
        if truncated:
            result["next_offset"] = next_end
        if self._client.settings.doc_base_configured:
            result["url"] = build_doc_url(self._client.settings.feishu_doc_base_url, "docx", document_id)
        return result

    async def create_doc(
        self,
        *,
        title: str,
        markdown: str,
        folder_token: str | None = None,
        user_token: str | None = None,
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title or len(clean_title) > 200:
            raise FeishuError("invalid_arguments", "title must be between 1 and 200 non-whitespace characters.")
        if not markdown or not markdown.strip():
            raise FeishuError("invalid_arguments", "markdown body must not be empty.")
        if len(markdown) > 100_000:
            raise FeishuError("invalid_arguments", "markdown exceeds the 100,000-character limit.")

        settings = self._client.settings
        if not settings.doc_base_configured:
            raise FeishuError(
                "service_not_configured",
                "FEISHU_DOC_BASE_URL is not configured on the server.",
                retryable=False,
                status_code=503,
            )

        explicit_folder = parse_folder_token(folder_token)
        if user_token is None:
            self._ensure_mode_a_credentials_if_needed(None)
            target_folder = explicit_folder or (settings.feishu_default_folder_token or None)
            if not target_folder:
                raise FeishuError(
                    "folder_not_configured",
                    "Mode A document creation requires FEISHU_DEFAULT_FOLDER_TOKEN on the server or an explicit shared folder_token.",
                    retryable=False,
                )
        else:
            target_folder = explicit_folder

        deadline = time.monotonic() + settings.write_total_timeout_seconds

        # 先转换并校验块树大小：若单棵顶层子树超过 1000 块（如超大表格），在建空文档前直接拒绝，不留空壳孤儿文档。
        first_ids, raw_blocks = await self._client.convert_markdown_to_blocks(
            markdown,
            user_token=user_token,
            timeout=min(settings.upstream_timeout_seconds, _remaining_timeout(deadline)),
        )
        batches, total_blocks, warnings = prepare_docx_batches(first_ids, raw_blocks)

        doc = await self._client.create_docx_document(
            clean_title,
            folder_token=target_folder,
            user_token=user_token,
            timeout=min(settings.upstream_timeout_seconds, _remaining_timeout(deadline)),
        )
        document_id = str(doc["document_id"])
        doc_url = build_doc_url(settings.feishu_doc_base_url, "docx", document_id)

        written_blocks = 0
        try:
            for idx, batch in enumerate(batches):
                if idx > 0 and settings.write_batch_interval_seconds > 0:
                    rem = _remaining_timeout(deadline)
                    if rem <= settings.write_batch_interval_seconds:
                        raise FeishuError(
                            "timeout", "Document write exceeded the time budget.", retryable=True, status_code=504
                        )
                    await asyncio.sleep(settings.write_batch_interval_seconds)

                await self._write_batch_with_backoff(
                    document_id,
                    children_id=batch.children_id,
                    descendants=batch.descendants,
                    user_token=user_token,
                    deadline=deadline,
                )
                written_blocks += len(batch.descendants)
        except FeishuError as err:
            raise FeishuError(
                "partial_write",
                f"Document was created ({written_blocks}/{total_blocks} blocks written) before writing stopped due to {err.code}.",
                retryable=False,
                status_code=err.status_code,
                extra={
                    "document_id": document_id,
                    "url": doc_url,
                    "written_blocks": written_blocks,
                    "total_blocks": total_blocks,
                    "cause": err.code,
                },
            ) from err

        result: dict[str, Any] = {
            "ok": True,
            "document_id": document_id,
            "title": clean_title,
            "url": doc_url,
            "written_blocks": written_blocks,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    async def _write_batch_with_backoff(
        self,
        document_id: str,
        *,
        children_id: list[str],
        descendants: list[dict[str, Any]],
        user_token: str | None,
        deadline: float,
    ) -> None:
        max_attempts = 3
        for attempt in range(max_attempts):
            req_timeout = min(self._client.settings.upstream_timeout_seconds, _remaining_timeout(deadline))
            try:
                await self._client.write_docx_descendants(
                    document_id,
                    children_id=children_id,
                    descendants=descendants,
                    user_token=user_token,
                    timeout=req_timeout,
                )
                return
            except FeishuError as err:
                if err.code != "rate_limited" or attempt + 1 >= max_attempts:
                    raise
                backoff = 0.5 * (2**attempt)
                rem = _remaining_timeout(deadline)
                if rem <= backoff:
                    raise
                await asyncio.sleep(backoff)

    async def read_bitable(
        self,
        *,
        bitable: str,
        table_id: str | None = None,
        view_id: str | None = None,
        filter_items: list[dict[str, Any]] | None = None,
        limit: int = 50,
        page_token: str | None = None,
        user_token: str | None = None,
    ) -> dict[str, Any]:
        if limit < 1 or limit > 200:
            raise FeishuError("invalid_arguments", "limit must be between 1 and 200.")
        clean_page_token: str | None = None
        if page_token is not None and page_token.strip():
            clean_page_token = page_token.strip()
            if not _PAGE_TOKEN_RE.fullmatch(clean_page_token):
                raise FeishuError("invalid_arguments", "page_token has an invalid format.")

        ref = parse_bitable_input(bitable, table_id=table_id, view_id=view_id)
        self._ensure_mode_a_credentials_if_needed(user_token)

        app_token = ref.token
        if ref.kind == "wiki":
            node = await self._client.get_wiki_node(ref.token, user_token=user_token)
            obj_type = normalize_wiki_obj_type(node.get("obj_type"))
            obj_token = str(node.get("obj_token") or "").strip()
            if obj_type == "docx":
                raise FeishuError(
                    "use_doc_tool",
                    f"This wiki node is a Feishu docx document (document_id={obj_token}); call read_feishu_doc instead.",
                    extra={"obj_type": "docx", "document_id": obj_token},
                )
            if obj_type != "bitable" or not obj_token:
                raise FeishuError(
                    "unsupported_doc_type",
                    f"Wiki node underlying type is '{obj_type}', not 'bitable'.",
                    extra={"obj_type": obj_type, "obj_token": obj_token},
                )
            app_token = obj_token

        resolved_table_id = ref.table_id
        if resolved_table_id is None:
            tables = await self._client.list_bitable_tables(app_token, user_token=user_token)
            if not tables:
                raise FeishuError("not_found", "No tables were found in this Bitable.", status_code=404)
            if len(tables) > 1:
                return {
                    "ok": True,
                    "mode": "table_list",
                    "app_token": app_token,
                    "tables": [
                        {
                            "table_id": str(t.get("table_id") or ""),
                            "name": str(t.get("name") or ""),
                        }
                        for t in tables
                        if t.get("table_id")
                    ],
                    "message": "This Bitable contains multiple tables; call read_feishu_bitable again with one of the returned table_id values.",
                }
            resolved_table_id = str(tables[0].get("table_id") or "")
            if not resolved_table_id:
                raise FeishuError("not_found", "Bitable table_id was empty.", status_code=404)

        raw_fields = await self._client.list_bitable_fields(app_token, resolved_table_id, user_token=user_token)
        filter_payload = build_bitable_filter(filter_items or [], raw_fields)
        search_data = await self._client.search_bitable_records(
            app_token,
            resolved_table_id,
            limit=limit,
            page_token=clean_page_token,
            view_id=ref.view_id,
            filter_payload=filter_payload,
            user_token=user_token,
        )

        raw_items = search_data.get("items")
        record_list = [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []
        records = flatten_bitable_records(record_list, raw_fields)
        has_more = bool(search_data.get("has_more"))

        result: dict[str, Any] = {
            "ok": True,
            "app_token": app_token,
            "table_id": resolved_table_id,
            "fields": summarize_bitable_fields(raw_fields),
            "records": records,
            "has_more": has_more,
        }
        if isinstance(search_data.get("total"), int):
            result["total"] = search_data["total"]
        if ref.view_id and filter_payload:
            result["view_ignored"] = True
        if has_more and search_data.get("page_token"):
            result["next_page_token"] = str(search_data["page_token"])
        return result

    async def search_docs(
        self,
        *,
        query: str,
        count: int = 10,
        user_token: str | None = None,
    ) -> dict[str, Any]:
        clean_query = (query or "").strip()
        if not clean_query or len(clean_query) > 200:
            raise FeishuError("invalid_arguments", "query must be between 1 and 200 non-whitespace characters.")
        if count < 1 or count > 20:
            raise FeishuError("invalid_arguments", "count must be between 1 and 20.")

        if user_token is None:
            raise FeishuError(
                "user_token_required",
                "Searching Feishu documents and wikis requires user authorization (Mode B). In app-identity mode, ask the user to provide the Feishu document, wiki, or Bitable link directly.",
                retryable=False,
            )

        drive_res, wiki_res = await asyncio.gather(
            self._client.search_drive_objects(clean_query, count=count, user_token=user_token),
            self._client.search_wiki_nodes(clean_query, count=count, user_token=user_token),
            return_exceptions=True,
        )

        limitations: list[str] = []
        drive_items: list[dict[str, Any]] = []
        wiki_items: list[dict[str, Any]] = []

        # 取消等非 Exception 异常原样上抛；用户令牌失效立即报错；两路全败时报错；
        # 单路非令牌失效错误（缺可选 scope、单路限频/超时/无权限）在另一路成功时降级返回并记入 limitations。
        for outcome in (drive_res, wiki_res):
            if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
                raise outcome
            if isinstance(outcome, FeishuError) and outcome.code in {"user_token_expired", "invalid_user_token"}:
                raise outcome

        if isinstance(drive_res, Exception) and isinstance(wiki_res, Exception):
            if isinstance(drive_res, FeishuError):
                raise drive_res
            if isinstance(wiki_res, FeishuError):
                raise wiki_res
            raise FeishuError("upstream_error", "Feishu search failed.", retryable=True, status_code=502)

        for source_name, outcome in (("drive", drive_res), ("wiki", wiki_res)):
            if isinstance(outcome, Exception):
                if isinstance(outcome, FeishuError):
                    suffix = "scope_missing" if outcome.code == "user_scope_missing" else outcome.code
                    limitations.append(f"{source_name}_search_{suffix}")
                else:
                    limitations.append(f"{source_name}_search_failed")
                continue
            if source_name == "drive":
                drive_items = outcome
            else:
                wiki_items = outcome

        doc_base = self._client.settings.feishu_doc_base_url
        merged: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        # 先纳入知识库命中项（带空间节点路径与底层 obj_token），再用底层 obj_token 与云盘命中项去重。
        for item in wiki_items:
            node_token = str(item.get("node_id") or "").strip()
            obj_token = str(item.get("obj_token") or "").strip()
            if not node_token:
                continue
            obj_type = normalize_wiki_obj_type(item.get("obj_type"))
            dedup_key = f"{obj_type}:{obj_token}" if obj_token else f"wiki:{node_token}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            entry: dict[str, Any] = {
                "source": "wiki",
                "title": str(item.get("title") or ""),
                "type": obj_type,
                "token": node_token,
            }
            if obj_token:
                entry["obj_token"] = obj_token
            raw_url = item.get("url")
            if isinstance(raw_url, str) and raw_url.strip():
                entry["url"] = raw_url.strip()
            elif doc_base:
                entry["url"] = build_doc_url(doc_base, "wiki", node_token)
            merged.append(entry)
            if len(merged) >= count:
                break

        if len(merged) < count:
            for item in drive_items:
                docs_token = str(item.get("docs_token") or "").strip()
                docs_type = str(item.get("docs_type") or "").strip().lower()
                if not docs_token or not docs_type:
                    continue
                dedup_key = f"{docs_type}:{docs_token}"
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                entry = {
                    "source": "drive",
                    "title": str(item.get("title") or ""),
                    "type": docs_type,
                    "token": docs_token,
                }
                if doc_base:
                    entry["url"] = build_doc_url(doc_base, docs_type, docs_token)
                merged.append(entry)
                if len(merged) >= count:
                    break

        result: dict[str, Any] = {
            "ok": True,
            "query": clean_query,
            "count": len(merged),
            "items": merged,
        }
        if limitations:
            result["limitations"] = limitations
        return result


def build_mcp(service: FeishuService) -> FastMCP:
    mcp = FastMCP(
        "feishu",
        instructions=(
            "Read and create Feishu modern cloud documents (docx), query Feishu Bitables, "
            "and search Feishu docs/wikis when user authorization is present."
        ),
    )
    read_annotations = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)
    write_annotations = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )

    @mcp.tool(name=READ_DOC_TOOL, description=READ_DOC_DESCRIPTION, annotations=read_annotations, output_schema=None)
    async def read_feishu_doc(
        doc: Annotated[
            str,
            Field(description="Feishu /docx/<token> or /wiki/<token> URL, or bare docx document_id token."),
        ],
        offset: Annotated[int, Field(description="Character offset for paginated reading.", ge=0)] = 0,
        max_chars: Annotated[
            int,
            Field(description="Maximum characters to return (1 to 30000).", ge=1, le=30000),
        ] = 12000,
    ) -> ToolResult:
        try:
            user_token = _extract_user_token()
            result = await service.read_doc(doc=doc, offset=offset, max_chars=max_chars, user_token=user_token)
        except FeishuError as err:
            logger.info("read_feishu_doc_failed error_code=%s", err.code)
            return _failure(err)
        except Exception:
            logger.exception("read_feishu_doc_crashed")
            return _failure(
                FeishuError("unavailable", "Feishu document reading is temporarily unavailable.", retryable=True)
            )
        return _success(result)

    @mcp.tool(
        name=CREATE_DOC_TOOL, description=CREATE_DOC_DESCRIPTION, annotations=write_annotations, output_schema=None
    )
    async def create_feishu_doc(
        title: Annotated[str, Field(description="Document title (1 to 200 characters).", min_length=1, max_length=200)],
        markdown: Annotated[
            str,
            Field(
                description="Markdown content to convert into Feishu document blocks (up to 100000 characters).",
                min_length=1,
                max_length=100000,
            ),
        ],
        folder_token: Annotated[
            str | None,
            Field(description="Optional target Feishu Drive folder token or /drive/folder/<token> URL."),
        ] = None,
    ) -> ToolResult:
        try:
            user_token = _extract_user_token()
            result = await service.create_doc(
                title=title,
                markdown=markdown,
                folder_token=folder_token,
                user_token=user_token,
            )
        except FeishuError as err:
            logger.info("create_feishu_doc_failed error_code=%s", err.code)
            return _failure(err)
        except Exception:
            logger.exception("create_feishu_doc_crashed")
            return _failure(
                FeishuError("unavailable", "Feishu document creation is temporarily unavailable.", retryable=True)
            )
        return _success(result)

    @mcp.tool(
        name=READ_BITABLE_TOOL, description=READ_BITABLE_DESCRIPTION, annotations=read_annotations, output_schema=None
    )
    async def read_feishu_bitable(
        bitable: Annotated[
            str,
            Field(description="Feishu /base/<app_token> URL, /wiki/<node_token> URL, or bare app_token."),
        ],
        table_id: Annotated[
            str | None,
            Field(description="Optional Bitable table ID (tbl...). Extracted from URL ?table= when present."),
        ] = None,
        view_id: Annotated[
            str | None,
            Field(description="Optional Bitable view ID (vew...) when filter is omitted."),
        ] = None,
        filter: Annotated[
            list[BitableFilterCondition] | None,
            Field(description="Optional AND filter conditions [{field, operator, value}].", max_length=20),
        ] = None,
        limit: Annotated[int, Field(description="Maximum records per page (1 to 200).", ge=1, le=200)] = 50,
        page_token: Annotated[str | None, Field(description="Pagination cursor from next_page_token.")] = None,
    ) -> ToolResult:
        try:
            user_token = _extract_user_token()
            raw_filters = [item.model_dump() for item in filter] if filter else None
            result = await service.read_bitable(
                bitable=bitable,
                table_id=table_id,
                view_id=view_id,
                filter_items=raw_filters,
                limit=limit,
                page_token=page_token,
                user_token=user_token,
            )
        except FeishuError as err:
            logger.info("read_feishu_bitable_failed error_code=%s", err.code)
            return _failure(err)
        except Exception:
            logger.exception("read_feishu_bitable_crashed")
            return _failure(
                FeishuError("unavailable", "Feishu Bitable query is temporarily unavailable.", retryable=True)
            )
        return _success(result)

    @mcp.tool(
        name=SEARCH_DOCS_TOOL, description=SEARCH_DOCS_DESCRIPTION, annotations=read_annotations, output_schema=None
    )
    async def search_feishu_docs(
        query: Annotated[str, Field(description="Search keyword (1 to 200 characters).", min_length=1, max_length=200)],
        count: Annotated[int, Field(description="Maximum results to return (1 to 20).", ge=1, le=20)] = 10,
    ) -> ToolResult:
        try:
            user_token = _extract_user_token()
            result = await service.search_docs(query=query, count=count, user_token=user_token)
        except FeishuError as err:
            logger.info("search_feishu_docs_failed error_code=%s", err.code)
            return _failure(err)
        except Exception:
            logger.exception("search_feishu_docs_crashed")
            return _failure(FeishuError("unavailable", "Feishu search is temporarily unavailable.", retryable=True))
        return _success(result)

    return mcp
