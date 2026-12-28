"""代拟的审批单：群成员 @ 机器人提出，申请人本人在卡片上确认后才以本人名义提交。

存 filings.json，按消息 ID 去重：pending → approved → sending → done。请求飞书之前先落盘为 sending，
所以中断或重复触发都不会提交第二张。审批内容常含金额和人事信息：办完、不提交或过期后，内容随即从
本程序的记录里删掉，只留是哪种审批、谁提的和结果。流程见 applying，确认见 approvals。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Collection
from urllib.parse import unquote

from .audit import VERIFIED, AuditLog, utc_now_iso
from .storage import file_lock, write_json

# 要求的种类
LIST = "list"
SHOW = "show"
FILE = "file"

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
SENDING = "sending"
DONE = "done"
FAILED = "failed"  # 确定没有提交
UNKNOWN = "unknown"  # 发出了请求，但不知道提交了没有
EXPIRED = "expired"

STATUS_NAMES = {
    PENDING: "等申请人确认", APPROVED: "已确认，还没提交", REJECTED: "申请人没有提交", SENDING: "正在提交",
    DONE: "已提交", FAILED: "没有提交成功", UNKNOWN: "不知道提交了没有", EXPIRED: "过期没有确认",
}

KEEP_PENDING_SECONDS = 24 * 3600  # 和卡片的有效期一样
MAX_PENDING_PER_PERSON = 5

# 送给申请人确认后不再改动的部分，卡片和摘要都据此生成
FIXED_KEYS = ("id", "uuid", "message_id", "group_id", "requester_open_id", "type", "code", "form_digest",
              "request", "widgets", "lines", "notes")
_PRIVATE = {"request": "", "widgets": [], "lines": [], "notes": []}

_POLITE = r"(?:请|麻烦)?(?:你|帮我|帮忙|替我|给我)*"
_FILE = (
    re.compile(_POLITE + r"(?:提交|提|发起|代拟|拟|起草|填|写)(?:一下|一个|一张|一份|个|张|份)?\s*审批单?\s*"
               r"「(?P<name>[^「」]+)」.*", re.DOTALL),
    re.compile(_POLITE + r"(?:提交|提|发起|代拟|拟|起草|填|写)(?:一下|一个|一张|一份|个|张|份)?\s*"
               r"「?(?P<name>[^「」\s，。：:,]{1,30}?)」?\s*(?:的)?审批单?(?:\s*[：:，,。\n].*|\s*)", re.DOTALL),
    re.compile(_POLITE + r"(?:提交|提|发起|代拟|拟|起草)(?:一下|一个|一张|一份|个|张|份)?\s*审批单?\s*[：:].+", re.DOTALL),
)
_QUESTION = re.compile(r".*(?:[?？]|吗|了没)\s*", re.DOTALL)
_WHERE = r"(?:的)?(?:进度|状态|到哪(?:一步)?了?|到谁(?:那)?了|怎么样了|批了(?:吗|没有?)?)?"
_END = r"[\s?？。.!！]*"
_LIST = re.compile(_POLITE + r"(?:查|看|查看|查询)?(?:一下)?我(?:提交|提|发起)?的审批单?" + _WHERE + _END
                   + r"|" + _POLITE + r"(?:查|看|查看|查询)(?:一下)?审批单?(?:的)?(?:进度|状态)?" + _END
                   + r"|审批进度" + _END)
_CODE = r"[A-Za-z0-9][A-Za-z0-9-]{5,63}"
_SHOW = re.compile(_POLITE + r"(?:查|看|查看|查询)?(?:一下)?审批单?(?:进度|状态)?\s*[：:#＃]?\s*"
                   r"(?:(?P<code>" + _CODE + r")|(?P<url>https://\S+?))\s*" + _WHERE + _END)
_URL_CODE = re.compile(r"[?&#/](?:instanceCode|instanceId|instance_code|instance_id)=(" + _CODE + r")", re.IGNORECASE)


def parse_request(text: str, names: Collection[str]) -> tuple[str, str] | None:
    """「我的审批」「审批 202601070001 到哪了」「提交审批「请假」：……」：(种类, 编号或审批名称)。

    names 是本群能用的审批。只按固定说法识别，不调用模型；其余返回 None，当普通提问。没有登记的名称
    只有用「」写明时才算，免得把别的话当成要求。
    """
    text = text.strip()
    if _LIST.fullmatch(text):
        return LIST, ""
    if match := _SHOW.fullmatch(text):
        if match["code"]:
            # 纯字母的多半是普通的话，不是编号
            return (SHOW, match["code"]) if re.search(r"\d", match["code"]) else None
        found = _URL_CODE.search(unquote(match["url"]))
        return (SHOW, found[1]) if found else None
    if _QUESTION.fullmatch(text):
        return None
    for pattern in _FILE:
        if match := pattern.fullmatch(text):
            name = (match.groupdict().get("name") or "").strip()
            if not name or name in names or f"「{name}」" in text:
                return FILE, name
    return None


def widgets_digest(widgets: list[dict]) -> str:
    return hashlib.sha256(json.dumps(widgets, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class FilingStore:
    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("审批单文件格式错误：应为列表")
        return data

    @staticmethod
    def _find(items: list[dict], item_id: str) -> dict:
        for item in items:
            if item["id"] == item_id:
                return item
        raise KeyError(f"审批单不存在: {item_id}")

    def sending(self):
        """请求飞书期间持有：同一时刻只提交一张，也让重启后的清点等正在提交的办完。"""
        return file_lock(self.path, suffix=".send.lock")

    def list(self, status: str | None = None) -> list[dict]:
        return [f for f in self._load() if status in (None, f["status"])]

    def get(self, item_id: str) -> dict:
        return self._find(self._load(), item_id)

    def find_message(self, message_id: str) -> dict | None:
        return next((f for f in self._load() if f["message_id"] == message_id), None)

    def _age(self, item: dict) -> float:
        return self._clock() - datetime.fromisoformat(item["created_at"]).timestamp()

    def _expire(self, items: list[dict]) -> bool:
        old = [f for f in items if f["status"] == PENDING and self._age(f) > KEEP_PENDING_SECONDS]
        for item in old:
            item.update(_PRIVATE, status=EXPIRED, finished_at=utc_now_iso())
        return bool(old)

    def purge(self) -> None:
        """没人确认的，过期后删掉内容。"""
        with file_lock(self.path):
            items = self._load()
            if self._expire(items):
                write_json(self.path, items)

    def add(self, content: dict) -> dict:
        """记下一张待确认的。同一条消息已有的原样返回。"""
        item = {
            **content, "id": uuid.uuid4().hex[:12],
            "uuid": str(uuid.uuid4()),  # 飞书据此识别重复提交，也能用它查有没有提交成功
            "created_at": utc_now_iso(), "status": PENDING, "decided_at": None, "finished_at": None,
            "reason": "", "instance_code": "", "serial": "",
            "content_digest": widgets_digest(content["widgets"]),
        }
        with file_lock(self.path):
            items = self._load()
            self._expire(items)
            for old in items:
                if old["message_id"] == item["message_id"]:
                    return old
            mine = [f for f in items if f["requester_open_id"] == item["requester_open_id"]]
            if sum(f["status"] == PENDING for f in mine) >= MAX_PENDING_PER_PERSON:
                raise ValueError("你还有几张审批单没有确认，请先处理那些卡片")
            if same := [f for f in mine if (f["code"], f["content_digest"]) == (item["code"], item["content_digest"])
                        and f["status"] in (PENDING, APPROVED, SENDING, DONE, UNKNOWN) and self._age(f) < 86400]:
                item["notes"] = [*item["notes"], "注意：24 小时内已经拟过一张内容完全相同的"
                                 f"（{STATUS_NAMES[same[-1]['status']]}），请确认不是重复"]
            if missing := [key for key in FIXED_KEYS if key not in item]:
                raise ValueError(f"审批单缺少内容：{missing}")
            items.append(item)
            write_json(self.path, items)
        self._record("filing.propose", item, f"message={item['message_id']}", via="feishu_message", auth=VERIFIED)
        return item

    def _move(self, item_id: str, expected: tuple[str, ...], **update) -> dict:
        with file_lock(self.path):
            items = self._load()
            item = self._find(items, item_id)
            if item["status"] not in expected:
                raise ValueError(f"这张审批单现在的状态是「{STATUS_NAMES[item['status']]}」")
            item.update(update)
            write_json(self.path, items)
        return item

    def _record(self, action: str, item: dict, detail: str = "", **identity) -> None:
        """表单内容不进审计。"""
        self.audit.append(item["requester"] or item["requester_open_id"], action, item["id"],
                          f"type={item['type']} group={item['group_id']} {detail}".rstrip(), **identity)

    def decide(self, item_id: str, approved: bool, actor: str, **identity) -> dict:
        """申请人确认提交，或不提交。只改状态，不调飞书。"""
        update = {"status": APPROVED} if approved else {**_PRIVATE, "status": REJECTED, "finished_at": utc_now_iso()}
        item = self._move(item_id, (PENDING,), decided_at=utc_now_iso(), **update)
        self._record("filing.confirm" if approved else "filing.decline", item, **identity)
        return item

    def begin(self, item_id: str) -> dict:
        """即将请求飞书。落盘之后才能发；同一张只能成功一次。"""
        return self._move(item_id, (APPROVED,), status=SENDING)

    def finish(self, item_id: str, status: str, reason: str = "", instance_code: str = "", serial: str = "") -> dict:
        item = self._move(item_id, (APPROVED, SENDING), **_PRIVATE, status=status, reason=reason,
                          instance_code=instance_code, serial=serial, finished_at=utc_now_iso())
        self._record("filing.submit", item, f"status={status} instance={instance_code or '-'}", via="auto")
        return item

    def recover(self) -> list[dict]:
        """清点上次中断时没提交完的，返回这些。不自动续办。"""
        self.purge()
        with self.sending():
            return [
                self.finish(f["id"], FAILED, "确认后服务中断") if f["status"] == APPROVED
                else self.finish(f["id"], UNKNOWN, "提交的时候服务中断")
                for f in self._load() if f["status"] in (APPROVED, SENDING)]
