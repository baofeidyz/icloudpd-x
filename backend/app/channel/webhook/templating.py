"""{{var}} 模板渲染：URL / 请求头 / 请求体全位置支持事件数据。

语法：``{{name}}``，name 为 [A-Za-z0-9_.]（支持 ``{{a.b}}`` 取嵌套字段）。
未知变量渲染为空串（与常见 webhook 实现一致），绝不抛错中断投递——
一条通知里缺某个可选字段不应导致整个请求发不出去。

安全性（重要）：渲染结果会被发往用户配置的外部端点，因此所有值都经过
  1) 字符串化（None → ""，bool → "true"/"false"，数字保持 JSON 字面量）
  2) JSON 转义（供 body 使用）：控制字符、引号、反斜杠不会破坏 JSON 结构
GET 的 query 值额外做 URL 编码（见 render_url）。事件数据来自本服务
自身（扫描/队列统计），不含用户凭证；脱敏层保证不含签名 URL。
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

_VAR = re.compile(r"\{\{\s*([A-Za-z0-9_.]+)\s*\}\}")
_NAME_OK = re.compile(r"^[A-Za-z0-9_.]+$")


class TemplateValueError(ValueError):
    """模板或其渲染结果非法（如占位符语法错误、JSON 结构被破坏）。"""


def lookup(context: dict[str, Any], path: str) -> Any:
    """按点路径取值；任一层缺失返回 None。"""
    cur: Any = context
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def to_text(value: Any) -> str:
    """字符串化：None → ""；bool → true/false；其余 str()。"""
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def render_text(template: str, context: dict[str, Any]) -> str:
    """渲染纯文本（请求头值）。"""

    def sub(m: re.Match[str]) -> str:
        return to_text(lookup(context, m.group(1)))

    return _VAR.sub(sub, template)


def render_url(template: str, context: dict[str, Any]) -> str:
    """渲染 URL：变量值做 URL 编码（path 段与 query 值都安全）。"""

    def sub(m: re.Match[str]) -> str:
        return quote(to_text(lookup(context, m.group(1))), safe="")

    return _VAR.sub(sub, template)


def _tokenize(template: str) -> list[tuple[str, bool]]:
    """切分为 [(文本, 是否占位符)]；占位符项只存变量名。"""
    tokens: list[tuple[str, bool]] = []
    pos = 0
    for m in _VAR.finditer(template):
        if m.start() > pos:
            tokens.append((template[pos : m.start()], False))
        tokens.append((m.group(1), True))
        pos = m.end()
    if pos < len(template):
        tokens.append((template[pos:], False))
    return tokens


def _json_scalar(value: Any) -> str:
    """整值占位的 JSON 字面量：数字不带引号、对象/数组展开、None → null。"""
    if value is None:
        return "null"
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):  # pragma: no cover —— 事件载荷均为可序列化类型
        return json.dumps(to_text(value), ensure_ascii=False)


# JSON 里「此处期待一个值」的前导字符：冒号（对象成员）、逗号/左括号（数组）、
# 左花括号后不会直接跟值，但 body 开头可能是数组/标量——由「尚无输出」兜底。
_JSON_VALUE_LEAD = {":", ",", "[", "{"}


def render_body(template: str, context: dict[str, Any]) -> str:
    """渲染请求体（自由文本 + 变量），保留值的 JSON 类型。

    不解析 JSON 语法树（用户可能写 form / 纯文本 / XML），而是按占位符所处
    位置分三类：

    ==========================  ==========  ==================================
    模板片段                     形态        渲染结果
    ==========================  ==========  ==================================
    ``"k": {{x}}`` / ``[{{x}}]`` JSON 值位   JSON 字面量：``12`` / ``null`` / ``{"a":1}``
    ``"k": "{{x}}"``            带引号占位  同 JSON 值位（引号被吃掉，类型保留）
    ``"共 {{n}} 项"``            字符串内插  转义文本
    ``n={{x}}`` / ``完成 {{n}}``  纯文本内插  文本（不套引号、不做 JSON 转义）
    ==========================  ==========  ==================================

    判定「JSON 值位」的依据：占位符之前最近的非空白字符是 ``:`` ``,`` ``[``，
    或占位符位于 body 开头。``=`` 和普通文字之后一律按纯文本——因此同一个
    模板引擎对 JSON 体和 form 体都正确，用户无需声明 body 类型。
    """
    out: list[str] = []
    in_string = False
    i = 0
    n = len(template)
    while i < n:
        ch = template[i]
        # ---------- 引号内：字符串内插 ----------
        if in_string:
            if ch == "\\" and i + 1 < n:
                out.append(template[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_string = False
                out.append(ch)
                i += 1
                continue
            m = _VAR.match(template, i)
            if m:
                out.append(json.dumps(to_text(lookup(context, m.group(1))), ensure_ascii=False)[1:-1])
                i = m.end()
                continue
            out.append(ch)
            i += 1
            continue
        # ---------- 引号外 ----------
        if ch == '"':
            m = _VAR.match(template, i + 1)  # 带引号占位："{{x}}"
            if m and m.end() < n and template[m.end()] == '"':
                out.append(_json_scalar(lookup(context, m.group(1))))
                i = m.end() + 1
                continue
            in_string = True
            out.append(ch)
            i += 1
            continue
        m = _VAR.match(template, i)
        if m:
            if _at_json_value_position(out):
                out.append(_json_scalar(lookup(context, m.group(1))))
            else:
                out.append(to_text(lookup(context, m.group(1))))
            i = m.end()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _at_json_value_position(out: list[str]) -> bool:
    """占位符之前最近的非空白输出字符是否「期待一个 JSON 值」。"""
    for chunk in reversed(out):
        stripped = chunk.rstrip()
        if not stripped:
            continue  # 整段都是空白，继续往前找
        return stripped[-1] in _JSON_VALUE_LEAD
    return True  # body 以占位符开头：视为值位（标量/对象/数组）


def validate_template(template: str) -> None:
    """校验模板语法：花括号成对且内部是合法变量名。

    单个 ``{`` / ``}``（JSON 结构本身）合法；``{{ x-y }}`` 含非法字符、
    或 ``{{name`` 缺闭合 → 报错，避免用户以为写了变量实际发出字面量。
    """
    i = 0
    n = len(template)
    while i < n:
        if template[i] != "{":
            i += 1
            continue
        if template.startswith("{{", i):
            end = template.find("}}", i + 2)
            if end == -1:
                raise TemplateValueError(f"unclosed placeholder at position {i}")
            name = template[i + 2 : end].strip()
            if not _NAME_OK.match(name):
                raise TemplateValueError(f"invalid placeholder name {name!r}")
            i = end + 2
        else:
            i += 1


def validate_templates(templates: dict[str, str]) -> None:
    for label, tpl in templates.items():
        try:
            validate_template(tpl)
        except TemplateValueError as exc:
            raise TemplateValueError(f"{label}: {exc}") from exc
