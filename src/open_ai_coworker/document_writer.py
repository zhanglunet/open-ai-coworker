"""把要写的内容核对成一份确定的改动，以及经批准后写进飞书。

build 从飞书现读，算出改前、改后和原内容的摘要，审批卡片据此展示；写入前用同样的输入
再 build 一次，两次不一样就说明有人改过，不写。只支持新增一行、更新一行、在文档末尾
追加文字；不删除、不清空、不改表结构、不新增选项。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .changes import ADD_RECORD, APPEND, UPDATE_RECORD
from .document_reader import (
    Table,
    Unsupported,
    cell_text,
    partial,
    read_table,
    reason,
    resolve,
    row_text,
    visible_fields,
)
from .documents import DOCX, Document
from .feishu import FeishuAdapter, FeishuError

MAX_FIELDS = 20
MAX_PARAGRAPHS = 50  # 飞书一次最多 50 个块
MAX_APPEND_CHARS = 1500
MAX_CELL_CHARS = 1000
ROW_CHARS = 500  # 卡片上用来认出是哪一行，改动的字段另外写全
TAIL_CHARS = 200

TEXT, NUMBER, SINGLE, MULTI, DATE, CHECKBOX = 1, 2, 3, 4, 5, 7
TYPE_NAMES = {TEXT: "文字", NUMBER: "数字", SINGLE: "单选", MULTI: "多选", DATE: "日期",
              CHECKBOX: "是或否"}
# 同一个 type 下还有条码、邮箱等样式，写法不同，不支持
_UI_TYPES = (None, "", "Text", "Number", "Progress", "Currency", "Rating", "SingleSelect",
             "MultiSelect", "DateTime", "Checkbox")
# 公式、查找引用、创建和修改时间等由飞书自己算，会自行变化，不算有人改过
_COMPUTED = (19, 20, 1001, 1002, 1003, 1004, 1005)

_FORBIDDEN = (91403, 1254302, 1254304, 1254306, 1770032)
_BUSY = (1254290, 1254291, 99991400)


class NothingToChange(ValueError):
    """现在的内容已经是要改成的样子。"""


@dataclass(frozen=True)
class Target:
    """要写的资料现在的样子。table 为空表示是文档，内容在 text。"""

    kind: str
    token: str
    table: Table | None = None
    text: str = ""

    @property
    def note(self) -> str:
        if self.table is not None and self.table.total > len(self.table.rows):
            return partial(self.table.total, len(self.table.rows))
        return ""


def writable_fields(fields: list[dict]) -> list[dict]:
    return [f for f in fields if f.get("type") in TYPE_NAMES and f.get("ui_type") in _UI_TYPES]


def options(field: dict) -> list[str]:
    return [option["name"] for option in (field.get("property") or {}).get("options") or []
            if option.get("name")]


def _digest(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _plain(value, name: str) -> str:
    """文字格的原文，保留换行。含链接、@ 等的不支持：整格替换会把它们变成普通文字。"""
    if value is None or isinstance(value, str):
        return value or ""
    if isinstance(value, list) and all(
        isinstance(s, dict) and isinstance(s.get("text"), str) and s.get("type") in (None, "text")
        for s in value
    ):
        return "".join(s["text"] for s in value)
    raise ValueError(f"「{name}」这一格含链接或 @，改了会丢掉，请手动修改")


def _convert(field: dict, wanted) -> object:
    """模型写的文字换成飞书要的值；不合要求的抛 ValueError，不猜。"""
    name, kind = field["field_name"], field["type"]
    if kind == MULTI:
        items = wanted if isinstance(wanted, list) else (
            [wanted] if wanted in options(field) else re.split(r"[、,，]", str(wanted)))
        chosen = list(dict.fromkeys(str(item).strip() for item in items if str(item).strip()))
    elif isinstance(wanted, bool):
        chosen = ["是" if wanted else "否"]
    elif isinstance(wanted, (str, int, float)):
        chosen = [str(wanted).strip()]
    else:
        raise ValueError(f"「{name}」的内容格式不对")
    if not chosen or not chosen[0]:
        raise ValueError(f"「{name}」没有写内容；清空一格请手动操作")
    text = chosen[0]
    if kind in (SINGLE, MULTI):
        if [item for item in chosen if item not in options(field)]:
            # 飞书会把没见过的选项直接加进表里，等于改了表结构
            raise ValueError(f"「{name}」没有这个选项，可选的有：{'、'.join(options(field)) or '（无）'}")
        return chosen if kind == MULTI else text
    if kind == NUMBER:
        digits = text.replace(",", "")
        if not re.fullmatch(r"-?[0-9]{1,15}(\.[0-9]{1,10})?", digits):
            raise ValueError(f"「{name}」要填数字")
        return float(digits) if "." in digits else int(digits)
    if kind == DATE:
        for pattern in ("%Y-%m-%d", "%Y-%m-%d %H:%M"):
            try:
                return int(datetime.strptime(text, pattern).timestamp() * 1000)
            except (ValueError, OverflowError, OSError):
                continue
        raise ValueError(f"「{name}」要填日期，如 2026-01-16")
    if kind == CHECKBOX:
        if text not in ("是", "否"):
            raise ValueError(f"「{name}」要填是或否")
        return text == "是"
    if len(text) > MAX_CELL_CHARS:
        raise ValueError(f"「{name}」超过 {MAX_CELL_CHARS} 字")
    return text


def _shown(value, field: dict) -> str:
    return value if isinstance(value, str) else cell_text(value, field["type"])


def _paragraphs(content: str) -> list[str]:
    return [line.rstrip() for line in content.splitlines() if line.strip()]


class DocumentWriter:
    def __init__(self, adapter: FeishuAdapter):
        self._adapter = adapter

    def load(self, document: Document, check: Callable[[], None]) -> Target:
        kind, token = resolve(self._adapter, document.link, check)
        check()
        if kind == DOCX:
            return Target(kind, token, text=self._adapter.document_text(token))
        return Target(kind, token, read_table(self._adapter, token, document.link, check))

    def build(
        self, document: Document, action: str, record_id: str = "", wanted: dict | None = None,
        content: str = "", check: Callable[[], None] = lambda: None,
    ) -> dict:
        """现读一遍，算出这次改动的全部内容（ChangeStore.add 的 content）。

        wanted 是字段名 -> 模型写的值。写不了时抛 ValueError，说明可以直接告诉提出人。
        """
        kind, token = resolve(self._adapter, document.link, check)
        check()
        core = {
            "action": action, "kind": kind, "token": token, "table": document.link.table,
            "record_id": record_id, "wanted": wanted or {}, "content": "",
            "values": {}, "cells": [], "row": "", "tail": "", "baseline": "",
        }
        if (kind == DOCX) != (action == APPEND):
            raise Unsupported("这份资料的类型和要做的改动对不上")
        if action == APPEND:
            return {**core, **self._build_append(token, content)}
        return {**core, **self._build_record(document, token, action, record_id, wanted or {}, check)}

    def _build_append(self, token: str, content: str) -> dict:
        paragraphs = _paragraphs(content)
        if not paragraphs:
            raise ValueError("没有要追加的内容")
        content = "\n".join(paragraphs)
        if len(paragraphs) > MAX_PARAGRAPHS or len(content) > MAX_APPEND_CHARS:
            raise ValueError(f"追加的内容超过 {MAX_PARAGRAPHS} 段或 {MAX_APPEND_CHARS} 字，请分几次写")
        text = self._adapter.document_text(token)
        return {"content": content, "tail": text.strip()[-TAIL_CHARS:], "baseline": _digest(text)}

    def _build_record(
        self, document: Document, token: str, action: str, record_id: str, wanted: dict,
        check: Callable[[], None],
    ) -> dict:
        fields = visible_fields(self._adapter, token, document.link)
        usable = {field["field_name"]: field for field in writable_fields(fields)}
        if not wanted or len(wanted) > MAX_FIELDS:
            raise ValueError(f"一次要写 1 到 {MAX_FIELDS} 个字段")
        if [name for name in wanted if name not in usable]:
            raise ValueError("要写的字段表里没有，或是不支持写的类型。可以写的有："
                             + ("、".join(usable) or "（无）"))
        values = {name: _convert(usable[name], value) for name, value in wanted.items()}
        if action == ADD_RECORD:
            cells = [{"name": name, "before": "", "after": _shown(value, usable[name])}
                     for name, value in values.items()]
            return {"values": values, "cells": cells}
        check()
        record = self._adapter.table_record(token, document.link.table, record_id)
        if record is None:
            raise ValueError("要改的那一行已经不在表里，或没有权限")
        current, cells, before = record.get("fields") or {}, [], {}
        for name in list(values):
            field, old = usable[name], current.get(name)
            if field["type"] == TEXT:
                old = _plain(old, name)
            before[name] = old
            same = (sorted(old or []) == sorted(values[name]) if field["type"] == MULTI
                    else bool(old) == values[name] if field["type"] == CHECKBOX
                    else old == values[name])
            if same:
                del values[name]
                continue
            cells.append({"name": name, "before": _shown(old, field),
                          "after": _shown(values[name], field)})
        if not values:
            raise NothingToChange("这一行已经是要改成的样子，不用写")
        # 整行都比对：别的字段变了，这次改动可能也不再合适
        stable = {f["field_name"]: cell_text(current.get(f["field_name"]), f.get("type") or 0)
                  for f in fields if f.get("type") not in _COMPUTED}
        row = row_text(current, fields)
        return {"values": values, "cells": cells, "baseline": _digest([stable, before]),
                "row": row if len(row) <= ROW_CHARS else row[:ROW_CHARS] + "…（已截断）"}

    def write(self, change: dict) -> None:
        """写入一条已批准的改动。飞书没有「没被改过才写」的条件写入，须先由调用方核对。"""
        token, table, key = change["token"], change["table"], change["client_token"]
        if change["action"] == APPEND:
            self._adapter.append_text(token, _paragraphs(change["content"]), key)
        elif change["action"] == ADD_RECORD:
            self._adapter.add_record(token, table, change["values"], key)
        elif change["action"] == UPDATE_RECORD:
            self._adapter.update_record(token, table, change["record_id"], change["values"], key)
        else:
            raise ValueError(f"未知的写入操作：{change['action']}")


def surely_not_written(exc: Exception) -> bool:
    """飞书明确拒绝了的才算没写。超时、断网、飞书内部错误都可能其实写成了。"""
    code = exc.code if isinstance(exc, FeishuError) else None
    if code is None or code in (1254002, 1254607, 1254608):
        return False
    return (code in _FORBIDDEN or 1254000 <= code < 1255000 or 1770000 <= code < 1771000
            or 99990000 <= code <= 99999999)


def failure(exc: Exception) -> str:
    """写入被拒绝的原因，可以直接告诉提出人。"""
    code = getattr(exc, "code", None)
    if code in _FORBIDDEN:
        return "AI 同事没有这份资料的编辑权限"
    if code in _BUSY:
        return "飞书正忙，请稍后重新提"
    if code == 99991672:
        return "飞书应用没有开通写入权限"
    text = reason(exc)
    return "飞书没有接受这次写入" if text.startswith("读取失败") else text
