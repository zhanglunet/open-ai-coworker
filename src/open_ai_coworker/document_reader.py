"""读取档案登记过的飞书云文档和多维表格，只读，每次现读，不落盘。

读哪些由 documents 和档案决定，本模块不做授权判定。读不到时返回原因而不抛错，
让回复里能如实说明。审计只记资料名称、字数和错误码，不记正文。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, NamedTuple

from .audit import AuditLog
from .documents import DOCX, TABLE, WIKI, Document, Link
from .feishu import FeishuAdapter, FeishuError

MAX_TOTAL_CHARS = 20000  # 一次提问最多发给模型的资料字数，各份合计
MAX_RECORDS = 200  # 每张表最多读多少条记录
MAX_SCANNED = 5000  # 只给本人的行时，最多翻多少条来找
PERSON = 11  # 人员字段

_DATE_TYPES = (5, 1001, 1002)
_NO_ACCESS = (1770032, 131006, 1254302)
_NO_SCOPE = (99991672,)
_NOT_FOUND = (1770002, 1770003, 131005, 1254003, 1254004, 1254040, 1254041)


@dataclass(frozen=True)
class Reading:
    """一份资料的读取结果。error 非空表示没读到；note 说明内容不完整。"""

    document: Document
    text: str = ""
    note: str = ""
    error: str = ""
    total: int | None = None  # 表格的记录总数；文档为 None

    @property
    def is_table(self) -> bool:
        return self.total is not None


class Unsupported(ValueError):
    """登记的资料读不了，说明可以直接告诉提问人。"""


def reason(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if code in _NO_ACCESS:
        return "AI 同事没有这份资料的阅读权限"
    if code in _NO_SCOPE:
        return "飞书应用没有开通读取权限"
    if code in _NOT_FOUND:
        return "资料不存在或已删除"
    return str(exc) if isinstance(exc, Unsupported) else "读取失败，可以稍后再试"


def cell_text(value, field_type: int = 0) -> str:
    """多维表格一格的内容写成文字。认不出的写「（无法显示）」，不丢掉也不猜。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        if field_type in _DATE_TYPES:
            try:
                moment = datetime.fromtimestamp(value / 1000)
            except (ValueError, OverflowError, OSError):
                return str(value)
            return f"{moment:%Y-%m-%d}" if (moment.hour, moment.minute) == (0, 0) \
                else f"{moment:%Y-%m-%d %H:%M}"
        return str(value)
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        if all(isinstance(item, dict) and isinstance(item.get("text"), str) for item in value):
            # 一段文字可能拆成几截：先原样接起来再整理空白，不丢掉截与截之间的空格
            return " ".join("".join(
                item["text"] if item.get("link") in (None, "", item["text"])
                else f"{item['text']}（{item['link']}）" for item in value).split())
        return "、".join(cell_text(item, field_type) for item in value)
    if isinstance(value, dict):
        if "value" in value and "type" in value:  # 公式和查找引用
            return cell_text(value["value"], value["type"])
        if "link_record_ids" in value:
            count = len(value["link_record_ids"] or [])
            return f"（关联 {count} 条记录）" if count else ""
        if "link" in value and "text" in value:
            text, link = cell_text(value["text"]), cell_text(value["link"])
            return text if text == link else f"{text}（{link}）"
        for key in ("text", "full_address", "name"):
            if isinstance(value.get(key), str):
                return ("附件：" if "file_token" in value else "") + " ".join(value[key].split())
    return "（无法显示）"


class Table(NamedTuple):
    """一张表读到的内容。rows 是 (记录 ID, 一行文字)，不含整行都空的记录。"""

    fields: list[dict]
    rows: list[tuple[str, str]]
    total: int  # 记录总数，已减去读到的空行
    blank: int


def resolve(adapter: FeishuAdapter, link: Link, check: Callable[[], None]) -> tuple[str, str]:
    """链接指向的实际资料：(DOCX 或 TABLE, token)。"""
    kind, token = link.kind, link.token
    if kind == WIKI:
        kind, token = adapter.wiki_node(token)
        check()
        kind = {"bitable": TABLE}.get(kind, kind)
    if kind not in (DOCX, TABLE):
        raise Unsupported("只能读新版文档和多维表格，这份资料是别的类型")
    if kind == TABLE and not link.table:
        raise Unsupported("登记的链接没有指明数据表")
    return kind, token


def visible_fields(adapter: FeishuAdapter, app_token: str, link: Link) -> list[dict]:
    return [field for field in adapter.table_fields(app_token, link.table, link.view)
            if field.get("field_name") and not field.get("is_hidden")]


def row_text(values: dict, fields: list[dict]) -> str:
    """一条记录写成一行，空的字段不写。"""
    cells = [(field["field_name"], cell_text(values.get(field["field_name"]), field.get("type") or 0))
             for field in fields]
    return "；".join(f"{name}：{text}" for name, text in cells if text)


def read_table(
    adapter: FeishuAdapter, app_token: str, link: Link, check: Callable[[], None],
) -> Table:
    fields = visible_fields(adapter, app_token, link)
    check()
    records, total = adapter.table_records(
        app_token, link.table, link.view, [field["field_name"] for field in fields], MAX_RECORDS
    ) if fields else ([], 0)
    rows = [(record.get("record_id") or "", row_text(record.get("fields") or {}, fields))
            for record in records]
    # 表格末尾常留着空行，发给模型只会让回答变啰嗦
    kept = [row for row in rows if row[1]]
    blank = len(rows) - len(kept)
    return Table(fields, kept, total - blank, blank)


def _is_owner(value, open_id: str) -> bool:
    return bool(open_id) and isinstance(value, list) and any(
        isinstance(item, dict) and item.get("id") == open_id for item in value)


def read_own_rows(
    adapter: FeishuAdapter, app_token: str, document: Document, open_id: str, check: Callable[[], None],
) -> tuple[list[str], str]:
    """人员列里有 open_id 的行，和说明。逐行由程序核对，不靠飞书筛选；说明里不写别人有多少行。"""
    link, column = document.link, document.own_column
    fields = adapter.table_fields(app_token, link.table, link.view)
    if not any(f.get("field_name") == column and f.get("type") == PERSON for f in fields):
        raise Unsupported("登记的人员列不存在或不是人员字段，请联系管理员")
    shown = [f for f in fields if f.get("field_name") and not f.get("is_hidden")]
    names = list(dict.fromkeys([*(f["field_name"] for f in shown), column]))
    check()
    records, complete = adapter.all_records(app_token, link.table, link.view, names, MAX_SCANNED)
    rows = [text for record in records
            if _is_owner((values := record.get("fields") or {}).get(column), open_id)
            and (text := row_text(values, shown))]
    note = f"只有「{column}」是提问人本人的记录，别人的没有给你，不要推断"
    if not rows:
        note = f"没有找到「{column}」是提问人本人的记录"
    if not complete:
        note += "；表格太大，没有找完，可能不全"
    if len(rows) > MAX_RECORDS:
        note += f"；共 {len(rows)} 条，这里只有 {MAX_RECORDS} 条"
    return rows[:MAX_RECORDS], note


class DocumentReader:
    def __init__(self, connect: Callable[[], FeishuAdapter], audit: AuditLog):
        self._connect = connect
        self._audit = audit

    def read(
        self, documents: list[Document], group_id: str, actor: str,
        check: Callable[[], None] = lambda: None, asker: str = "",
    ) -> list[Reading]:
        """依次读取。check 在每一步读取前核对授权，抛错则停止。

        asker 是提问人的 open_id，只给本人的行时用来筛选；不给则一行也没有。谁能问哪份由调用方判定。
        """
        readings = []
        for document in documents:
            check()
            code = ""
            try:
                reading = self._read(document, check, asker)
            except (FeishuError, OSError, ValueError) as exc:
                check()  # 授权已收回的，停止而不是当作读取失败
                reading = Reading(document, error=reason(exc))
                code = getattr(exc, "code", None) or type(exc).__name__
                print(f"[document] 没有读到资料「{document.name}」：{exc}", file=sys.stderr)
            self._audit.append(
                actor, "document.read", document.name,
                f"group={group_id} " + (f"error={code}" if code else f"chars={len(reading.text)}")
                + (f" asker={asker or '-'}" if document.restricted else ""),
                via="auto")
            readings.append(reading)
        return _fit(readings)

    def _read(self, document: Document, check: Callable[[], None], asker: str) -> Reading:
        adapter, link = self._connect(), document.link
        kind, token = resolve(adapter, link, check)
        if document.own_column and kind != TABLE:  # 知识库链接要到这里才知道指向什么
            raise Unsupported("登记了只给本人的行，但这份资料不是多维表格，请联系管理员")
        if kind == DOCX:
            text = adapter.document_text(token).strip()
            return Reading(document, text, "" if text else "文档里没有文字")
        if document.own_column:
            rows, note = read_own_rows(adapter, token, document, asker, check)
            return Reading(document, "\n".join(rows), note, total=len(rows))
        table = read_table(adapter, token, link, check)
        if table.rows:
            note = partial(table.total, len(table.rows)) if table.total > len(table.rows) else ""
        elif table.blank:
            note = "读到的都是空行，没有内容"
        else:
            # 开了高级权限而应用没有权限时，飞书可能返回成功但没有数据
            note = "没有读到记录：可能是空表，也可能是 AI 同事没有这张表的权限"
        return Reading(document, "\n".join(text for _, text in table.rows), note, total=table.total)


def partial(total: int, shown: int) -> str:
    return f"共 {total} 条记录，这里只有 {shown} 条"


def _fit(readings: list[Reading]) -> list[Reading]:
    """合计不超过上限：短的全留，剩下的额度由长的平分。表格只在两条记录之间截断。"""
    left, fitted = MAX_TOTAL_CHARS, {}
    order = sorted(range(len(readings)), key=lambda i: len(readings[i].text))
    for done, i in enumerate(order):
        reading, limit = readings[i], left // (len(order) - done)
        if len(reading.text) > limit:
            text = reading.text[:limit]
            if reading.is_table:
                text = text.rpartition("\n")[0]  # 半条记录会让缺的字段看上去是空的
                shown = partial(reading.total, len(text.splitlines()))
                # 「只有本人的记录」这类说明要留着
                note = f"{reading.note}；{shown}" if reading.document.own_column else shown
            else:
                note = f"全文 {len(reading.text)} 字，这里只有开头 {len(text)} 字"
            reading = replace(reading, text=text, note=note)
        left -= len(reading.text)
        fitted[i] = reading
    return [fitted[i] for i in range(len(readings))]


def summarize(readings: list[Reading], unknown_links: int = 0) -> str:
    """给审批人看的一行说明，不含正文。"""
    parts = ["、".join(f"「{r.document.name}」" + (
        "（只有提问人本人的行）" if r.document.own_column else "（只读到一部分或为空）" if r.note else "")
                      for r in readings if not r.error)]
    if failed := "、".join(f"「{r.document.name}」" for r in readings if r.error):
        parts.append(f"没有读到：{failed}")
    if unknown_links:
        parts.append(f"问题里有 {unknown_links} 个链接没有登记给本群，没有打开")
    return "；".join(part for part in parts if part)
