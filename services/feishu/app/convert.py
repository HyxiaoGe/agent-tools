"""飞书链接/Token 解析、Markdown 文档块清洗与分批、多维表格单元格拍平与筛选条件预校验。"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from app.client import FeishuError

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

# 飞书各类资源 token（docx / wiki / base / folder）均为字母数字与 _-，通常 15~35 位。
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{10,64}$")
_TABLE_ID_RE = re.compile(r"^tbl[A-Za-z0-9_-]{4,48}$")
_VIEW_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,50}$")
_OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]{8,64}$")
_CHAT_ID_RE = re.compile(r"^oc_[A-Za-z0-9_-]{8,64}$")
_DATE_YMD_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

MAX_DESCENDANT_BATCH_SIZE = 1000
IMAGE_BLOCK_TYPE = 27
TEXT_BLOCK_TYPE = 2
IMAGE_PLACEHOLDER_TEXT = "[图片已略过]"

# 飞书云文档常见 URL 路径段到资源类型的映射。
_URL_SEGMENT_TYPES: dict[str, str] = {
    "docx": "docx",
    "wiki": "wiki",
    "base": "bitable",
    "docs": "doc",
    "doc": "doc",
    "sheets": "sheet",
    "sheet": "sheet",
    "mindnotes": "mindnote",
    "mindnote": "mindnote",
    "file": "file",
    "slides": "slides",
    "slide": "slides",
}

# wiki/v1/nodes/search 的整数 obj_type 映射。
_WIKI_OBJ_TYPE_MAP: dict[int, str] = {
    1: "doc",
    2: "sheet",
    3: "bitable",
    4: "mindnote",
    5: "file",
    6: "slides",
    7: "wiki",
    8: "docx",
}

# 多维表格字段类型整数枚举（来自官方《列出字段》文档）。
BITABLE_FIELD_TYPES: dict[int, str] = {
    1: "text",
    2: "number",
    3: "single_select",
    4: "multi_select",
    5: "date",
    7: "checkbox",
    11: "person",
    13: "phone",
    15: "url",
    17: "attachment",
    18: "single_link",
    19: "lookup",
    20: "formula",
    21: "duplex_link",
    22: "location",
    23: "group_chat",
    1001: "created_time",
    1002: "modified_time",
    1003: "created_user",
    1004: "modified_user",
    1005: "auto_number",
}

# 对模型暴露的蛇形算子名 -> 飞书 records/search 的驼峰算子名。
FILTER_OPERATOR_MAP: dict[str, str] = {
    "contains": "contains",
    "is": "is",
    "is_not": "isNot",
    "is_empty": "isEmpty",
    "is_not_empty": "isNotEmpty",
}

_DATE_FIELD_TYPE_IDS = frozenset({5, 1001, 1002})
_PERSON_FIELD_TYPE_IDS = frozenset({11, 1003, 1004})
_GROUP_FIELD_TYPE_IDS = frozenset({23})
_UNFILTERABLE_FIELD_TYPE_IDS = frozenset({19, 20})  # 查找引用与公式暂不支持作为筛选条件
_DATE_KEYWORDS = frozenset(
    {
        "Today",
        "Tomorrow",
        "Yesterday",
        "CurrentWeek",
        "LastWeek",
        "CurrentMonth",
        "LastMonth",
        "TheLastWeek",
        "TheNextWeek",
        "TheLastMonth",
        "TheNextMonth",
    }
)


@dataclass(frozen=True)
class ParsedDocRef:
    kind: Literal["docx", "wiki"]
    token: str


@dataclass(frozen=True)
class ParsedBitableRef:
    kind: Literal["bitable", "wiki"]
    token: str
    table_id: str | None = None
    view_id: str | None = None


@dataclass(frozen=True)
class DescendantBatch:
    children_id: list[str]
    descendants: list[dict[str, Any]]


def _extract_url_segments_and_query(raw: str) -> tuple[list[str], dict[str, list[str]]] | None:
    text = raw.strip()
    if "://" not in text and "/" not in text:
        return None
    candidate = text if "://" in text else f"https://feishu.local/{text.lstrip('/')}"
    parts = urlsplit(candidate)
    segments = [seg for seg in parts.path.split("/") if seg]
    return segments, parse_qs(parts.query)


def parse_doc_input(raw: str) -> ParsedDocRef:
    """从飞书分享链接或裸 Token 提取文档类型与 Token，绝不访问传入的 URL 域名。"""
    text = (raw or "").strip()
    if not text:
        raise FeishuError("invalid_arguments", "doc is required and must be a Feishu docx/wiki link or token.")

    parsed = _extract_url_segments_and_query(text)
    if parsed is None:
        if not _TOKEN_RE.fullmatch(text):
            raise FeishuError(
                "invalid_arguments",
                "doc token has an invalid format; provide a valid Feishu /docx/<token>, /wiki/<token> URL or token.",
            )
        return ParsedDocRef(kind="docx", token=text)

    segments, _ = parsed
    for idx, seg in enumerate(segments[:-1]):
        mapped = _URL_SEGMENT_TYPES.get(seg.lower())
        if mapped is None:
            continue
        token = segments[idx + 1]
        if not _TOKEN_RE.fullmatch(token):
            raise FeishuError("invalid_arguments", "The token extracted from the Feishu URL has an invalid format.")
        if mapped == "docx":
            return ParsedDocRef(kind="docx", token=token)
        if mapped == "wiki":
            return ParsedDocRef(kind="wiki", token=token)
        if mapped == "bitable":
            raise FeishuError(
                "use_bitable_tool",
                f"This link points to a Feishu Bitable (app_token={token}); call read_feishu_bitable instead.",
                extra={"obj_type": "bitable", "app_token": token},
            )
        raise FeishuError(
            "unsupported_doc_type",
            f"Feishu '{mapped}' links are not supported by read_feishu_doc; "
            "only modern docx and wiki-hosted docx are supported.",
            extra={"obj_type": mapped},
        )

    raise FeishuError(
        "invalid_arguments",
        "Could not recognize a /docx/<token> or /wiki/<token> path in the provided URL.",
    )


def parse_bitable_input(
    raw: str,
    *,
    table_id: str | None = None,
    view_id: str | None = None,
) -> ParsedBitableRef:
    """解析多维表格 `/base/<app_token>`、`/wiki/<node_token>` 链接或裸 `app_token`，支持自动提取 `?table=tbl...`。"""
    text = (raw or "").strip()
    if not text:
        raise FeishuError(
            "invalid_arguments", "bitable is required and must be a Feishu /base/, /wiki/ URL or app_token."
        )

    url_table_id: str | None = None
    url_view_id: str | None = None
    kind: Literal["bitable", "wiki"] = "bitable"
    token: str | None = None

    parsed = _extract_url_segments_and_query(text)
    if parsed is None:
        if not _TOKEN_RE.fullmatch(text):
            raise FeishuError("invalid_arguments", "bitable app_token has an invalid format.")
        token = text
    else:
        segments, query = parsed
        if query.get("table"):
            url_table_id = query["table"][0].strip()
        if query.get("view"):
            url_view_id = query["view"][0].strip()
        for idx, seg in enumerate(segments[:-1]):
            mapped = _URL_SEGMENT_TYPES.get(seg.lower())
            if mapped in {"bitable", "wiki"}:
                candidate = segments[idx + 1]
                if not _TOKEN_RE.fullmatch(candidate):
                    raise FeishuError(
                        "invalid_arguments", "The token extracted from the Bitable URL has an invalid format."
                    )
                kind = "wiki" if mapped == "wiki" else "bitable"
                token = candidate
                break
        if token is None:
            raise FeishuError(
                "invalid_arguments",
                "Could not recognize a /base/<app_token> or /wiki/<node_token> path in the provided URL.",
            )

    resolved_table = (table_id or "").strip() or url_table_id or None
    if resolved_table is not None and not _TABLE_ID_RE.fullmatch(resolved_table):
        raise FeishuError("invalid_arguments", "table_id has an invalid format (expected 'tbl...').")

    resolved_view = (view_id or "").strip() or url_view_id or None
    if resolved_view is not None and not _VIEW_ID_RE.fullmatch(resolved_view):
        raise FeishuError("invalid_arguments", "view_id has an invalid format.")

    return ParsedBitableRef(kind=kind, token=token, table_id=resolved_table, view_id=resolved_view)


def parse_folder_token(raw: str | None) -> str | None:
    """支持裸 `folder_token` 或 `/drive/folder/<folder_token>` 分享链接。"""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    parsed = _extract_url_segments_and_query(text)
    if parsed is not None:
        segments, _ = parsed
        for idx, seg in enumerate(segments[:-1]):
            if seg.lower() == "folder":
                candidate = segments[idx + 1]
                if _TOKEN_RE.fullmatch(candidate):
                    return candidate
                raise FeishuError("invalid_arguments", "folder_token in URL has an invalid format.")
        raise FeishuError("invalid_arguments", "Could not extract folder_token from folder URL.")
    if not _TOKEN_RE.fullmatch(text):
        raise FeishuError("invalid_arguments", "folder_token has an invalid format.")
    return text


def build_doc_url(doc_base_url: str, kind: str, token: str) -> str:
    base = doc_base_url.rstrip("/")
    path_prefix = {
        "docx": "docx",
        "doc": "docs",
        "wiki": "wiki",
        "bitable": "base",
        "sheet": "sheets",
        "mindnote": "mindnotes",
        "slides": "slides",
        "file": "file",
    }.get(kind, "docx")
    return f"{base}/{path_prefix}/{token}"


def normalize_wiki_obj_type(raw_type: Any) -> str:
    if isinstance(raw_type, int):
        return _WIKI_OBJ_TYPE_MAP.get(raw_type, str(raw_type))
    if isinstance(raw_type, str):
        stripped = raw_type.strip().lower()
        if stripped.isdigit():
            return _WIKI_OBJ_TYPE_MAP.get(int(stripped), stripped)
        return stripped
    return "unknown"


# ---- Docx 块清洗、图片原地降级与顶层子树分批 ----


def _clean_single_block(raw_block: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """清洗单个转换块的只读字段，并将 `block_type == 27`（图片）原地改写为 `block_type == 2`（普通文本）。"""
    block = copy.deepcopy(raw_block)
    images_dropped = False

    if block.get("block_type") == IMAGE_BLOCK_TYPE:
        images_dropped = True
        block["block_type"] = TEXT_BLOCK_TYPE
        block.pop("image", None)
        # 图片块原本没有子块；若带有空 children 一并移除，替换为合法文本块结构。
        if not block.get("children"):
            block.pop("children", None)
        block["text"] = {
            "elements": [
                {
                    "text_run": {
                        "content": IMAGE_PLACEHOLDER_TEXT,
                    }
                }
            ]
        }

    # 清洗表格等嵌套结构里的只读属性 merge_info（传入 descendant 会报 400）。
    _strip_readonly_keys_in_place(block)
    return block, images_dropped


def _strip_readonly_keys_in_place(obj: Any) -> None:
    if isinstance(obj, dict):
        obj.pop("merge_info", None)
        for val in obj.values():
            _strip_readonly_keys_in_place(val)
    elif isinstance(obj, list):
        for item in obj:
            _strip_readonly_keys_in_place(item)


def prepare_docx_batches(
    first_level_block_ids: list[str],
    blocks: list[dict[str, Any]],
    *,
    max_batch_size: int = MAX_DESCENDANT_BATCH_SIZE,
) -> tuple[list[DescendantBatch], int, list[str]]:
    """清洗转换出的块树，并严格按顶层块子树边界切批（每批总块数 <= 1000）。

    返回 `(batches, total_blocks, warnings)`。若单个顶层块连同子树超过 `max_batch_size`，
    直接抛 `content_too_large`，绝不把一棵子树拆成两批导致父子引用断裂。
    """
    if not first_level_block_ids or not blocks:
        return [], 0, []

    cleaned_by_id: dict[str, dict[str, Any]] = {}
    any_image_dropped = False
    for raw in blocks:
        block_id = raw.get("block_id")
        if not isinstance(block_id, str) or not block_id:
            continue
        cleaned, dropped = _clean_single_block(raw)
        cleaned_by_id[block_id] = cleaned
        if dropped:
            any_image_dropped = True

    subtrees: list[tuple[str, list[dict[str, Any]]]] = []
    visited: set[str] = set()

    def collect_subtree(root_id: str) -> list[dict[str, Any]]:
        ordered: list[dict[str, Any]] = []
        stack = [root_id]
        # 按前序深度优先收集整棵子树，父块在子块之前；若存在悬空子块引用，在建空文档前直接报错拦截。
        while stack:
            current_id = stack.pop()
            if current_id in visited:
                continue
            node = cleaned_by_id.get(current_id)
            if node is None:
                raise FeishuError(
                    "upstream_error",
                    f"Feishu block conversion returned a dangling block reference '{current_id}'.",
                    retryable=True,
                    status_code=502,
                )
            visited.add(current_id)
            ordered.append(node)
            children = node.get("children")
            if isinstance(children, list):
                for child_id in reversed(children):
                    if not isinstance(child_id, str) or child_id not in cleaned_by_id:
                        raise FeishuError(
                            "upstream_error",
                            f"Feishu block conversion returned a missing child block '{child_id}'.",
                            retryable=True,
                            status_code=502,
                        )
                    if child_id not in visited:
                        stack.append(child_id)
        return ordered

    total_blocks = 0
    for top_id in first_level_block_ids:
        if top_id not in cleaned_by_id:
            raise FeishuError(
                "upstream_error",
                f"Feishu block conversion returned a missing top-level block '{top_id}'.",
                retryable=True,
                status_code=502,
            )
        subtree = collect_subtree(top_id)
        if not subtree:
            continue
        if len(subtree) > max_batch_size:
            raise FeishuError(
                "content_too_large",
                f"A single top-level block (such as a large table or list) expanded to {len(subtree)} blocks, "
                f"exceeding Feishu's single-request limit of {max_batch_size} blocks. "
                "Split the table or section into smaller parts.",
                retryable=False,
            )
        subtrees.append((top_id, subtree))
        total_blocks += len(subtree)

    batches: list[DescendantBatch] = []
    cur_top_ids: list[str] = []
    cur_descendants: list[dict[str, Any]] = []

    for top_id, subtree in subtrees:
        if cur_descendants and len(cur_descendants) + len(subtree) > max_batch_size:
            batches.append(DescendantBatch(children_id=cur_top_ids, descendants=cur_descendants))
            cur_top_ids = []
            cur_descendants = []
        cur_top_ids.append(top_id)
        cur_descendants.extend(subtree)

    if cur_descendants:
        batches.append(DescendantBatch(children_id=cur_top_ids, descendants=cur_descendants))

    warnings = ["images_dropped"] if any_image_dropped else []
    return batches, total_blocks, warnings


# ---- 多维表格字段摘要、单元格拍平与筛选条件预校验 ----


def summarize_bitable_fields(raw_fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """生成给模型阅读的紧凑字段结构摘要。"""
    summary: list[dict[str, Any]] = []
    for item in raw_fields:
        name = item.get("field_name")
        if not isinstance(name, str) or not name:
            continue
        type_id = item.get("type") if isinstance(item.get("type"), int) else 0
        type_label = BITABLE_FIELD_TYPES.get(type_id, f"type_{type_id}")
        entry: dict[str, Any] = {
            "field_id": item.get("field_id", ""),
            "name": name,
            "type": type_label,
        }
        prop = item.get("property")
        if isinstance(prop, dict) and type_id in {3, 4}:
            options = prop.get("options")
            if isinstance(options, list):
                opt_names = [
                    opt.get("name") for opt in options if isinstance(opt, dict) and isinstance(opt.get("name"), str)
                ]
                if opt_names:
                    entry["options"] = opt_names[:50]
        summary.append(entry)
    return summary


def flatten_bitable_cell(value: Any, field_type_id: int | None = None) -> Any:
    """将飞书多维表格深层嵌套的单元格结构拍平为人类与模型易读的扁平 JSON 值。"""
    if value is None:
        return None

    # 日期 / 创建时间 / 最后更新时间：毫秒时间戳转为 Asia/Shanghai ISO 字符串（若恰为零点则输出 YYYY-MM-DD）。
    if field_type_id in _DATE_FIELD_TYPE_IDS and isinstance(value, (int, float)) and not isinstance(value, bool):
        return _format_epoch_ms(int(value))

    if isinstance(value, (bool, int, float, str)):
        return value

    if isinstance(value, dict):
        # 公式 / 查找引用包装结构：{"type": 1, "value": [...]}
        if "value" in value and set(value.keys()) <= {"type", "value", "ui_type"}:
            inner_type = value.get("type") if isinstance(value.get("type"), int) else None
            return flatten_bitable_cell(value["value"], inner_type)
        # 超链接：{"text": "...", "link": "https://..."}
        if "link" in value:
            text = value.get("text")
            link = value.get("link")
            if text and link and text != link:
                return {"text": text, "url": link}
            return link or text
        # 地理位置
        if "full_address" in value or "address" in value:
            return value.get("full_address") or value.get("address") or value.get("name")
        # 人员 / 群组
        if "id" in value and ("name" in value or "en_name" in value):
            name = value.get("name") or value.get("en_name") or ""
            uid = value.get("id") or ""
            return {"id": uid, "name": name} if name else uid
        # 附件
        if "file_token" in value:
            return {"name": value.get("name", ""), "size": value.get("size"), "type": value.get("type", "")}
        # 富文本片段
        if "text" in value and len(value) <= 4:
            return str(value.get("text") or "")
        # 关联记录：{"link_record_ids": ["rec..."], "text": "..."}
        if "link_record_ids" in value:
            if value.get("text"):
                return value["text"]
            return value["link_record_ids"]
        return value

    if isinstance(value, list):
        if not value:
            return []
        # 富文本段数组：[{"text": "hello", "type": "text"}, ...] -> 拼接为单个字符串
        if all(
            isinstance(el, dict) and "text" in el and "link" not in el and "id" not in el and "file_token" not in el
            for el in value
        ):
            return "".join(str(el.get("text") or "") for el in value)
        flattened = [flatten_bitable_cell(el, field_type_id) for el in value]
        if len(flattened) == 1 and field_type_id in {1, 2, 3, 13, 15, 1005}:
            return flattened[0]
        return flattened

    return value


def flatten_bitable_records(
    raw_items: list[dict[str, Any]],
    raw_fields: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    type_by_name: dict[str, int] = {}
    for f in raw_fields:
        fname = f.get("field_name")
        ftype = f.get("type")
        if isinstance(fname, str) and isinstance(ftype, int):
            type_by_name[fname] = ftype

    records: list[dict[str, Any]] = []
    for item in raw_items:
        record_id = item.get("record_id") or item.get("id") or ""
        raw_cell_map = item.get("fields")
        cells: dict[str, Any] = {}
        if isinstance(raw_cell_map, dict):
            for fname, val in raw_cell_map.items():
                cells[fname] = flatten_bitable_cell(val, type_by_name.get(fname))
        records.append({"record_id": record_id, "fields": cells})
    return records


def _format_epoch_ms(ms: int) -> str:
    try:
        dt = datetime.fromtimestamp(ms / 1000.0, tz=_SHANGHAI_TZ)
    except (OverflowError, OSError, ValueError):
        return str(ms)
    if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
        return dt.strftime("%Y-%m-%d")
    return dt.isoformat(timespec="seconds")


def _parse_date_filter_value(raw_value: Any) -> list[str]:
    """将模型传入的 `YYYY-MM-DD`（或官方相对日期关键字）转为飞书 `records/search` 日期筛选数组。"""
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise _DateFilterValueError()
    text = raw_value.strip()
    if text in _DATE_KEYWORDS:
        return [text]
    m = _DATE_YMD_RE.fullmatch(text)
    if not m:
        raise _DateFilterValueError()
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        dt = datetime(year, month, day, 0, 0, 0, tzinfo=_SHANGHAI_TZ)
    except ValueError as exc:
        raise _DateFilterValueError() from exc
    return ["ExactDate", str(int(dt.timestamp() * 1000))]


class _DateFilterValueError(ValueError):
    pass


def build_bitable_filter(
    conditions: list[dict[str, Any]],
    raw_fields: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """对照已拉取的 `fields` 列类型做本地预校验，并转换为飞书 `records/search` 的 `filter` 对象。"""
    if not conditions:
        return None

    field_type_map: dict[str, int] = {}
    available_names: list[str] = []
    for f in raw_fields:
        fname = f.get("field_name")
        ftype = f.get("type")
        if isinstance(fname, str) and fname:
            available_names.append(fname)
            field_type_map[fname] = ftype if isinstance(ftype, int) else 1

    feishu_conditions: list[dict[str, Any]] = []
    for cond in conditions:
        field_name = (cond.get("field") or "").strip() if isinstance(cond.get("field"), str) else ""
        if not field_name:
            raise FeishuError("invalid_arguments", "Each filter item must specify a non-empty 'field' name.")
        if field_name not in field_type_map:
            raise FeishuError(
                "unknown_field",
                f"Field '{field_name}' does not exist in this Bitable table.",
                extra={"field": field_name, "available_fields": available_names},
            )

        op_key = (cond.get("operator") or "contains").strip() if isinstance(cond.get("operator"), str) else "contains"
        if op_key not in FILTER_OPERATOR_MAP:
            raise FeishuError(
                "invalid_arguments",
                f"Unsupported filter operator '{op_key}'; allowed operators: {list(FILTER_OPERATOR_MAP)}.",
            )
        feishu_op = FILTER_OPERATOR_MAP[op_key]
        type_id = field_type_map[field_name]
        type_label = BITABLE_FIELD_TYPES.get(type_id, f"type_{type_id}")
        raw_val = cond.get("value")

        # 1. 公式与查找引用列：官方暂不支持作为筛选条件
        if type_id in _UNFILTERABLE_FIELD_TYPE_IDS:
            raise FeishuError(
                "unsupported_filter_field",
                f"Field '{field_name}' has type '{type_label}', which Feishu Bitable does not support "
                "in server-side filters. Fetch records without filtering on this column.",
                extra={"field": field_name, "field_type": type_label, "allowed_operators": []},
            )

        # 2. 复选框列：官方仅支持 is，取值为 ["true"] 或 ["false"]
        if type_id == 7:
            if op_key != "is":
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Checkbox field '{field_name}' only supports operator 'is' with value 'true' or 'false'.",
                    extra={"field": field_name, "field_type": type_label, "allowed_operators": ["is"]},
                )
            norm_bool = _normalize_checkbox_value(raw_val)
            if norm_bool is None:
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Checkbox field '{field_name}' requires boolean value 'true' or 'false'.",
                    extra={"field": field_name, "field_type": type_label, "allowed_operators": ["is"]},
                )
            feishu_conditions.append({"field_name": field_name, "operator": "is", "value": [norm_bool]})
            continue

        # 3. 附件列：官方仅支持 is_empty / is_not_empty
        if type_id == 17:
            if op_key not in {"is_empty", "is_not_empty"}:
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Attachment field '{field_name}' only supports 'is_empty' or 'is_not_empty'.",
                    extra={
                        "field": field_name,
                        "field_type": type_label,
                        "allowed_operators": ["is_empty", "is_not_empty"],
                    },
                )
            feishu_conditions.append({"field_name": field_name, "operator": feishu_op, "value": []})
            continue

        # 4. 空值判定：除复选框/公式/查找引用外均支持，value 必须传空数组 []
        if op_key in {"is_empty", "is_not_empty"}:
            feishu_conditions.append({"field_name": field_name, "operator": feishu_op, "value": []})
            continue

        # 5. 日期 / 创建时间 / 最后更新时间列：仅支持 is / is_empty / is_not_empty（不支持 contains 与 is_not）
        if type_id in _DATE_FIELD_TYPE_IDS:
            if op_key != "is":
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Date field '{field_name}' does not support operator '{op_key}'; "
                    "use 'is' (with YYYY-MM-DD or Today/Yesterday/CurrentWeek/CurrentMonth), "
                    "'is_empty', or 'is_not_empty'.",
                    extra={
                        "field": field_name,
                        "field_type": type_label,
                        "allowed_operators": ["is", "is_empty", "is_not_empty"],
                    },
                )
            try:
                date_value = _parse_date_filter_value(raw_val)
            except _DateFilterValueError as exc:
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Date field '{field_name}' requires value in 'YYYY-MM-DD' format "
                    "(or Today/Yesterday/CurrentWeek/CurrentMonth).",
                    extra={
                        "field": field_name,
                        "field_type": type_label,
                        "allowed_operators": ["is", "is_empty", "is_not_empty"],
                    },
                ) from exc
            feishu_conditions.append({"field_name": field_name, "operator": "is", "value": date_value})
            continue

        # 其余非空比较算子均必须带非空 value
        if raw_val is None or (isinstance(raw_val, str) and raw_val == ""):
            raise FeishuError(
                "invalid_arguments",
                f"Filter condition on '{field_name}' with operator '{op_key}' requires a non-empty 'value'.",
            )
        str_val = str(raw_val)

        # 6. 数字 / 货币 / 进度 / 评分 / 自动编号列：若为数字列（type=2），不支持 contains，且值应为数字文本
        if type_id == 2:
            if op_key not in {"is", "is_not"}:
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Number field '{field_name}' does not support operator '{op_key}'; "
                    "use 'is', 'is_not', 'is_empty', or 'is_not_empty'.",
                    extra={
                        "field": field_name,
                        "field_type": type_label,
                        "allowed_operators": ["is", "is_not", "is_empty", "is_not_empty"],
                    },
                )
            try:
                float(str_val.strip())
            except ValueError as exc:
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Number field '{field_name}' requires a numeric value.",
                    extra={
                        "field": field_name,
                        "field_type": type_label,
                        "allowed_operators": ["is", "is_not", "is_empty", "is_not_empty"],
                    },
                ) from exc
            feishu_conditions.append({"field_name": field_name, "operator": feishu_op, "value": [str_val.strip()]})
            continue

        # 7. 人员 / 创建人 / 修改人列：必须传 ou_... OpenID
        if type_id in _PERSON_FIELD_TYPE_IDS:
            if not _OPEN_ID_RE.fullmatch(str_val.strip()):
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Person field '{field_name}' requires a Feishu user OpenID starting with 'ou_' "
                    "rather than a display name.",
                    extra={
                        "field": field_name,
                        "field_type": type_label,
                        "allowed_operators": ["contains", "is", "is_not", "is_empty", "is_not_empty"],
                    },
                )
            feishu_conditions.append({"field_name": field_name, "operator": feishu_op, "value": [str_val.strip()]})
            continue

        # 8. 群组列：必须传 oc_... 群组 ID
        if type_id in _GROUP_FIELD_TYPE_IDS:
            if not _CHAT_ID_RE.fullmatch(str_val.strip()):
                raise FeishuError(
                    "unsupported_filter_field",
                    f"Group chat field '{field_name}' requires a Feishu chat ID starting with 'oc_'.",
                    extra={
                        "field": field_name,
                        "field_type": type_label,
                        "allowed_operators": ["contains", "is", "is_not", "is_empty", "is_not_empty"],
                    },
                )
            feishu_conditions.append({"field_name": field_name, "operator": feishu_op, "value": [str_val.strip()]})
            continue

        feishu_conditions.append({"field_name": field_name, "operator": feishu_op, "value": [str_val]})

    return {"conjunction": "and", "conditions": feishu_conditions}


def _normalize_checkbox_value(raw_val: Any) -> str | None:
    if isinstance(raw_val, bool):
        return "true" if raw_val else "false"
    if isinstance(raw_val, str):
        lowered = raw_val.strip().lower()
        if lowered in {"true", "1"}:
            return "true"
        if lowered in {"false", "0"}:
            return "false"
    return None
