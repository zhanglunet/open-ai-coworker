"""飞书任务的提议和跟进状态：群成员 @ 机器人提出，直属上级批准后才建，之后跟到办完。

提议存 todos.json，按消息 ID 去重。状态：pending → approved → creating → open → done，
其余见下。开始建之前先落盘为 creating，所以中断或重复触发都不会建第二个。
只有负责人本人确认、或任务在飞书里标记完成，才算办完。流程见 tasking，审批见 approvals。
代码里叫 todo，以免和定时任务（schedules）、任务网领单（tasknet）的 task 混淆。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from typing import Callable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .storage import file_lock, write_json

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
CREATING = "creating"
OPEN = "open"
DONE = "done"
CANCELLED = "cancelled"  # 提出人或上级说不办了
GONE = "gone"  # 在飞书里被删了
FAILED = "failed"  # 确定没有建
UNKNOWN = "unknown"  # 发出了请求，但不知道建没建成

STATUS_NAMES = {
    PENDING: "等上级批准", APPROVED: "已批准，还没建", REJECTED: "没有获批", CREATING: "正在建",
    OPEN: "还没办完", DONE: "已办完", CANCELLED: "不办了", GONE: "已在飞书里删除",
    FAILED: "没有建成", UNKNOWN: "不知道建没建成",
}

MAX_PENDING_PER_DAY = 20  # 防止有人刷屏给上级发卡片

REMIND_AT = clock_time(10, 0)
REMIND_WEEKDAYS = (-1, 1, 3)  # 期限前 1 个、过后第 1 个和第 3 个工作日（只避开周末，不认节假日）
MAX_REMINDERS = 6  # 一个任务改期多次时，总共最多提醒几次
MAX_REMIND_LATE_SECONDS = 8 * 3600  # 当天没赶上的不补

# 提出之后不再改动的部分，审批卡片和摘要都据此生成
FIXED_KEYS = (
    "id", "number", "client_token", "message_id", "group_id", "requester_open_id", "requester",
    "request", "source_ids", "similar", "title", "description", "assignee_open_id", "assignee", "due",
)

_POLITE = r"(?:请|麻烦)?(?:你|帮我|帮忙)?"
_CREATE = (
    re.compile(_POLITE + r"(?:新建|创建|建|加)(?:一个|一条|个|条)?(?:飞书)?任务(?P<rest>.*)", re.DOTALL),
    re.compile(_POLITE + r"把.+(?:建成|建为|记成)(?:一个|一条|个|条)?(?:飞书)?任务[\s。.!！]*", re.DOTALL),
)
_QUESTION = re.compile(r".*(?:[?？]|吗|了没)\s*", re.DOTALL)
_ID = r"任务\s*[#＃]?\s*(?P<number>[0-9]{1,6})\s*"
_END = r"[\s。.!！]*"
_COMMANDS = tuple((action, re.compile(pattern + _END)) for action, pattern in (
    ("done", _ID + r"(?:我)?(?:已经?)?(?:办完|做完|完成)了?"),
    ("cancel", _ID + r"(?:不办|不做|不用办|不用做|取消)了?"),
    ("cancel", r"取消\s*" + _ID),
    ("mute", _ID + r"(?:别|不要|不用|停止)(?:再)?(?:催|提醒)了?"),
    ("mute", r"(?:别|不要|不用|停止)(?:再)?(?:催|提醒)\s*" + _ID),
    ("list", r"(?:现在)?(?:还)?有哪些任务(?:还?没(?:有)?(?:办完|完成))?[?？]?"),
    ("list", r"(?:看看|列出|列一下)?(?:还?没(?:有)?(?:办完|完成)的|未完成的)任务[?？]?"),
    ("list", r"任务列表"),
))


def parse_create(text: str) -> bool:
    """是不是「建任务：……」「把上面说的建成任务」这类要求。只按固定说法识别，不调用模型。"""
    text = text.strip()
    return not _QUESTION.fullmatch(text) and any(p.fullmatch(text) for p in _CREATE)


def parse_command(text: str) -> tuple[str, int] | None:
    """「任务 3 办完了」这类固定说法：(动作, 任务号)；列出任务时任务号为 0。"""
    for action, pattern in _COMMANDS:
        if match := pattern.fullmatch(text.strip()):
            return action, int(match.groupdict().get("number") or 0)
    return None


# ---- 期限。写成「2026-01-09」（全天）或「2026-01-09 18:00」（服务器本地时区） ----

def parse_due(text: str) -> str:
    """校验并写成统一的样子。"""
    for form in ("%Y-%m-%d", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text.strip(), form).strftime(form)
        except ValueError:
            continue
    raise ValueError("期限不是日期")


def due_day(due: str) -> date:
    return date.fromisoformat(due[:10])


def is_past(due: str, now: float) -> bool:
    if len(due) == 10:
        return due_day(due) < datetime.fromtimestamp(now).date()
    return datetime.fromisoformat(due).timestamp() <= now


def due_text(due: str) -> str:
    return f"{due[:10]} 星期{'一二三四五六日'[due_day(due).weekday()]}{due[10:]}" if due else "没有期限"


def to_feishu_due(due: str) -> dict:
    """飞书的全天期限是当天 UTC 零点，不随时区变。"""
    all_day = len(due) == 10
    moment = datetime.fromisoformat(due)
    if all_day:
        moment = moment.replace(tzinfo=timezone.utc)
    return {"timestamp": str(int(moment.timestamp() * 1000)), "is_all_day": all_day}


def from_feishu_due(due: dict | None) -> str:
    millis = int((due or {}).get("timestamp") or 0)
    if not millis:
        return ""
    if due.get("is_all_day"):
        return f"{datetime.fromtimestamp(millis / 1000, timezone.utc):%Y-%m-%d}"
    return f"{datetime.fromtimestamp(millis / 1000):%Y-%m-%d %H:%M}"


def _shift_weekdays(day: date, count: int) -> date:
    step = timedelta(days=1 if count > 0 else -1)
    while count:
        day += step
        if day.weekday() < 5:
            count -= 1 if count > 0 else -1
    return day


def reminder_times(due: str) -> list[float]:
    """某个期限的全部提醒时刻，从早到晚。"""
    return [datetime.combine(_shift_weekdays(due_day(due), n), REMIND_AT).timestamp()
            for n in REMIND_WEEKDAYS] if due else []


def due_reminder(todo: dict, now: float) -> str:
    """现在该提醒的那一次的编号，没有则为空。同一期限的同一次只会给出一个编号。"""
    if todo["status"] != OPEN or todo["muted"] or len(todo["reminded"]) >= MAX_REMINDERS:
        return ""
    for index, at in reversed(list(enumerate(reminder_times(todo["due_now"])))):
        if at <= now:
            key = f"{todo['due_now']}#{index}"
            fresh = at > todo["follow_from"] and now - at <= MAX_REMIND_LATE_SECONDS
            return key if fresh and key not in todo["reminded"] else ""
    return ""


class TodoStore:
    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("任务文件格式错误：应为列表")
        return data

    @staticmethod
    def _find(todos: list[dict], todo_id: str) -> dict:
        for todo in todos:
            if todo["id"] == todo_id:
                return todo
        raise KeyError(f"任务不存在: {todo_id}")

    def creating(self):
        """建飞书任务期间持有：同一时刻只建一个，也让重启后的清点等正在建的建完。"""
        return file_lock(self.path, suffix=".create.lock")

    def list(self, status: str | None = None, group_id: str | None = None) -> list[dict]:
        return [t for t in self._load() if status in (None, t["status"])
                and group_id in (None, t["group_id"])]

    def get(self, todo_id: str) -> dict:
        return self._find(self._load(), todo_id)

    def by_number(self, number: int, group_id: str | None = None) -> dict | None:
        return next((t for t in self.list(group_id=group_id) if t["number"] == number), None)

    def find_message(self, message_id: str) -> dict | None:
        return next((t for t in self._load() if t["message_id"] == message_id), None)

    @staticmethod
    def _alike(old: dict, group_id: str, source_ids: list[str], assignee: str, due: str) -> bool:
        return (bool(source_ids) and old["status"] in (PENDING, APPROVED, CREATING, OPEN, UNKNOWN)
                and (old["group_id"], old["source_ids"], old["assignee_open_id"], old["due"])
                == (group_id, source_ids, assignee, due))

    def similar(self, group_id: str, source_ids: list[str], assignee: str, due: str) -> list[str]:
        """依据、负责人和期限都相同的任务。一条消息可能说了两件事，所以只提醒审批人，不当成重复。"""
        return [f"任务 {t['number']}「{t['title']}」" for t in self._load()
                if self._alike(t, group_id, source_ids, assignee, due)]

    def add(self, content: dict) -> dict:
        """记下一条待审提议。同一条消息已有提议时原样返回；同一件事已经建过则抛 ValueError。"""
        todo = {
            **content, "id": uuid.uuid4().hex[:12], "number": 0,
            "client_token": str(uuid.uuid4()),  # 飞书据此识别重复请求
            "created_at": utc_now_iso(), "status": PENDING,
            "decided_by": None, "decided_at": None, "closed_by": None, "closed_at": None, "reason": "",
            "guid": "", "url": "",
            "due_now": content["due"],  # 飞书里现在的期限，可能改过
            "muted": "",  # 不再提醒的原因
            "reminded": [],  # 已经准备过的提醒的编号
            "follow_from": 0.0,  # 此刻及以前的提醒时刻不算
        }
        if missing := [key for key in FIXED_KEYS if key not in todo]:
            raise ValueError(f"任务提议缺少内容：{missing}")
        with file_lock(self.path):
            todos = self._load()
            for old in todos:
                if old["message_id"] == todo["message_id"]:
                    return old
                if (old["title"] == todo["title"] and self._alike(
                        old, todo["group_id"], todo["source_ids"], todo["assignee_open_id"], todo["due"])):
                    raise ValueError(f"这件事已经提过，是任务 {old['number']}（{STATUS_NAMES[old['status']]}）")
            recent = sum(t["status"] == PENDING and self._age(t) < 86400 for t in todos)
            if recent >= MAX_PENDING_PER_DAY:
                raise ValueError("待审批的任务太多，请等上级处理后再提")
            todo["number"] = max((t["number"] for t in todos), default=0) + 1
            todos.append(todo)
            write_json(self.path, todos)
        self.audit.append(
            todo["requester"] or todo["requester_open_id"], "todo.propose", todo["id"],
            f"number={todo['number']} group={todo['group_id']} message={todo['message_id']}",
            via="feishu_message", auth=VERIFIED)
        return todo

    def _age(self, todo: dict) -> float:
        return self._clock() - datetime.fromisoformat(todo["created_at"]).timestamp()

    def _move(self, todo_id: str, expected: tuple[str, ...], **update) -> dict:
        with file_lock(self.path):
            todos = self._load()
            todo = self._find(todos, todo_id)
            if todo["status"] not in expected:
                raise ValueError(f"任务 {todo['number']} 现在的状态是「{STATUS_NAMES[todo['status']]}」")
            todo.update(update)
            write_json(self.path, todos)
        return todo

    def _record(self, actor: str, action: str, todo: dict, detail: str = "", **identity) -> None:
        """标题、说明等正文不进审计。"""
        self.audit.append(actor, action, todo["id"],
                          f"number={todo['number']} group={todo['group_id']} {detail}".rstrip(), **identity)

    def decide(self, todo_id: str, approved: bool, actor: str, **identity) -> dict:
        """裁决一条提议，只改状态，不调飞书。identity 原样写入审计。"""
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        todo = self._move(todo_id, (PENDING,), status=APPROVED if approved else REJECTED,
                          decided_by=actor, decided_at=utc_now_iso())
        self._record(actor, "todo.approve" if approved else "todo.reject", todo, **identity)
        return todo

    def begin(self, todo_id: str) -> dict:
        """即将请求飞书建任务。落盘之后才能发；同一条只能成功一次。"""
        return self._move(todo_id, (APPROVED,), status=CREATING)

    def created(self, todo_id: str, guid: str, url: str) -> dict:
        todo = self._move(todo_id, (CREATING,), status=OPEN, guid=guid, url=url,
                          follow_from=self._clock())
        self._record(todo["decided_by"], "todo.create", todo, "status=open", via="auto")
        return todo

    def not_created(self, todo_id: str, status: str, reason: str) -> dict:
        todo = self._move(todo_id, (APPROVED, CREATING), status=status, reason=reason)
        self._record(todo["decided_by"], "todo.create", todo, f"status={status}", via="auto")
        return todo

    def close(self, todo_id: str, status: str, actor: str, **identity) -> dict:
        """办完、不办了，或在飞书里被删，之后不再跟进。"""
        todo = self._move(todo_id, (OPEN,), status=status, closed_by=actor, closed_at=utc_now_iso())
        self._record(actor, f"todo.{status}", todo, **identity)
        return todo

    def mute(self, todo_id: str, reason: str, actor: str, **identity) -> dict:
        """不再提醒，但仍算没办完，仍会核对飞书里的状态。"""
        todo = self._move(todo_id, (OPEN,), muted=reason)
        self._record(actor, "todo.mute", todo, **identity)
        return todo

    def rescheduled(self, todo_id: str, due: str) -> dict:
        """飞书里改了期限：旧期限的提醒作废，从现在起按新的算。"""
        todo = self._move(todo_id, (OPEN,), due_now=due, follow_from=self._clock())
        self._record("todo-follow", "todo.reschedule", todo, via="auto")
        return todo

    def mark_reminded(self, todo_id: str, key: str) -> dict:
        """记下某一次提醒已经准备过，不再准备。"""
        todo = self.get(todo_id)
        return todo if key in todo["reminded"] else self._move(
            todo_id, (OPEN,), reminded=[*todo["reminded"], key])

    def recover(self) -> list[dict]:
        """清点上次中断时没建完的，返回这些提议。不自动续建：批准已隔了一段时间。"""
        with self.creating():
            return [
                self.not_created(t["id"], UNKNOWN, "建任务时服务中断") if t["status"] == CREATING
                else self.not_created(t["id"], FAILED, "批准后服务中断，没有建")
                for t in self._load() if t["status"] in (APPROVED, CREATING)]
