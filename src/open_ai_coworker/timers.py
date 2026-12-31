"""群里提出的定时要求：群成员 @ 机器人说「明天早上 9 点提醒大家交周报」，直属上级批准后才设上。

提议存 timers.json，按消息 ID 去重；批准时写进 schedules.json，以后由定时任务运行（见 schedules）。
提议本身不会触发任何事。流程见 scheduling，审批见 approvals。代码里叫 timer，以免和定时任务混淆：
管理员用命令行加的定时任务没有 timer，群里不能取消。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .schedules import ScheduleStore, describe, next_time
from .storage import file_lock, write_json

PENDING = "pending"
ACTIVE = "active"  # 已写进 schedules.json；只发一次的发过之后也是这个状态
REJECTED = "rejected"
CANCELLED = "cancelled"
EXPIRED = "expired"  # 只发一次的，到点还没有批准

STATUS_NAMES = {PENDING: "等上级批准", ACTIVE: "已设好", REJECTED: "没有获批", CANCELLED: "已取消",
                EXPIRED: "到点前没有获批"}

FIXED = "fixed"  # 到点照原文发，批准设定就是批准原文
DRAFTED = "drafted"  # 到点再按要求起草，每次另行送审（开了免审的群除外）

MAX_PENDING_PER_DAY = 20  # 防止有人刷屏给上级发卡片
MAX_PER_GROUP = 20  # 一个群同时最多几条，含等批准的

# 提出之后不再改动的部分，审批卡片和摘要都据此生成
FIXED_KEYS = ("id", "number", "message_id", "group_id", "requester_open_id", "requester", "request",
              "name", "mode", "content", "date", "days", "time")

CANCEL, LIST = "cancel", "list"

_POLITE = r"(?:请|麻烦|劳驾|你|帮我们?|帮忙|给我们?|记得|到时候|在|到|等)*\s*"
_ASKING = r"(?:能不能|可不可以|能否|可以|能)?\s*"
_N = r"[0-9一二两三四五六七八九十]{1,3}"
_CLOCK = (rf"(?:零点|午夜|正午|{_N}\s*点(?:\s*(?:半|[一三]刻|{_N}\s*分?))?|[0-9]{{1,2}}\s*[:：]\s*[0-9]{{2}}"
          rf"|(?:半|{_N}|[0-9]{{1,4}})\s*个?(?:半)?\s*(?:分钟|小时|钟头)\s*(?:之后|以后|后))")
_DAY = (rf"(?:今天|明天|后天|大后天|今晚|明晚|今早|明早|今日|明日|元旦|(?:这|本|下)*(?:个)?(?:周|星期|礼拜)[一二三四五六日天]"
        rf"|[0-9]{{4}}\s*[-/年]\s*[0-9]{{1,2}}\s*[-/月]\s*[0-9]{{1,2}}\s*[日号]?|{_N}\s*月\s*{_N}\s*[日号]?|{_N}\s*[日号]"
        r"|凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|半夜|的|[\s,，])*")
_EVERY = r"(?:每天|每日|每晚|每早|每个?工作日|工作日|每个?(?:周|星期|礼拜)|每(?:隔)?)"
_VERB = (r"(?:说(?![过的了])|发(?![布版生现货起票言展过了])|提醒|通知|祝|喊|叫大家|告诉大家|问候|播报|汇总|总结|整理|催)")
_NATURAL = (
    re.compile(rf"{_POLITE}{_ASKING}{_POLITE}{_DAY}{_CLOCK}(?:整|钟|左右)*(?:的时候|时)?(?!\s*的)[^的\n]{{0,15}}?{_VERB}.+", re.DOTALL),
    re.compile(rf"{_POLITE}{_ASKING}{_POLITE}{_EVERY}[^\n]{{0,30}}?{_VERB}.+", re.DOTALL),
)
_EXPLICIT = (
    re.compile(r"(?:请|麻烦|你|帮我|帮忙)*\s*(?:设置?|新建|建|加|定)?(?:一个|个|一条|条)?\s*定时(?:消息|任务|提醒|发送|发)?\s*[:：].*",
               re.DOTALL),
    re.compile(r"(?:请|麻烦|你|帮我|帮忙)*\s*(?:设置?|新建|建|加)(?:一个|个|一条|条)?\s*定时(?:消息|任务|提醒).+", re.DOTALL),
)
_WONDERING = re.compile(r"什么|为何|怎么|多少|哪|谁|几点|几个|有没有|是不是")
_CLOSING = re.compile(r".*(?:[?？]|吗|了没|没有)[\s。.!！]*", re.DOTALL)
_ASKS_FIRST = re.compile(rf"{_POLITE}(?:能不能|可不可以|能否|可以|能)")

_ID = r"定时(?:消息|任务|提醒)?\s*[#＃]?\s*(?P<number>[0-9]{1,6})\s*"
_END = r"[\s。.!！]*"
_COMMANDS = tuple((action, re.compile(pattern + _END)) for action, pattern in (
    (CANCEL, _ID + r"(?:取消|删掉|删除|停掉|停了?|不要|不发|不用发|别发)了?"),
    (CANCEL, r"(?:请|麻烦|帮我)?(?:取消|删掉|删除|停掉|停止)\s*(?:" + _ID + r"|定时(?:消息|任务|提醒)?)"),
    (LIST, r"(?:查看|看看|看一下|列出|列一下)?定时(?:消息|任务|提醒)?列表"),
    (LIST, r"(?:查看|看看|看一下|列出|列一下)(?:现在的?|所有的?|全部)?定时(?:消息|任务|提醒)?"),
    (LIST, r"(?:这个群)?(?:现在)?(?:还)?(?:有|设了)哪些定时(?:消息|任务|提醒)?[?？]?"),
))


def parse_request(text: str) -> bool:
    """是不是要它到点发消息。只按固定说法识别，不调用模型：说得出钟点或「每……」，后面跟着发、提醒、汇总这类动作；
    拿不准的当普通提问，写「定时：……」一定能认出来。"""
    text = text.strip()
    if parse_command(text) is not None:
        return False
    if any(p.fullmatch(text) for p in _EXPLICIT):
        return re.search(r"[:：]", text) is not None or not (_CLOSING.fullmatch(text) or _WONDERING.search(text))
    if _WONDERING.search(text) or (_CLOSING.fullmatch(text) and not _ASKS_FIRST.match(text)):
        return False
    return any(p.fullmatch(text) for p in _NATURAL)


def parse_command(text: str) -> tuple[str, int] | None:
    """「取消定时 3」「定时列表」：(动作, 编号)；没写编号的为 0。"""
    for action, pattern in _COMMANDS:
        if match := pattern.fullmatch((text or "").strip()):
            return action, int(match.groupdict().get("number") or 0)
    return None


def timer_name(timer: dict) -> str:
    return f"定时 {timer['number']}「{timer['name']}」"


class TimerStore:
    def __init__(
        self, path: str | Path, schedules: ScheduleStore, audit: AuditLog, clock: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self.schedules = schedules
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("群里提出的定时要求文件格式错误：应为列表")
        return data

    @staticmethod
    def _find(timers: list[dict], timer_id: str) -> dict:
        for timer in timers:
            if timer["id"] == timer_id:
                return timer
        raise KeyError(f"定时要求不存在: {timer_id}")

    def list(self, status: str | None = None, group_id: str | None = None) -> list[dict]:
        return [t for t in self._load() if status in (None, t["status"]) and group_id in (None, t["group_id"])]

    def get(self, timer_id: str) -> dict:
        return self._find(self._load(), timer_id)

    def by_number(self, number: int, group_id: str | None = None) -> dict | None:
        return next((t for t in self.list(group_id=group_id) if t["number"] == number), None)

    def find_message(self, message_id: str) -> dict | None:
        return next((t for t in self._load() if t["message_id"] == message_id), None)

    def schedule(self, timer: dict) -> dict | None:
        """设好之后对应的定时任务；没有设上、已删掉或已经清掉的为 None。"""
        return next((t for t in self.schedules.list() if t.get("import_key") == self._key(timer)), None)

    @staticmethod
    def _key(timer: dict) -> str:
        return f"timer-{timer['id']}"

    def running(self, group_id: str) -> list[dict]:
        """本群还会再运行的定时任务，含管理员加的。"""
        now = self._clock()
        return [t for t in self.schedules.list()
                if t["group_id"] == group_id and t["enabled"] and next_time(t, now) is not None]

    def is_past(self, timer: dict) -> bool:
        return bool(timer["date"]) and next_time(timer, self._clock()) is None

    def add(self, content: dict) -> dict:
        """记下一条待审提议。同一条消息已有提议时原样返回。"""
        timer = {**content, "id": uuid.uuid4().hex[:12], "number": 0, "created_at": utc_now_iso(),
                 "status": PENDING, "decided_by": None, "decided_at": None, "closed_by": None, "closed_at": None}
        if missing := [key for key in FIXED_KEYS if key not in timer]:
            raise ValueError(f"定时要求缺少内容：{missing}")
        running = self.running(timer["group_id"])
        with file_lock(self.path):
            timers = self._load()
            if old := next((t for t in timers if t["message_id"] == timer["message_id"]), None):
                return old
            waiting = [t for t in timers if t["status"] == PENDING]
            fresh = [t for t in waiting if self._clock()
                     - datetime.fromisoformat(t["created_at"]).timestamp() < 86400]
            if len(fresh) >= MAX_PENDING_PER_DAY:
                raise ValueError("待审批的定时要求太多，请等上级处理后再提")
            if len(running) + sum(t["group_id"] == timer["group_id"] for t in waiting) >= MAX_PER_GROUP:
                raise ValueError(f"这个群的定时消息已有 {MAX_PER_GROUP} 条，请先取消不用的")
            timer["number"] = max((t["number"] for t in timers), default=0) + 1
            timers.append(timer)
            write_json(self.path, timers)
        self._record(timer["requester"] or timer["requester_open_id"], "timer.propose", timer,
                     f"message={timer['message_id']}", via="feishu_message", auth=VERIFIED)
        return timer

    def _record(self, actor: str, action: str, timer: dict, detail: str = "", **identity) -> None:
        """名称和内容不进审计。"""
        self.audit.append(actor, action, timer["id"],
                          f"number={timer['number']} group={timer['group_id']} {detail}".rstrip(), **identity)

    def decide(self, timer_id: str, approved: bool, actor: str, **identity) -> dict:
        """裁决一条提议；批准时写进 schedules.json。identity 原样写入审计。

        先写定时任务再改状态：中途中断后重新批准，按 key 去重，不会设两条；改为拒绝则删掉已写入的那条。
        """
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        with file_lock(self.path):
            timers = self._load()
            timer = self._find(timers, timer_id)
            if timer["status"] != PENDING:
                raise ValueError(f"定时 {timer['number']} 现在的状态是「{STATUS_NAMES[timer['status']]}」")
            if approved:
                if self.is_past(timer):
                    raise ValueError(f"原定的时间（{describe(timer)}）已经过了，请提出人重新提")
                fixed = timer["mode"] == FIXED
                timer["schedule_id"] = self.schedules.add(
                    timer["name"], timer["group_id"], timer["time"], ",".join(map(str, timer["days"])),
                    "" if fixed else timer["content"], actor, key=self._key(timer),
                    text=timer["content"] if fixed else "", on=timer["date"], number=timer["number"], **identity)["id"]
            else:
                self._unschedule(timer, actor)
            timer.update(status=ACTIVE if approved else REJECTED, decided_by=actor, decided_at=utc_now_iso())
            write_json(self.path, timers)
        self._record(actor, "timer.approve" if approved else "timer.reject", timer, **identity)
        return timer

    def _unschedule(self, timer: dict, actor: str) -> None:
        if task := self.schedule(timer):
            self.schedules.remove(task["id"], actor)

    def cancel(self, timer_id: str, actor: str, **identity) -> dict:
        """不发了：等批准的作废，设好的从定时任务里删掉，已经排队、还没发出的也不再发。"""
        with file_lock(self.path):
            timers = self._load()
            timer = self._find(timers, timer_id)
            if timer["status"] not in (PENDING, ACTIVE):
                raise ValueError(f"定时 {timer['number']} 现在的状态是「{STATUS_NAMES[timer['status']]}」")
            self._unschedule(timer, actor)
            timer.update(status=CANCELLED, closed_by=actor, closed_at=utc_now_iso())
            write_json(self.path, timers)
        self._record(actor, "timer.cancel", timer, **identity)
        return timer

    def expire(self) -> list[dict]:
        """只发一次、到点还没获批的作废，返回这些提议。"""
        if not any(map(self.is_past, self.list(PENDING))):
            return []
        with file_lock(self.path):
            timers = self._load()
            expired = [t for t in timers if t["status"] == PENDING and self.is_past(t)]
            for timer in expired:
                timer.update(status=EXPIRED, closed_at=utc_now_iso())
            write_json(self.path, timers)
        for timer in expired:
            self._record("scheduler", "timer.expire", timer, via="auto")
        return expired


def check_date(text: str) -> str:
    """校验 YYYY-MM-DD。"""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise ValueError("日期须写成 YYYY-MM-DD")
    return date.fromisoformat(text).isoformat()
