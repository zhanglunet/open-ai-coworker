"""会议的提议和状态：群成员 @ 机器人提出，直属上级批准后才约，改期和取消也一样。

提议存 meetings.json，按消息 ID 去重。约会议的一条就代表这个会议：
（choosing →）pending → approved → sending → open，之后可能 cancelled 或 gone；
改期、取消各另记一条，写明是哪个会议，办成后为 done，并更新会议那一条。
请求飞书之前先落盘为 sending，所以中断或重复触发都不会约第二个。
流程见 booking，审批见 approvals。定时任务（schedules）是另一回事。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .storage import file_lock, write_json

CREATE = "create"
MOVE = "move"
CANCEL = "cancel"
# 下面三种只回答提出人，不产生提议
CHOOSE = "choose"
QUERY = "query"
LIST = "list"

ACTION_NAMES = {CREATE: "约会议", MOVE: "改期", CANCEL: "取消"}

CHOOSING = "choosing"  # 给了几个时间，等提出人选
PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
REPLACED = "replaced"  # 同一个会议又提了新的改期或取消
SENDING = "sending"
OPEN = "open"  # 已约好
DONE = "done"  # 改期或取消已办成
CANCELLED = "cancelled"
GONE = "gone"  # 在飞书里已经没有了
FAILED = "failed"  # 确定没有办成
UNKNOWN = "unknown"  # 发出了请求，但不知道办没办成

STATUS_NAMES = {
    CHOOSING: "等提出人选时间", PENDING: "等上级批准", APPROVED: "已批准，还没办", REJECTED: "没有获批",
    REPLACED: "已被新的要求取代", SENDING: "正在办", OPEN: "已约好", DONE: "已办成", CANCELLED: "已取消",
    GONE: "已在飞书里删除", FAILED: "没有办成", UNKNOWN: "不知道办没办成",
}

MAX_PENDING_PER_DAY = 20  # 防止有人刷屏给上级发卡片
MAX_OPTIONS = 5
MAX_OPTIONS_PER_DAY = 2
SLOT_SECONDS = 1800  # 可选时间从整点或半点开始
WORK_HOURS = (9, 18)
MAX_RANGE_DAYS = 14  # 飞书一次最多查两周的忙闲

# 送审之后不再改动的部分，审批卡片和摘要都据此生成
FIXED_KEYS = (
    "id", "action", "number", "meeting_id", "client_token", "message_id", "group_id",
    "requester_open_id", "requester", "request", "title", "description", "attendees", "guests",
    "start", "end", "before", "busy", "unseen", "notes",
)

_POLITE = r"(?:请|麻烦)?(?:你|帮我|帮忙)?"
_MEETING = r"(?:一个|一场|一次|个|场|次)?(?:视频|线上)?(?:会议|日程|会)(?!议?(?:室|纪要|记录|材料)|[前后上中里])"
_CREATE = (
    re.compile(_POLITE + r"(?:约|预约|安排|新建|创建|建)" + _MEETING + r".*", re.DOTALL),
    re.compile(_POLITE + r"(?:我)?(?:和|跟|与|给|叫上|拉上).{1,80}?(?:约|安排)" + _MEETING + r".*", re.DOTALL),
    re.compile(_POLITE + r"把.+(?:约成|建成|安排成)" + _MEETING + r"[\s。.!！]*", re.DOTALL),
)
_QUERY = (
    re.compile(_POLITE + r"(?:查|看)(?:一下|查|看)?(?:忙闲|空闲时间|空闲).+", re.DOTALL),
    re.compile(_POLITE + r"(?:查|看)(?:一下|查|看)?.+(?:忙闲|空闲时间|(?:什么时候|啥时候|哪些时间|哪个时间|几点)"
               r"(?:都|能)?有空|有没有空)[\s?？。.!！]*", re.DOTALL),
    re.compile(_POLITE + r"找(?:一个|个|一下|几个)?.*有空的?时间.*", re.DOTALL),
)
_QUESTION = re.compile(r".*(?:[?？]|吗|了没)\s*", re.DOTALL)
_ID = r"会议\s*[#＃]?\s*(?P<number>[0-9]{1,6})\s*"
_END = r"[\s。.!！]*"
_COMMANDS = tuple((action, re.compile(pattern, re.DOTALL)) for action, pattern in (
    (CHOOSE, _ID + r"(?:就)?(?:选|用|定)(?:第)?\s*(?P<choice>[0-9]{1,2})\s*(?:个|项)?" + _END),
    (CANCEL, _ID + r"(?:取消|不开|不用开)了?" + _END),
    (CANCEL, _POLITE + r"取消\s*" + _ID + _END),
    (MOVE, _POLITE + r"(?:把|将)?\s*" + _ID + r"(?:的时间)?\s*"
     r"(?:改期|改到|改成|改为|改在|推迟|延后|延到|推到|提前|挪到|挪).*"),
    (LIST, r"会议列表" + _END),
    (LIST, r"(?:现在)?(?:还)?有哪些会议?[?？]?" + _END),
))


def parse_request(text: str) -> tuple[str, int, int] | None:
    """「约会议：……」「会议 3 取消」这类要求：(动作, 会议号, 选第几个)，没有的为 0。

    只按固定说法识别，不调用模型；其余返回 None，当普通提问。
    """
    text = text.strip()
    for action, pattern in _COMMANDS:
        if match := pattern.fullmatch(text):
            if action == MOVE and _QUESTION.fullmatch(text):
                return None
            found = match.groupdict()
            return action, int(found.get("number") or 0), int(found.get("choice") or 0)
    if any(p.fullmatch(text) for p in _QUERY):
        return QUERY, 0, 0
    if not _QUESTION.fullmatch(text) and any(p.fullmatch(text) for p in _CREATE):
        return CREATE, 0, 0
    return None


# ---- 时间。写成「2026-01-07 14:00」，按服务器本地时区 ----

_FORM = "%Y-%m-%d %H:%M"


def parse_moment(text: str) -> float:
    return datetime.strptime(text.strip(), _FORM).timestamp()


def moment(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime(_FORM)


def offset_text(timestamp: float) -> str:
    return f"UTC{datetime.fromtimestamp(timestamp).astimezone().isoformat()[-6:]}"


def _day(day: datetime) -> str:
    return f"{day:%Y-%m-%d} 星期{'一二三四五六日'[day.weekday()]}"


def span_text(start: str, end: str, zone: bool = True) -> str:
    """「2026-01-07 星期三 14:00–15:00（UTC+08:00）」。"""
    first, last = (datetime.strptime(value, _FORM) for value in (start, end))
    until = f"{last:%H:%M}" if first.date() == last.date() else f"{_day(last)} {last:%H:%M}"
    return f"{_day(first)} {first:%H:%M}–{until}" + (f"（{offset_text(first.timestamp())}）" if zone else "")


def free_spans(
    busy: Iterable[tuple[float, float]], start: float, end: float,
) -> list[tuple[float, float]]:
    """start 到 end 之间谁都不忙的时段。

    只在同一天内找时按给的范围；跨天时只看工作日的 WORK_HOURS（不认节假日）。
    """
    first, last = datetime.fromtimestamp(start), datetime.fromtimestamp(end - 1)
    if first.date() == last.date():
        windows = [(start, end)]
    else:
        windows = []
        day = first.replace(hour=0, minute=0, second=0, microsecond=0)
        while day <= last:
            if day.weekday() < 5:
                low, high = (day.replace(hour=hour).timestamp() for hour in WORK_HOURS)
                windows.append((max(low, start), min(high, end)))
            day += timedelta(days=1)
    taken, free = sorted(busy), []
    for low, high in windows:
        for begin, finish in taken:
            if finish <= low or begin >= high:
                continue
            if begin > low:
                free.append((low, begin))
            low = max(low, finish)
        if low < high:
            free.append((low, high))
    return free


def suggest(spans: list[tuple[float, float]], seconds: float) -> list[tuple[float, float]]:
    """从空闲时段里挑几个可选的会议时间，互不重叠，不全挤在一天。"""
    days = {datetime.fromtimestamp(low).date() for low, _ in spans}
    options: list[tuple[float, float]] = []
    per_day: dict = {}
    for low, high in spans:
        midnight = datetime.fromtimestamp(low).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        start = midnight + -(-(low - midnight) // SLOT_SECONDS) * SLOT_SECONDS
        while start + seconds <= high and len(options) < MAX_OPTIONS:
            day = datetime.fromtimestamp(start).date()
            if len(days) > 1 and per_day.get(day, 0) >= MAX_OPTIONS_PER_DAY:
                break
            options.append((start, start + seconds))
            per_day[day] = per_day.get(day, 0) + 1
            start += -(-seconds // SLOT_SECONDS) * SLOT_SECONDS
    return options


class MeetingStore:
    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("会议文件格式错误：应为列表")
        for item in data:
            item.setdefault("guests", [])  # 早先的记录没有这一项，那时不约外部人员
        return data

    @staticmethod
    def _find(items: list[dict], item_id: str) -> dict:
        for item in items:
            if item["id"] == item_id:
                return item
        raise KeyError(f"会议提议不存在: {item_id}")

    def sending(self):
        """请求飞书期间持有：同一时刻只办一件，也让重启后的清点等正在办的办完。"""
        return file_lock(self.path, suffix=".send.lock")

    def list(self, status: str | None = None, group_id: str | None = None) -> list[dict]:
        return [m for m in self._load() if status in (None, m["status"])
                and group_id in (None, m["group_id"])]

    def get(self, item_id: str) -> dict:
        return self._find(self._load(), item_id)

    def by_number(self, number: int, group_id: str | None = None) -> dict | None:
        """某个编号的会议（不是它的改期或取消）。"""
        return next((m for m in self.list(group_id=group_id)
                     if m["number"] == number and m["action"] == CREATE), None)

    def find_message(self, message_id: str) -> dict | None:
        """某条消息提出的，或选定时间的那条消息所对应的提议。"""
        return next((m for m in self._load() if message_id in (m["message_id"], m["chosen_by"])), None)

    def pending_of(self, number: int) -> dict | None:
        """某个会议正在等批准的那一条，用来重发卡片。"""
        return next((m for m in reversed(self.list(PENDING)) if m["number"] == number), None)

    def _age(self, item: dict) -> float:
        return self._clock() - datetime.fromisoformat(item["created_at"]).timestamp()

    @staticmethod
    def _refuse_same(items: list[dict], new: dict) -> None:
        """同一个群里，主题、参会人和时间都相同的不约两次。"""
        def key(item: dict) -> tuple:
            return (item["group_id"], item["title"], item["start_now"] or item["start"],
                    sorted(a["open_id"] for a in item["attendees"] + item["guests"]))

        for old in items:
            if (old["action"] == CREATE and old["id"] != new["id"] and new["start"] and key(old) == key(new)
                    and old["status"] in (PENDING, APPROVED, SENDING, OPEN, UNKNOWN)):
                raise ValueError(f"同样的会议已经提过，是会议 {old['number']}（{STATUS_NAMES[old['status']]}）")

    def add(self, content: dict) -> dict:
        """记下一条提议。给了 options 就等提出人选时间，否则待审。同一条消息已有提议时原样返回。"""
        item = {
            "meeting_id": "", "before": [], "options": [], **content,
            "id": uuid.uuid4().hex[:12],
            "client_token": str(uuid.uuid4()),  # 飞书据此识别重复请求
            "created_at": utc_now_iso(), "status": CHOOSING if content.get("options") else PENDING,
            "chosen_by": "", "decided_by": None, "decided_at": None, "finished_at": None, "reason": "",
            "calendar_id": "", "event_id": "", "url": "", "uninvited": [],
            "start_now": "", "end_now": "",  # 约好之后飞书里现在的时间
        }
        item.setdefault("number", 0)
        if missing := [key for key in FIXED_KEYS if key not in item]:
            raise ValueError(f"会议提议缺少内容：{missing}")
        with file_lock(self.path):
            items = self._load()
            for old in items:
                if old["message_id"] == item["message_id"]:
                    return old
            if sum(m["status"] == PENDING and self._age(m) < 86400 for m in items) >= MAX_PENDING_PER_DAY:
                raise ValueError("待审批的会议太多，请等上级处理后再提")
            if item["action"] == CREATE:
                self._refuse_same(items, item)
                item["number"] = max((m["number"] for m in items), default=0) + 1
            else:
                others = [m for m in items if m["meeting_id"] == item["meeting_id"]]
                if any(m["status"] in (APPROVED, SENDING) for m in others):
                    raise ValueError(f"会议 {item['number']} 的上一次改动还没办完，请稍后再提")
                for old in others:
                    if old["status"] == PENDING:
                        old["status"] = REPLACED
            items.append(item)
            write_json(self.path, items)
        self.audit.append(
            item["requester"] or item["requester_open_id"], "meeting.propose", item["id"],
            f"action={item['action']} number={item['number']} group={item['group_id']} "
            f"message={item['message_id']}", via="feishu_message", auth=VERIFIED)
        return item

    def _move(self, item_id: str, expected: tuple[str, ...], meeting: dict | None = None, **update) -> dict:
        """改一条的状态。meeting 给定时同时更新它所指的会议。"""
        with file_lock(self.path):
            items = self._load()
            item = self._find(items, item_id)
            if item["status"] not in expected:
                raise ValueError(f"会议 {item['number']} 的{ACTION_NAMES[item['action']]}"
                                 f"现在的状态是「{STATUS_NAMES[item['status']]}」")
            item.update(update)
            if meeting is not None:
                self._find(items, item["meeting_id"]).update(meeting)
            if update.get("status") == PENDING:
                self._refuse_same(items, item)
            write_json(self.path, items)
        return item

    def _record(self, actor: str, action: str, item: dict, detail: str = "", **identity) -> None:
        """主题、参会人和时间不进审计。"""
        self.audit.append(
            actor, action, item["id"],
            f"action={item['action']} number={item['number']} group={item['group_id']} {detail}".rstrip(),
            **identity)

    def choose(
        self, item_id: str, message_id: str, start: str, end: str,
        busy: list[dict], unseen: list[dict], notes: list[str],
    ) -> dict:
        """提出人选定了时间，转为待审。"""
        item = self._move(item_id, (CHOOSING,), status=PENDING, chosen_by=message_id,
                          start=start, end=end, busy=busy, unseen=unseen, notes=notes)
        self._record(item["requester"] or item["requester_open_id"], "meeting.choose", item,
                     via="feishu_message", auth=VERIFIED)
        return item

    def decide(self, item_id: str, approved: bool, actor: str, **identity) -> dict:
        """裁决一条提议，只改状态，不调飞书。identity 原样写入审计。还在等提出人选时间的只能作废，不能批准。"""
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        item = self._move(item_id, (PENDING,) if approved else (PENDING, CHOOSING),
                          status=APPROVED if approved else REJECTED,
                          decided_by=actor, decided_at=utc_now_iso())
        self._record(actor, "meeting.approve" if approved else "meeting.reject", item, **identity)
        return item

    def begin(self, item_id: str) -> dict:
        """即将请求飞书。落盘之后才能发；同一条只能成功一次。"""
        return self._move(item_id, (APPROVED,), status=SENDING)

    def event_created(self, item_id: str, calendar_id: str, event_id: str, url: str) -> dict:
        """日程建好了，还没邀请人。先记下编号，邀请时中断也找得到它。"""
        return self._move(item_id, (SENDING,), calendar_id=calendar_id, event_id=event_id, url=url)

    def finish(self, item_id: str, status: str, reason: str = "", **update) -> dict:
        """办完了，或没办成。办成的改期和取消同时更新会议。"""
        item, meeting = self.get(item_id), None
        if item["action"] == CREATE:
            update.update(start_now=item["start"], end_now=item["end"])
        elif status == DONE:
            meeting = ({"start_now": item["start"], "end_now": item["end"]} if item["action"] == MOVE
                       else {"status": CANCELLED})
        item = self._move(item_id, (APPROVED, SENDING), meeting, status=status, reason=reason,
                          finished_at=utc_now_iso(), **update)
        self._record(item["decided_by"], "meeting.send", item, f"status={status}", via="auto")
        return item

    def synced(self, meeting_id: str, start: str, end: str) -> dict:
        """按飞书里现在的时间更新会议。"""
        return self._move(meeting_id, (OPEN, UNKNOWN), start_now=start, end_now=end)

    def gone(self, meeting_id: str) -> dict:
        item = self._move(meeting_id, (OPEN, UNKNOWN), status=GONE)
        self._record("booking", "meeting.gone", item, via="auto")
        return item

    def recover(self) -> list[dict]:
        """清点上次中断时没办完的，返回这些提议。不自动续办：批准已隔了一段时间。"""
        with self.sending():
            return [
                # 日程编号还没记下，就还没有邀请过人
                self.finish(m["id"], FAILED, "批准后服务中断")
                if m["status"] == APPROVED or (m["action"] == CREATE and not m["event_id"])
                else self.finish(m["id"], UNKNOWN, "办的时候服务中断")
                for m in self._load() if m["status"] in (APPROVED, SENDING)]
