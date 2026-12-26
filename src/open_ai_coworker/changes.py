"""写多维表格和云文档的提议：群成员 @ 机器人提出，直属上级批准后才写入。

提议存 changes.json，按消息 ID 去重；每条写明写到哪份资料、改前和改后的内容，批准的
就是这一份。状态：pending → approved → writing → done，其余见下。开始写之前先落盘为
writing，所以中断或重复触发都不会写第二次；写没写成说不准时记为 unknown，由人去看。
审批见 approvals，读写飞书见 document_writer，流程见 writing。
"""
from __future__ import annotations

import difflib
import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .storage import file_lock, write_json

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
WRITING = "writing"
DONE = "done"
FAILED = "failed"  # 确定没有写入
UNKNOWN = "unknown"  # 发出了请求，但不知道写没写成
CONFLICT = "conflict"  # 批准后发现原内容已被改过，没有写入，已另建一条重新送审

ADD_RECORD = "add_record"
UPDATE_RECORD = "update_record"
APPEND = "append"

# 一天内最多这么多条待审提议，防止有人刷屏给上级发卡片
MAX_PENDING_PER_DAY = 20

# 提出之后不再改动的部分，审批卡片和摘要都据此生成
FIXED_KEYS = (
    "id", "client_token", "message_id", "group_id", "requester_open_id", "requester", "request",
    "document", "url", "action", "kind", "token", "table", "record_id", "wanted", "content",
    "values", "cells", "row", "tail", "baseline",
)

_POLITE = r"(?:请|麻烦)?(?:你|帮我|帮忙)?"
_VERB = r"(?:写|填写?|更新|修改|新增|追加|补充|登记|记录?|添加)"
_NAME = r"「(?P<name>[^「」\n]+)」"
_REQUESTS = (
    re.compile(_POLITE + _VERB + r"(?:入|到|进)?\s*" + _NAME + r"(?P<rest>.*)", re.DOTALL),
    re.compile(_POLITE + r"在\s*" + _NAME + r"\s*(?:里面?|中|上)?\s*" + _VERB + r"(?P<rest>.*)",
               re.DOTALL),
    re.compile(r"(?P<rest>.+)" + _VERB + r"(?:入|到|进)\s*" + _NAME + r"[\s。.!！]*", re.DOTALL),
)
# 「更新「需求表」了吗」是在提问，不是要求写入
_QUESTION = re.compile(r"[了吗没]|.*[?？吗]\s*$", re.DOTALL)
# 「一条：」这样带冒号的开头只是引出内容，不算原话；没有冒号的分不清，按原话算
_LEAD = re.compile(r"\s*(?:(?:一[条段行句])?\s*(?:内容)?\s*[:：]|[,，])?\s*")


def _match(text: str) -> tuple[int, re.Match] | None:
    """对上的是第几种说法，以及匹配结果。"""
    text = text.strip()
    for index, pattern in enumerate(_REQUESTS):
        match = pattern.fullmatch(text)
        if match is not None and match["rest"].strip(" \t\r\n:：,，。"):
            return None if _QUESTION.match(match["rest"].strip()) else (index, match)
    return None


def parse_request(text: str) -> str | None:
    """识别「更新「需求表」：……」这类要求，返回资料名称；不是则返回 None。

    只按固定说法识别，不调用模型。名称是否登记、能不能写由调用方判断。
    """
    found = _match(text)
    return found[1]["name"].strip() if found else None


def is_explicit(text: str) -> bool:
    """是否明确要写进某份资料。

    「写「周报」的开头」也符合 parse_request，却多半是请它起草文字。资料没授权写时，
    只有明确的才直接回绝，其余当普通提问，免得挡住正常的问题。
    """
    found = _match(text)
    if found is None:
        return False
    index, match = found
    rest = match["rest"].strip()
    if index == 2:  # 「把……更新到「需求表」」
        return bool(re.match(r"(?:请|麻烦)?(?:你|帮我|帮忙)?(?:把|将)", rest)
                    or re.search(r"[,，。:：\n]", rest))
    if index == 1:  # 「在「需求表」里新增一条：……」
        return bool(re.match(r"一[条段行句]|[:：]", rest))
    before = text.strip()[:match.start("name")]
    return rest[0] in ":：" or (bool(re.search(r"[入到进]\s*「$", before)) and rest[0] != "的")


def _plain(text: str) -> str:
    """比对用：去掉空白和首尾标点。"""
    return re.sub(r"\s+", "", text).strip("。.!！;；,，")


def wording_note(request: str, content: str) -> str:
    """要追加的文字和群成员的原话有什么不同；一致则为空。

    由程序比对，不靠模型自己说。只忽略空白、换行和首尾标点。
    """
    found = _match(request)
    said = found[1]["rest"] if found else request
    said, content = _plain(said[_LEAD.match(said).end():]), _plain(content)
    if said == content:
        return ""
    pieces = []
    for tag, a, b, c, d in difflib.SequenceMatcher(None, said, content, False).get_opcodes():
        if tag == "insert":
            pieces.append(f"多了「{content[c:d]}」")
        elif tag == "delete":
            pieces.append(f"少了「{said[a:b]}」")
        elif tag == "replace":
            pieces.append(f"「{said[a:b]}」写成了「{content[c:d]}」")
    detail = "，".join(pieces)
    if len(pieces) > 3 or len(detail) > 120:  # 改得多时逐处列出反而看不清
        detail = "改动较多"
    return f"注意：要追加的内容和群成员的原话不同（{detail}），请对照上面的原文核对"


class ChangeStore:
    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("写入提议文件格式错误：应为列表")
        return data

    @staticmethod
    def _find(changes: list[dict], change_id: str) -> dict:
        for change in changes:
            if change["id"] == change_id:
                return change
        raise KeyError(f"写入提议不存在: {change_id}")

    def writing(self):
        """写飞书期间持有：同一时刻只写一条，也让重启后的清点等正在写的写完。"""
        return file_lock(self.path, suffix=".write.lock")

    def list(self, status: str | None = None) -> list[dict]:
        return [c for c in self._load() if status is None or c["status"] == status]

    def get(self, change_id: str) -> dict:
        return self._find(self._load(), change_id)

    def find_message(self, message_id: str) -> dict | None:
        """某条消息提出的、最近一次的提议；因内容被改过而作废的不算。"""
        return next((c for c in reversed(self._load())
                     if c["message_id"] == message_id and c["status"] != CONFLICT), None)

    def add(self, source: dict, content: dict) -> dict:
        """记下一条待审提议。source 是谁在哪提出的、写到哪份资料，content 由 document_writer 给出。

        同一条消息已有提议时原样返回。
        """
        change = {
            "id": uuid.uuid4().hex[:12],
            "client_token": str(uuid.uuid4()),  # 飞书据此识别重复请求
            **source, **content,
            "created_at": utc_now_iso(), "status": PENDING,
            "decided_by": None, "decided_at": None, "finished_at": None, "reason": "",
        }
        if missing := [key for key in FIXED_KEYS if key not in change]:
            raise ValueError(f"写入提议缺少内容：{missing}")
        with file_lock(self.path):
            changes = self._load()
            for old in changes:
                if old["message_id"] == change["message_id"] and old["status"] != CONFLICT:
                    return old
            recent = sum(c["status"] == PENDING and self._age(c) < 86400 for c in changes)
            if recent >= MAX_PENDING_PER_DAY:
                raise ValueError("待审批的写入太多，请等上级处理后再提")
            changes.append(change)
            write_json(self.path, changes)
        self.audit.append(
            change["requester"] or change["requester_open_id"], "change.propose", change["id"],
            f"group={change['group_id']} document={change['document']} action={change['action']} "
            f"message={change['message_id']}", via="feishu_message", auth=VERIFIED)
        return change

    def _age(self, change: dict) -> float:
        return self._clock() - datetime.fromisoformat(change["created_at"]).timestamp()

    def _move(self, change_id: str, expected: tuple[str, ...], **update) -> dict:
        with file_lock(self.path):
            changes = self._load()
            change = self._find(changes, change_id)
            if change["status"] not in expected:
                raise ValueError(f"写入提议 {change_id} 已是 {change['status']}")
            change.update(update)
            write_json(self.path, changes)
        return change

    def decide(self, change_id: str, approved: bool, actor: str, **identity) -> dict:
        """裁决一条提议，只改状态，不写飞书。identity 原样写入审计。"""
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        change = self._move(change_id, (PENDING,), status=APPROVED if approved else REJECTED,
                            decided_by=actor, decided_at=utc_now_iso())
        self.audit.append(
            actor, "change.approve" if approved else "change.reject", change_id,
            f"group={change['group_id']} document={change['document']} action={change['action']}",
            **identity)
        return change

    def begin(self, change_id: str) -> dict:
        """即将发出写入请求。落盘之后才能发；同一条只能成功一次。"""
        return self._move(change_id, (APPROVED,), status=WRITING)

    def finish(self, change_id: str, status: str, reason: str = "") -> dict:
        change = self._move(change_id, (APPROVED, WRITING), status=status, reason=reason,
                            finished_at=utc_now_iso())
        # reason 是固定文案或字段名、可选值，仍不记进审计，用 change list 看
        self.audit.append(change["decided_by"], "change.write", change_id,
                          f"document={change['document']} action={change['action']} status={status}",
                          via="auto")
        return change

    def recover(self) -> list[dict]:
        """清点上次中断时没写完的，返回这些提议。不自动续写：批准已隔了一段时间。"""
        with self.writing():
            return [
                self.finish(c["id"], UNKNOWN, "写入时服务中断，不知道有没有写成") if c["status"] == WRITING
                else self.finish(c["id"], FAILED, "批准后服务中断，没有写入")
                for c in self._load() if c["status"] in (APPROVED, WRITING)]
