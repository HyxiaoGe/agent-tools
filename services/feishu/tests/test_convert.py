from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.client import FeishuError
from app.config import Settings
from app.convert import (
    IMAGE_BLOCK_TYPE,
    IMAGE_PLACEHOLDER_TEXT,
    TEXT_BLOCK_TYPE,
    build_bitable_filter,
    flatten_bitable_records,
    parse_bitable_input,
    parse_doc_input,
    parse_folder_token,
    prepare_docx_batches,
    summarize_bitable_fields,
)


def test_parse_doc_input_extracts_tokens_without_touching_host():
    bare = parse_doc_input("doxcnAbc123456789")
    assert (bare.kind, bare.token) == ("docx", "doxcnAbc123456789")

    url_docx = parse_doc_input("https://evil.internal:8080/docx/doxcnFromShareLink12?from=copylink")
    assert (url_docx.kind, url_docx.token) == ("docx", "doxcnFromShareLink12")

    url_wiki = parse_doc_input("https://team.feishu.cn/wiki/wikcnKnowledgeNode99")
    assert (url_wiki.kind, url_wiki.token) == ("wiki", "wikcnKnowledgeNode99")


def test_parse_doc_input_guides_bitable_and_rejects_unsupported_or_malformed():
    with pytest.raises(FeishuError) as bitable_exc:
        parse_doc_input("https://team.feishu.cn/base/bascnTableApp12345?table=tblAbc123")
    assert bitable_exc.value.code == "use_bitable_tool"
    assert bitable_exc.value.extra["app_token"] == "bascnTableApp12345"

    for unsupported in (
        "https://team.feishu.cn/sheets/shtcnSheet123456",
        "https://team.feishu.cn/docs/doccnLegacy12345",
        "https://team.feishu.cn/mindnotes/bmncnMind123456",
        "https://team.feishu.cn/file/boxcnFile123456",
    ):
        with pytest.raises(FeishuError) as exc:
            parse_doc_input(unsupported)
        assert exc.value.code == "unsupported_doc_type"

    for invalid in ("", "short", "https://team.feishu.cn/unknown/path", "bad token with spaces"):
        with pytest.raises(FeishuError) as exc:
            parse_doc_input(invalid)
        assert exc.value.code == "invalid_arguments"


def test_parse_bitable_and_folder_inputs():
    ref = parse_bitable_input("https://team.feishu.cn/base/bascnAppToken12345?table=tblSubTable01&view=vewMain01")
    assert (ref.kind, ref.token, ref.table_id, ref.view_id) == (
        "bitable",
        "bascnAppToken12345",
        "tblSubTable01",
        "vewMain01",
    )

    override = parse_bitable_input(
        "https://team.feishu.cn/wiki/wikcnNodeToken1234?table=tblFromUrl1",
        table_id="tblExplicit2",
    )
    assert (override.kind, override.token, override.table_id) == ("wiki", "wikcnNodeToken1234", "tblExplicit2")

    with pytest.raises(FeishuError) as bad_tbl:
        parse_bitable_input("bascnAppToken12345", table_id="invalid_prefix")
    assert bad_tbl.value.code == "invalid_arguments"

    assert parse_folder_token("https://team.feishu.cn/drive/folder/fldcnExportFolder01") == "fldcnExportFolder01"
    assert parse_folder_token("fldcnExportFolder01") == "fldcnExportFolder01"
    assert parse_folder_token(None) is None


def test_settings_rejects_generic_feishu_doc_domain():
    with pytest.raises(ValueError, match="tenant subdomain"):
        Settings(_env_file=None, feishu_doc_base_url="https://feishu.cn")
    ok = Settings(_env_file=None, feishu_doc_base_url="https://acme.feishu.cn/")
    assert ok.feishu_doc_base_url == "https://acme.feishu.cn"


def test_prepare_docx_batches_strips_merge_info_and_downgrades_images_in_place():
    blocks = [
        {
            "block_id": "tbl_1",
            "block_type": 31,
            "children": ["cell_1"],
            "table": {
                "cells": ["cell_1"],
                "property": {"row_size": 1, "column_size": 1, "merge_info": [{"row_span": 1, "col_span": 1}]},
            },
        },
        {
            "block_id": "cell_1",
            "block_type": 32,
            "children": ["img_1"],
            "table_cell": {},
        },
        {
            "block_id": "img_1",
            "block_type": IMAGE_BLOCK_TYPE,
            "image": {"token": ""},
        },
    ]
    batches, total, warnings = prepare_docx_batches(["tbl_1"], blocks)
    assert total == 3
    assert warnings == ["images_dropped"]
    assert len(batches) == 1
    batch = batches[0]
    # children_id 只放顶层块，绝不能把 cell_1 / img_1 放进去（否则飞书报 1770006）
    assert batch.children_id == ["tbl_1"]
    by_id = {b["block_id"]: b for b in batch.descendants}
    assert "merge_info" not in by_id["tbl_1"]["table"]["property"]
    # cell_1 的 children 仍然指向 img_1，不会变成飞书禁止的空容器 children=[]
    assert by_id["cell_1"]["children"] == ["img_1"]
    assert by_id["img_1"]["block_type"] == TEXT_BLOCK_TYPE
    assert "image" not in by_id["img_1"]
    assert by_id["img_1"]["text"]["elements"][0]["text_run"]["content"] == IMAGE_PLACEHOLDER_TEXT


def test_prepare_docx_batches_splits_only_at_top_level_boundaries_and_rejects_oversized_subtree():
    # 构造 3 棵顶层子树：大小分别为 600、350、120（总计 1070 > 1000）
    first_ids = ["top_a", "top_b", "top_c"]
    blocks: list[dict] = []
    for root_id, count in (("top_a", 600), ("top_b", 350), ("top_c", 120)):
        child_ids = [f"{root_id}_c{i}" for i in range(count - 1)]
        blocks.append({"block_id": root_id, "block_type": 2, "children": child_ids, "text": {"elements": []}})
        for cid in child_ids:
            blocks.append({"block_id": cid, "block_type": 2, "text": {"elements": []}})

    batches, total, warnings = prepare_docx_batches(first_ids, blocks)
    assert total == 1070
    assert warnings == []
    assert len(batches) == 2
    assert batches[0].children_id == ["top_a", "top_b"]
    assert len(batches[0].descendants) == 950
    assert batches[1].children_id == ["top_c"]
    assert len(batches[1].descendants) == 120

    # 单棵顶层子树超过 1000 块时直接抛 content_too_large
    huge_children = [f"h_{i}" for i in range(1000)]
    huge_blocks = [{"block_id": "huge_root", "block_type": 31, "children": huge_children}] + [
        {"block_id": cid, "block_type": 2} for cid in huge_children
    ]
    with pytest.raises(FeishuError) as exc:
        prepare_docx_batches(["huge_root"], huge_blocks)
    assert exc.value.code == "content_too_large"

    # 块树存在悬空子块或顶层块缺失时提前报 upstream_error，避免建文档后写 descendant 才报 400
    with pytest.raises(FeishuError) as dangling_child:
        prepare_docx_batches(["p1"], [{"block_id": "p1", "block_type": 2, "children": ["missing_child"]}])
    assert dangling_child.value.code == "upstream_error"

    with pytest.raises(FeishuError) as dangling_top:
        prepare_docx_batches(["missing_top"], [{"block_id": "p1", "block_type": 2}])
    assert dangling_top.value.code == "upstream_error"


def test_flatten_bitable_records_and_summarize_fields():
    raw_fields = [
        {"field_id": "fld1", "field_name": "标题", "type": 1},
        {
            "field_id": "fld2",
            "field_name": "状态",
            "type": 3,
            "property": {"options": [{"name": "进行中"}, {"name": "已完成"}]},
        },
        {"field_id": "fld3", "field_name": "负责人", "type": 11},
        {"field_id": "fld4", "field_name": "截止日", "type": 5},
        {"field_id": "fld5", "field_name": "文档链接", "type": 15},
        {"field_id": "fld6", "field_name": "公式汇总", "type": 20},
    ]
    summary = summarize_bitable_fields(raw_fields)
    assert summary[1] == {"field_id": "fld2", "name": "状态", "type": "single_select", "options": ["进行中", "已完成"]}

    midnight_ms = int(datetime(2026, 12, 13, 0, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
    raw_items = [
        {
            "record_id": "rec_01",
            "fields": {
                "标题": [{"text": "接入", "type": "text"}, {"text": "飞书 MCP", "type": "text"}],
                "状态": "进行中",
                "负责人": [{"id": "ou_abc12345678", "name": "肖工"}],
                "截止日": midnight_ms,
                "文档链接": {"text": "设计稿", "link": "https://team.feishu.cn/docx/doxcn1234567890"},
                "公式汇总": {"type": 1, "value": [{"text": "100%", "type": "text"}]},
            },
        }
    ]
    records = flatten_bitable_records(raw_items, raw_fields)
    assert records == [
        {
            "record_id": "rec_01",
            "fields": {
                "标题": "接入飞书 MCP",
                "状态": "进行中",
                "负责人": [{"id": "ou_abc12345678", "name": "肖工"}],
                "截止日": "2026-12-13",
                "文档链接": {"text": "设计稿", "url": "https://team.feishu.cn/docx/doxcn1234567890"},
                "公式汇总": "100%",
            },
        }
    ]


def test_build_bitable_filter_operator_mapping_and_column_type_prevalidation():
    fields = [
        {"field_name": "标题", "type": 1},
        {"field_name": "金额", "type": 2},
        {"field_name": "截止日", "type": 5},
        {"field_name": "已归档", "type": 7},
        {"field_name": "负责人", "type": 11},
        {"field_name": "附件", "type": 17},
        {"field_name": "查找列", "type": 19},
        {"field_name": "公式列", "type": 20},
        {"field_name": "协作群", "type": 23},
    ]

    expected_ms = str(int(datetime(2026, 12, 13, 0, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000))
    built = build_bitable_filter(
        [
            {"field": "标题", "operator": "is_not", "value": "废弃"},
            {"field": "金额", "operator": "is", "value": 99.5},
            {"field": "截止日", "operator": "is", "value": "2026-12-13"},
            {"field": "已归档", "operator": "is", "value": False},
            {"field": "负责人", "operator": "contains", "value": "ou_user12345678"},
            {"field": "附件", "operator": "is_not_empty"},
            {"field": "协作群", "operator": "is", "value": "oc_chat12345678"},
        ],
        fields,
    )
    assert built == {
        "conjunction": "and",
        "conditions": [
            {"field_name": "标题", "operator": "isNot", "value": ["废弃"]},
            {"field_name": "金额", "operator": "is", "value": ["99.5"]},
            {"field_name": "截止日", "operator": "is", "value": ["ExactDate", expected_ms]},
            {"field_name": "已归档", "operator": "is", "value": ["false"]},
            {"field_name": "负责人", "operator": "contains", "value": ["ou_user12345678"]},
            {"field_name": "附件", "operator": "isNotEmpty", "value": []},
            {"field_name": "协作群", "operator": "is", "value": ["oc_chat12345678"]},
        ],
    }

    with pytest.raises(FeishuError) as unknown_exc:
        build_bitable_filter([{"field": "不存在的列", "operator": "contains", "value": "x"}], fields)
    assert unknown_exc.value.code == "unknown_field"
    assert "标题" in unknown_exc.value.extra["available_fields"]

    invalid_cases = [
        {"field": "公式列", "operator": "is", "value": "1"},
        {"field": "查找列", "operator": "is_empty"},
        {"field": "已归档", "operator": "is_empty"},
        {"field": "已归档", "operator": "is", "value": "maybe"},
        {"field": "附件", "operator": "contains", "value": "a.pdf"},
        {"field": "截止日", "operator": "contains", "value": "2026"},
        {"field": "截止日", "operator": "is_not", "value": "2026-12-13"},
        {"field": "截止日", "operator": "is", "value": "2026/12/13"},
        {"field": "金额", "operator": "contains", "value": "10"},
        {"field": "金额", "operator": "is", "value": "not-number"},
        {"field": "负责人", "operator": "is", "value": "张三"},
        {"field": "协作群", "operator": "is", "value": "研发群"},
    ]
    for bad in invalid_cases:
        with pytest.raises(FeishuError) as exc:
            build_bitable_filter([bad], fields)
        assert exc.value.code == "unsupported_filter_field", f"expected unsupported_filter_field for {bad}"
