"""PPT 和信息图的提议：群成员 @ 机器人提出，直属上级看过文件批准后才发到群里。

存 works.json，按消息 ID 去重：pending → approved → sending → done。请求飞书发送之前先落盘为 sending，
中断或重复触发都不会发两次。只存文字内容和文件的摘要，不存文件：同样的内容每次生成的文件相同，发之前重新
生成并核对。办完、没获批或过期后内容随即删掉，只留标题和结果。流程见 making，审批见 approvals。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .storage import file_lock, write_json
from .work_content import IMAGE, SLIDES

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
SENDING = "sending"
DONE = "done"
FAILED = "failed"  # 确定没有发
UNKNOWN = "unknown"  # 发出了请求，但不知道发成没有
EXPIRED = "expired"

STATUS_NAMES = {
    PENDING: "等上级批准", APPROVED: "已批准，还没发", REJECTED: "没有获批", SENDING: "正在发送",
    DONE: "已发到群里", FAILED: "没有发成功", UNKNOWN: "不知道发成没有", EXPIRED: "过期没有批准",
}

KEEP_PENDING_SECONDS = 24 * 3600  # 和卡片的有效期一样
MAX_PENDING_PER_GROUP = 5

# 送审后不再改动的部分，卡片和摘要都据此生成
FIXED_KEYS = ("id", "uuid", "message_id", "group_id", "requester_open_id", "kind", "title", "request",
              "content", "footer", "notes", "sources", "filename", "sha256")
_PRIVATE = {"request": "", "content": {}, "notes": [], "sources": []}

_POLITE = r"(?:请|麻烦)?(?:你|帮我|帮忙|帮|替我|给我)*(?:再)?"
_MAKE = r"(?:制作|生成|整理|做|画|出|写|弄)(?:成|出)?(?:一下|一份|一个|一张|一套|个|份|张|套)?\s*"
_TURN = r"(?:做成|整理成|生成|写成|画成|变成|改成|转成)(?:一份|一个|一张|一套|个|份|张|套)?\s*"
_WHAT = {
    SLIDES: r"(?:\d{1,2}\s*页(?:的|左右的)?\s*)?(?:PPT|幻灯片|演示文稿)",
    IMAGE: r"(?:信息图|流程图|条形图|柱状图|图片|图)",
}
_END = r"[\s。.!！]*"
_PATTERNS = [(kind, re.compile(pattern, re.DOTALL | re.IGNORECASE)) for kind, what in _WHAT.items() for pattern in (
    _POLITE + _MAKE + what + r"\s*[：:，,\n].*\S.*",
    _POLITE + r"把.{1,200}?" + _TURN + what + r"(?:\s*[：:，,\n].*|" + _END + ")",
    _POLITE + "(?:" + _MAKE + "|" + _TURN + ")" + what + _END,
)]


def parse_request(text: str) -> str | None:
    """「做 PPT：……」「把上面说的做成 PPT」「做信息图：……」：要做哪一种；其余返回 None，当普通提问。

    只按固定说法识别，不调用模型。
    """
    text = text.strip()
    if re.search(r"(?:[?？]|吗)$", text) and not re.search(r"[：:\n]", text):
        return None
    return next((kind for kind, pattern in _PATTERNS if pattern.fullmatch(text)), None)


class WorkStore:
    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("PPT 和图片的提议文件格式错误：应为列表")
        return data

    @staticmethod
    def _find(items: list[dict], item_id: str) -> dict:
        for item in items:
            if item["id"] == item_id:
                return item
        raise KeyError(f"没有这份 PPT 或图片: {item_id}")

    def sending(self):
        """请求飞书期间持有，也让重启后的清点等正在发送的办完。"""
        return file_lock(self.path, suffix=".send.lock")

    def list(self, status: str | None = None) -> list[dict]:
        return [w for w in self._load() if status in (None, w["status"])]

    def get(self, item_id: str) -> dict:
        return self._find(self._load(), item_id)

    def find_message(self, message_id: str) -> dict | None:
        return next((w for w in self._load() if w["message_id"] == message_id), None)

    def _expire(self, items: list[dict]) -> bool:
        old = [w for w in items if w["status"] == PENDING and self._clock()
               - datetime.fromisoformat(w["created_at"]).timestamp() > KEEP_PENDING_SECONDS]
        for item in old:
            item.update(_PRIVATE, status=EXPIRED, finished_at=utc_now_iso())
        return bool(old)

    def purge(self) -> None:
        """没人批准的，过期后删掉内容。"""
        if not self.path.exists():
            return
        with file_lock(self.path):
            items = self._load()
            if self._expire(items):
                write_json(self.path, items)

    def add(self, content: dict) -> dict:
        """记下一份待批准的。同一条消息已有的原样返回。"""
        item = {
            **content, "id": uuid.uuid4().hex[:12],
            "uuid": str(uuid.uuid4()),  # 飞书据此识别重复发送
            "created_at": utc_now_iso(), "status": PENDING, "decided_at": None, "decided_by": "",
            "finished_at": None, "reason": "",
        }
        if missing := [key for key in FIXED_KEYS if key not in item]:
            raise ValueError(f"PPT 或图片的提议缺少内容：{missing}")
        with file_lock(self.path):
            items = self._load()
            self._expire(items)
            for old in items:
                if old["message_id"] == item["message_id"]:
                    return old
            if sum(w["status"] == PENDING and w["group_id"] == item["group_id"] for w in items) >= MAX_PENDING_PER_GROUP:
                raise ValueError("这个群还有几份在等批准，请先等那些处理完")
            items.append(item)
            write_json(self.path, items)
        self._record("work.propose", item, f"message={item['message_id']}", via="feishu_message", auth=VERIFIED)
        return item

    def _move(self, item_id: str, expected: tuple[str, ...], **update) -> dict:
        with file_lock(self.path):
            items = self._load()
            item = self._find(items, item_id)
            if item["status"] not in expected:
                raise ValueError(f"这一份现在的状态是「{STATUS_NAMES[item['status']]}」")
            item.update(update)
            write_json(self.path, items)
        return item

    def _record(self, action: str, item: dict, detail: str = "", actor: str = "", **identity) -> None:
        """内容不进审计，只记文件的摘要。"""
        self.audit.append(
            actor or item["requester"] or item["requester_open_id"], action, item["id"],
            f"kind={item['kind']} group={item['group_id']} sha256={item['sha256'][:16]} {detail}".rstrip(), **identity)

    def decide(self, item_id: str, approved: bool, actor: str, **identity) -> dict:
        """只改状态，不调飞书。"""
        update = {"status": APPROVED} if approved else {**_PRIVATE, "status": REJECTED, "finished_at": utc_now_iso()}
        item = self._move(item_id, (PENDING,), decided_at=utc_now_iso(), decided_by=actor, **update)
        self._record("work.approve" if approved else "work.reject", item, actor=actor, **identity)
        return item

    def begin(self, item_id: str) -> dict:
        """即将请求飞书发送。落盘之后才能发；同一份只能成功一次。"""
        return self._move(item_id, (APPROVED,), status=SENDING)

    def finish(self, item_id: str, status: str, reason: str = "") -> dict:
        item = self._move(item_id, (APPROVED, SENDING), **_PRIVATE, status=status, reason=reason,
                          finished_at=utc_now_iso())
        self._record("work.send", item, f"status={status}", via="auto")
        return item

    def recover(self) -> list[dict]:
        """清点上次中断时没发完的，返回这些。不自动续办。"""
        self.purge()
        with self.sending():
            return [
                self.finish(w["id"], FAILED, "批准后服务中断") if w["status"] == APPROVED
                else self.finish(w["id"], UNKNOWN, "发送的时候服务中断")
                for w in self._load() if w["status"] in (APPROVED, SENDING)]
