"""PPT 和信息图的内容：核对模型给的 JSON，整理成固定的几种版式（见 making）。

模型只写内容，版式、字号、颜色都由程序定。超过上限的直接报错，不悄悄截断：少一条要点，看的人是不知道的。
"""
from __future__ import annotations

import math
import re
import unicodedata
from decimal import Decimal

from .im import strip_mentions
from .model import ModelError

SLIDES = "slides"
IMAGE = "image"
KIND_NAMES = {SLIDES: "PPT", IMAGE: "信息图"}

BULLETS, TABLE, COMPARE = "要点", "表格", "对比"
STEPS, CARDS, BARS = "流程", "要点", "条形图"

MAX_PAGES = 10
MAX_TITLE_CHARS = 30
MAX_SUBTITLE_CHARS = 50
MAX_BULLETS = 6
MAX_BULLET_CHARS = 60
MAX_COLUMNS = 5
MAX_ROWS = 7
MAX_CELL_CHARS = 30
MAX_SIDE_BULLETS = 5
MAX_ITEMS = 6
MAX_BARS = 8
MAX_ITEM_TITLE_CHARS = 14
MAX_NOTE_CHARS = 50
MAX_UNIT_CHARS = 6
MAX_VALUE_CHARS = 18
MAX_SOURCES = 5


class TooMuch(ValueError):
    """内容放不下。说明可以直接告诉提出人。"""


def _drawn(char: str) -> str:
    """一个字画成什么：空白统一成空格，看不见的和表情符号去掉，其余照留。认不出的报错，不悄悄删掉。"""
    code, category = ord(char), unicodedata.category(char)
    if char.isspace():
        return " "
    if (category in ("Cc", "Cf", "Cs") or 0x1F000 <= code <= 0x1FBFF  # 表情和图形符号
            or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF):  # 只选字形，前面的字还在
        return ""
    # 第二、三平面都是汉字，如“𠮷”；新收的字 Python 自带的字符表可能还没有
    if category in ("Co", "Cn") and not 0x20000 <= code <= 0x3FFFF:
        raise TooMuch(f"内容里有认不出的字（编号 U+{code:04X}），请换个写法")
    return char


def clean(value: object) -> str:
    """一行可以画出来的字：去掉 @、换行、控制字符和表情符号（字体里没有，会变成方框）。"""
    if not isinstance(value, str):
        raise ModelError("模型没有按要求的格式输出")
    return " ".join("".join(map(_drawn, strip_mentions(value))).split())


def _text(value: object, most: int, what: str, empty: bool = False) -> str:
    text = clean(value)
    if not text and not empty:
        raise ModelError(f"模型没有写{what}")
    if len(text) > most:
        raise TooMuch(f"{what}超过 {most} 字，版面放不下，请把内容说得更集中些")
    return text


def _list(value: object, least: int, most: int, what: str) -> list:
    if not isinstance(value, list) or len(value) < least:
        raise ModelError("模型没有按要求的格式输出")
    if len(value) > most:
        raise TooMuch(f"{what}超过 {most} 个，版面放不下，请分开做或说明只要哪些")
    return value


def _dict(value: object) -> dict:
    if not isinstance(value, dict):
        raise ModelError("模型没有按要求的格式输出")
    return value


def _sources(value: object, count: int) -> list[int]:
    if (not isinstance(value, list) or len(value) > MAX_SOURCES
            or not all(type(n) is int and 1 <= n <= count for n in value)):
        raise ModelError("模型没有按要求的格式输出")
    return sorted(set(value))


def _bullets(value: object, most: int) -> list[str]:
    return [_text(item, MAX_BULLET_CHARS, "一条要点") for item in _list(value, 1, most, "一页里的要点")]


def _side(value: object) -> dict:
    side = _dict(value)
    return {"title": _text(side.get("标题"), MAX_ITEM_TITLE_CHARS, "对比一侧的标题"),
            "bullets": _bullets(side.get("要点"), MAX_SIDE_BULLETS)}


def _page(value: object, count: int) -> dict:
    page = _dict(value)
    layout = page.get("版式")
    done = {"layout": layout, "title": _text(page.get("标题"), MAX_TITLE_CHARS, "一页的标题"),
            "sources": _sources(page.get("依据"), count)}
    if layout == BULLETS:
        return {**done, "bullets": _bullets(page.get("要点"), MAX_BULLETS)}
    if layout == COMPARE:
        return {**done, "sides": [_side(page.get("左")), _side(page.get("右"))]}
    if layout == TABLE:
        head = [_text(cell, MAX_CELL_CHARS, "表头的一格")
                for cell in _list(page.get("表头"), 2, MAX_COLUMNS, "表格的列")]
        rows = []
        for row in _list(page.get("行"), 1, MAX_ROWS, "表格的行"):
            if not isinstance(row, list) or len(row) != len(head):
                raise ModelError("模型给的表格每行的列数不一致")
            rows.append([_text(cell, MAX_CELL_CHARS, "表格的一格", empty=True) for cell in row])
        return {**done, "head": head, "rows": rows}
    raise ModelError("模型用了没有的版式")


def slides_content(plan: dict, count: int) -> dict:
    """PPT 的内容。count 是群消息条数，用来核对依据的编号。"""
    return {
        "title": _text(plan.get("标题"), MAX_TITLE_CHARS, "PPT 的标题"),
        "subtitle": _text(plan.get("副标题", ""), MAX_SUBTITLE_CHARS, "副标题", empty=True),
        "pages": [_page(page, count) for page in _list(plan.get("页"), 1, MAX_PAGES, "PPT 的正文页")],
    }


def image_content(plan: dict, count: int) -> dict:
    layout = plan.get("版式")
    done = {"layout": layout, "title": _text(plan.get("标题"), MAX_TITLE_CHARS, "图的标题"),
            "sources": _sources(plan.get("依据"), count)}
    if layout in (STEPS, CARDS):
        items = [_dict(item) for item in _list(plan.get("内容"), 2, MAX_ITEMS, "图里的项目")]
        return {**done, "items": [
            {"title": _text(item.get("标题"), MAX_ITEM_TITLE_CHARS, "一项的标题"),
             "note": _text(item.get("说明", ""), MAX_NOTE_CHARS, "一项的说明", empty=True)} for item in items]}
    if layout == BARS:
        items = []
        for item in map(_dict, _list(plan.get("内容"), 2, MAX_BARS, "图里的项目")):
            value = item.get("数值")
            if type(value) not in (int, float) or not math.isfinite(value) or abs(value) >= 1e15:
                raise ModelError("模型给的数值不是数字")
            if value < 0:
                raise TooMuch("条形图画不了负数")
            if len(number_text(value)) > MAX_VALUE_CHARS:
                raise TooMuch("数值的位数太多，图上放不下")
            items.append({"title": _text(item.get("标题"), MAX_ITEM_TITLE_CHARS, "一项的标题"), "value": value})
        if not any(item["value"] for item in items):
            raise TooMuch("数值都是 0，画不成条形图")
        return {**done, "unit": _text(plan.get("单位", ""), MAX_UNIT_CHARS, "单位", empty=True), "items": items}
    raise ModelError("模型用了没有的版式")


def number_text(value: int | float | Decimal) -> str:
    """照原来的十进制写法，不四舍五入，不带多余的 0，也不用科学计数法。"""
    text = format(value if isinstance(value, Decimal) else Decimal(repr(value)), "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) or "0"


def outline(kind: str, content: dict) -> list[str]:
    """给人看的全文，每页或每项一段。卡片据此显示，和文件里的字一字不差。"""
    if kind == IMAGE:
        lines = [f"图的标题：{content['title']}（{content['layout']}）"]
        for number, item in enumerate(content["items"], 1):
            if "value" in item:
                lines.append(f"{item['title']}：{number_text(item['value'])}{content['unit']}")
            else:
                lines.append(f"{number}. {item['title']}" + (f"：{item['note']}" if item["note"] else ""))
        return lines
    lines = ["封面：" + content["title"] + (f"\n{content['subtitle']}" if content["subtitle"] else "")]
    for number, page in enumerate(content["pages"], 2):
        text = [f"第 {number} 页 {page['title']}"]
        if page["layout"] == BULLETS:
            text += [f"· {item}" for item in page["bullets"]]
        elif page["layout"] == COMPARE:
            for side in page["sides"]:
                text += [f"【{side['title']}】", *(f"· {item}" for item in side["bullets"])]
        else:
            text += [" | ".join(row) for row in (page["head"], *page["rows"])]
        lines.append("\n".join(text))
    return lines


_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _numbers(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text)
    return [number_text(Decimal(n)) for n in _NUMBER.findall(re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text))]


def unsaid_numbers(kind: str, content: dict, said: list[str]) -> list[str]:
    """内容里有、材料里找不到的数字，请批准的人核对。换算、加总出来的都会列出，宁可多提醒。"""
    if kind == IMAGE:
        texts = [content["title"]]
        for item in content["items"]:
            texts += [item["title"], number_text(item["value"]) if "value" in item else item["note"]]
    else:
        texts = [content["title"], content["subtitle"]]
        for page in content["pages"]:
            texts.append(page["title"])
            texts += page.get("bullets", [])
            for side in page.get("sides", []):
                texts += [side["title"], *side["bullets"]]
            for row in [page.get("head", []), *page.get("rows", [])]:
                texts += row
    spoken = {n for text in said for n in _numbers(text)}
    return list(dict.fromkeys(n for text in texts for n in _numbers(text) if n not in spoken))


def text_width(text: str) -> float:
    """大约几个汉字宽。"""
    return sum(1 if unicodedata.east_asian_width(char) in "WF" else 0.56 for char in text)
