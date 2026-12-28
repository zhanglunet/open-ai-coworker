"""飞书审批表单：读懂审批定义里有哪些控件，把整理出的内容填成提交用的格式，把别人填好的读成文字。

只填看得懂的控件；必填的里有不会填的，就请本人到飞书里提，不凑合。控件格式见 docs/FEISHU.md 第 18 节。
本模块不访问网络。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime

TEXT_TYPES = ("input", "textarea")
NUMBER_TYPES = ("number", "amount")
CHOICE_TYPES = ("radio", "radioV2")
MULTI_TYPES = ("checkbox", "checkboxV2")
FILLABLE = (*TEXT_TYPES, *NUMBER_TYPES, *CHOICE_TYPES, *MULTI_TYPES, "date", "dateInterval")
IGNORED = ("text", "serialNumber")  # 说明文字和流水号，本来就不用填
FILE_TYPES = ("attachment", "attachmentV2", "image", "imageV2")
IMAGE_TYPES = ("image", "imageV2")

MAX_TEXT_CHARS = 1000
MAX_LINE_CHARS = 2000
DEFAULT_CURRENCY = "CNY"


@dataclass(frozen=True)
class Field:
    """审批定义里的一个控件。options 是 选项文字 -> 提交用的值。"""

    id: str
    name: str
    type: str
    required: bool = False
    conditional: bool = False  # 满足条件才显示，是不是必填说不准
    options: dict[str, str] = field(default_factory=dict)
    currency: str = ""

    @property
    def fillable(self) -> bool:
        return self.type in FILLABLE and (bool(self.options) or self.type not in CHOICE_TYPES + MULTI_TYPES)


def _widgets(raw) -> list[dict]:
    """form 是 JSON 字符串；读不懂抛 ValueError。"""
    try:
        items = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        items = None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("看不懂飞书返回的审批表单，请联系管理员")
    return items


def _name(value) -> str:
    return " ".join(str(value or "").split())


def _currency(item: dict) -> str:
    """币种写在定义的 value 里，文档没有给例子：认得出就用，否则按人民币，卡片上会写明。"""
    value = item.get("value")
    first = value[0] if isinstance(value, list) and value else value
    return first if isinstance(first, str) and re.fullmatch(r"[A-Z]{3}", first) else DEFAULT_CURRENCY


def parse_fields(form) -> list[Field]:
    fields = []
    for item in _widgets(form):
        kind = str(item.get("type") or "")
        if kind in IGNORED:
            continue
        options = item.get("option")
        fields.append(Field(
            str(item.get("id") or ""), _name(item.get("name")) or "（没有名称的一项）", kind,
            item.get("required") is True, bool(item.get("display_condition")),
            {_name(o["text"]): str(o["value"]) for o in options
             if isinstance(o, dict) and o.get("text") and o.get("value")} if isinstance(options, list) else {},
            _currency(item) if kind == "amount" else ""))
    return fields


def cannot_file(definition: dict, fields: list[Field]) -> str:
    """这种审批为什么不能代拟；可以则返回空串。"""
    if definition.get("status") not in (None, "ACTIVE"):
        return "这种审批已经停用"
    if any(node.get("need_approver") for node in definition.get("node_list") or []):
        return "这种审批要由你自己选审批人"
    if hard := [f.name for f in fields if f.required and not f.fillable and not f.conditional]:
        return f"这种审批有必填项我不会填（{'、'.join(hard)}）"
    return "" if any(f.fillable for f in fields) else "这种审批的表单里没有我会填的内容"


def describe_fields(fields: list[Field]) -> list[dict]:
    """给模型看的控件说明，按编号对应。"""
    kinds = {**dict.fromkeys(TEXT_TYPES, "文字"), **dict.fromkeys(NUMBER_TYPES, "数字"),
             **dict.fromkeys(CHOICE_TYPES, "单选"), **dict.fromkeys(MULTI_TYPES, "多选"),
             "date": "日期", "dateInterval": "起止日期"}
    return [{"编号": n, "名称": f.name, "类型": kinds[f.type], "必填": f.required,
             **({"选项": list(f.options)} if f.options else {})}
            for n, f in enumerate(fields, 1) if f.fillable]


# ---- 填写 ----


def _moment(text) -> tuple[datetime, bool]:
    """（时间，是否只写了日期）。"""
    text = str(text).strip()
    for form, whole_day in (("%Y-%m-%d", True), ("%Y-%m-%d %H:%M", False)):
        try:
            return datetime.strptime(text, form), whole_day
        except ValueError:
            continue
    raise ValueError("日期没有看懂")


def _iso(moment: datetime) -> str:
    return moment.astimezone().isoformat(timespec="seconds")


def _shown(moment: datetime, whole_day: bool) -> str:
    return f"{moment:%Y-%m-%d}" if whole_day else f"{moment:%Y-%m-%d %H:%M}"


def _number(value) -> float:
    try:
        number = float(str(value).replace(",", "").strip()) if not isinstance(value, bool) else math.nan
    except ValueError:
        number = math.nan
    if not math.isfinite(number):
        raise ValueError("须是数字")
    return number


def number_text(number: float) -> str:
    return str(int(number)) if number == int(number) and abs(number) < 1e15 else repr(number)


def _fill_one(item: Field, value) -> tuple[dict, str]:
    """（提交用的控件，给人看的文字）。填不了抛 ValueError，写明原因。"""
    widget = {"id": item.id, "type": item.type}
    if item.type in TEXT_TYPES:
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise ValueError("须是文字")
        text = str(value).strip()
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"最多 {MAX_TEXT_CHARS} 字")
        return {**widget, "value": " ".join(text.split()) if item.type == "input" else text}, text
    if item.type in NUMBER_TYPES:
        number = _number(value)
        extra = {"currency": item.currency} if item.type == "amount" else {}
        return {**widget, "value": number, **extra}, " ".join([number_text(number), *extra.values()])
    if item.type in CHOICE_TYPES + MULTI_TYPES:
        chosen = value if isinstance(value, list) else [value]
        chosen = list(dict.fromkeys(_name(text) for text in chosen))
        if any(text not in item.options for text in chosen) or (item.type in CHOICE_TYPES and len(chosen) != 1):
            raise ValueError(f"可选：{'、'.join(item.options)}")
        values = [item.options[text] for text in chosen]
        return {**widget, "value": values if item.type in MULTI_TYPES else values[0]}, "、".join(chosen)
    if item.type == "date":
        moment, whole_day = _moment(value)
        return {**widget, "value": _iso(moment)}, _shown(moment, whole_day)
    if not isinstance(value, dict):
        raise ValueError("要写明从哪天到哪天")
    (start, whole), (end, whole_end) = _moment(value.get("开始", "")), _moment(value.get("结束", ""))
    if end < start or whole != whole_end:
        raise ValueError("开始和结束的日期对不上")
    # 只写日期的首尾两天都算
    days = (end - start).days + 1 if whole else round((end - start).total_seconds() / 86400, 2)
    return ({**widget, "value": {"start": _iso(start), "end": _iso(end), "interval": float(days)}},
            f"{_shown(start, whole)} 到 {_shown(end, whole)}（共 {number_text(float(days))} 天）")


@dataclass(frozen=True)
class Filled:
    widgets: list[dict]
    lines: list[str]  # 给申请人核对的内容
    numbers: list[tuple[str, float]]  # （控件名称，数字），用来和原话核对


def fill(fields: list[Field], values: dict) -> Filled:
    """按 编号 -> 内容 填好。缺必填的、填得不对的抛 ValueError，一次说全。"""
    widgets, lines, numbers, problems, blank = [], [], [], [], []
    for number, item in enumerate(fields, 1):
        value = values.get(str(number)) if item.fillable else None
        if value in (None, "", [], {}):
            if item.required and not item.conditional:
                hint = f"（可选：{'、'.join(item.options)}）" if item.options else ""
                problems.append(f"「{item.name}」没有说{hint}")
            else:
                blank.append(item.name)
            continue
        try:
            widget, text = _fill_one(item, value)
        except ValueError as exc:
            problems.append(f"「{item.name}」{exc}")
            continue
        widgets.append(widget)
        lines.append(f"{item.name}：{text}")
        if item.type in NUMBER_TYPES:
            numbers.append((item.name, widget["value"]))
    if problems:
        raise ValueError("还缺内容：" + "；".join(problems))
    if not widgets:
        raise ValueError("没有可以填的内容，请把要写的内容说出来")
    if blank:
        lines.append(f"没有填的：{'、'.join(blank)}")
    return Filled(widgets, lines, numbers)


# ---- 读别人填好的 ----


@dataclass(frozen=True)
class FormFile:
    label: str  # 所在控件的名称
    name: str
    url: str
    image: bool


@dataclass(frozen=True)
class FormContent:
    lines: list[str]
    files: list[FormFile]
    unread: list[str]  # 看不懂或不给模型看的控件


def _listed(value) -> list[str]:
    items = value.split(",") if isinstance(value, str) else value if isinstance(value, list) else []
    return [item.strip() for item in items if isinstance(item, str) and item.strip()]


def _currency_of(item: dict) -> str:
    ext = item.get("ext")
    found = [item.get("currency"), ext.get("currency") if isinstance(ext, dict) else ext]
    return next((f" {c}" for c in found if isinstance(c, str) and re.fullmatch(r"[A-Z]{3}", c)), "")


def _value_text(item: dict) -> str | None:
    """一个控件的内容；None 表示读不了。人员和部门只有内部编号，不拿来充数。"""
    kind, value = str(item.get("type") or ""), item.get("value")
    if value in (None, "", [], {}):
        return "（空）"
    if kind in ("contact", "department", "connect", "address"):
        return None
    if kind == "dateInterval" and isinstance(value, dict):
        return f"{value.get('start')} 到 {value.get('end')}（{value.get('interval')} 天）"
    if isinstance(value, (str, int, float)):
        return f"{value}{_currency_of(item) if kind == 'amount' else ''}"
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        return "、".join(map(str, value))
    return None


def read_form(form) -> FormContent:
    lines, files, unread = [], [], []

    def visit(items: list, prefix: str) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            kind, label = str(item.get("type") or ""), prefix + (_name(item.get("name")) or "（没有名称的一项）")
            if kind in IGNORED:
                continue
            value = item.get("value")
            if kind in FILE_TYPES:
                urls, names = _listed(value), _listed(item.get("ext"))
                lines.append(f"{label}：{len(urls)} 个{'图片' if kind in IMAGE_TYPES else '附件'}")
                for number, url in enumerate(urls):
                    name = names[number] if len(names) == len(urls) else f"{label} 第 {number + 1} 个"
                    files.append(FormFile(label, _name(name)[:60], url, kind in IMAGE_TYPES))
            elif kind == "fieldList" and isinstance(value, list) and value:
                for row_number, row in enumerate(value, 1):
                    visit(row if isinstance(row, list) else [row], f"{label} 第 {row_number} 行 ")
            elif (text := _value_text(item)) is None:
                unread.append(label)
            else:
                lines.append(f"{label}：{text[:MAX_LINE_CHARS]}")
                if len(text) > MAX_LINE_CHARS:
                    unread.append(f"{label}（太长，只看了前 {MAX_LINE_CHARS} 字）")

    visit(_widgets(form), "")
    return FormContent(lines, files, unread)
