"""Webhook 模板渲染：URL / header / body 全位置 {{var}}。

body 渲染不解析语法树（用户可写 JSON / form / 纯文本），按占位符位置分类：
JSON 值位 → 字面量（保留类型）；引号内 / 普通文本 → 转义或纯文本。
本文件逐形态锁定，防止回归到「按相邻引号猜」的脆弱实现。
"""

from __future__ import annotations

import json

import pytest

from backend.app.channel.webhook.templating import (
    TemplateValueError,
    render_body,
    render_text,
    render_url,
    validate_template,
    validate_templates,
)

CTX = {
    "verified": 12,
    "display_name": 'a"b\\c',
    "name": "图库 A&b",
    "event": {"state": "completed", "verified": 12},
    "flag": True,
    "off": False,
    "none": None,
    "list": [1, 2],
}


# ---------- URL ----------


def test_url_values_are_percent_encoded():
    assert render_url("http://h/scan/{{name}}?n={{verified}}", CTX) == (
        "http://h/scan/%E5%9B%BE%E5%BA%93%20A%26b?n=12"
    )


def test_url_quotes_and_backslashes_cannot_break_out():
    assert render_url("http://h/?q={{display_name}}", CTX) == "http://h/?q=a%22b%5Cc"


def test_url_missing_var_renders_empty():
    assert render_url("http://h/?x={{missing}}", CTX) == "http://h/?x="


def test_url_strips_whitespace_inside_placeholder():
    assert render_url("http://h/?n={{ verified }}", CTX) == "http://h/?n=12"


def test_url_without_variables_is_untouched():
    assert render_url("http://h/scan/abc?type=all", CTX) == "http://h/scan/abc?type=all"


# ---------- header ----------


def test_header_renders_raw_text():
    assert render_text("Bearer {{name}}", CTX) == "Bearer 图库 A&b"


def test_header_bool_and_none_text_form():
    assert render_text("{{flag}}/{{off}}/{{none}}", CTX) == "true/false/"


# ---------- body: JSON ----------


def test_json_body_preserves_value_types():
    body = (
        '{"count": {{verified}}, "msg": "ok {{verified}} by {{display_name}}", '
        '"d": {{event}}, "f": {{flag}}, "n": {{none}}, "m": "{{missing}}", '
        '"l": {{list}}, "s": "{{display_name}}"}'
    )
    assert json.loads(render_body(body, CTX)) == {
        "count": 12,
        "msg": 'ok 12 by a"b\\c',
        "d": {"state": "completed", "verified": 12},
        "f": True,
        "n": None,
        "m": None,
        "l": [1, 2],
        "s": 'a"b\\c',
    }


def test_json_body_nested_containers_and_arrays():
    body = '{"arr": [{{verified}}, {{none}}], "nested": {"in":  {{flag}}}}'
    assert json.loads(render_body(body, CTX)) == {
        "arr": [12, None],
        "nested": {"in": True},
    }


def test_json_body_escaped_quote_inside_string_keeps_state():
    body = '{"k": "he said \\"{{name}}\\" done", "z": {{verified}}}'
    assert json.loads(render_body(body, CTX)) == {"k": 'he said "图库 A&b" done', "z": 12}


def test_json_body_placeholder_with_spaces_and_newlines():
    body = '{\n  "a":   {{ verified }} ,\n  "b": {{ none }}\n}'
    assert json.loads(render_body(body, CTX)) == {"a": 12, "b": None}


def test_body_that_is_only_a_placeholder_renders_scalar_or_object():
    assert render_body("{{event}}", CTX) == '{"state":"completed","verified":12}'
    assert render_body("{{verified}}", CTX) == "12"
    assert render_body("{{none}}", CTX) == "null"


# ---------- body: 非 JSON（不能被 JSON 规则污染） ----------


def test_form_body_is_plain_text_not_quoted():
    assert render_body("n={{verified}}&name={{name}}", CTX) == "n=12&name=图库 A&b"


def test_plain_text_body_is_not_json_escaped():
    assert render_body("备份完成 {{verified}} 项，账号 {{display_name}}", CTX) == (
        '备份完成 12 项，账号 a"b\\c'
    )


def test_xml_body_is_plain_text():
    assert render_body("<n>{{verified}}</n>", CTX) == "<n>12</n>"


def test_empty_body_renders_empty():
    assert render_body("", CTX) == ""


# ---------- 语法校验 ----------


@pytest.mark.parametrize("bad", ["{{name", "{{a-b}}", "{{ }}", "{{a b}}", "{{a}} {{"])
def test_invalid_templates_are_rejected(bad):
    with pytest.raises(TemplateValueError):
        validate_template(bad)


@pytest.mark.parametrize(
    "ok",
    ['{"a": {{x}}}', '{"a": 1}', "", "x={{a.b}} y={ z", "}}", '{"j": {"k": [1,2]}}', "{{ a.b }}"],
)
def test_valid_templates_are_accepted(ok):
    validate_template(ok)  # 不抛错


def test_validate_templates_labels_the_offending_field():
    with pytest.raises(TemplateValueError, match="^body: "):
        validate_templates({"body": "{{oops"})
