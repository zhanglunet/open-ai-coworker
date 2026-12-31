"""定时任务：到点让模型按固定要求起草一条群消息，或做一次群内巡检（见 patrol）。
两种都仍须人工批准后才发送。群里提出的（见 scheduling）另有一种固定内容：设定时直属上级已经
批准过原文，到点照原文发，不再送审。

任务存 schedules.json，到点后排入自动起草队列（见 autodraft）。时间按
服务器本地时区，每个任务每天至多一次；写了 date 的只在那一天运行一次，过后自动清掉。

不重复、不漏跑：先排队再记进度，排队按「任务 + 日期」去重，在两步之间
中断也不会重复；服务中断错过的，MAX_LATE_SECONDS 内补跑最近一次，更早的
不补，但写审计并通知直属上级。固定内容多是到点提醒，超过 MAX_LATE_FIXED_SECONDS 就不补。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import Callable, Collection

from .audit import AuditLog, utc_now_iso
from .storage import file_lock, write_json

MAX_NAME_CHARS = 30
MAX_PROMPT_CHARS = 1000
MAX_TEXT_CHARS = 500
MAX_LATE_SECONDS = 3 * 3600
MAX_LATE_FIXED_SECONDS = 15 * 60
KEEP_FINISHED_SECONDS = 86400  # 一次性的过后再留这么久：当天的运行还要核对它在不在
MAX_LOOKBACK_DAYS = 31  # 长期停机后最多统计这么久以内错过的次数

_WEEKDAYS = "一二三四五六日"


def parse_time(text: str) -> str:
    """校验 24 小时制的 HH:MM。"""
    if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", text):
        raise ValueError(f"时间须写成 24 小时制的 HH:MM，如 09:00：{text}")
    return text


def parse_days(text: str) -> list[int]:
    """「1-5」「1,3,5」这样的星期写法，1 是周一、7 是周日。"""
    days: set[int] = set()
    for part in text.split(","):
        match = re.fullmatch(r"([1-7])(?:-([1-7]))?", part.strip())
        first, last = (int(match[1]), int(match[2] or match[1])) if match else (1, 0)
        if first > last:
            raise ValueError(f"星期须写成 1-5 或 1,3,5 这样（1 是周一，7 是周日）：{text}")
        days.update(range(first, last + 1))
    return sorted(days)


def describe(task: dict) -> str:
    """「每天 09:00」「周一、周三 09:00」或「2026-01-09 周五 09:00，只发一次」。"""
    days = task["days"]
    if task.get("date"):
        return f"{task['date']} 周{_WEEKDAYS[days[0] - 1]} {task['time']}，只发一次"
    when = "每天" if len(days) == 7 else "、".join(f"周{_WEEKDAYS[d - 1]}" for d in days)
    return f"{when} {task['time']}"


def late_limit(fixed: bool) -> int:
    """晚了多久就不再补跑。fixed 是照原文发的固定内容。"""
    return MAX_LATE_FIXED_SECONDS if fixed else MAX_LATE_SECONDS


def _moment(task: dict, day: date) -> float:
    """任务在某天的触发时刻。夏令时跳过的时刻顺延，重复的时刻只取第一次。"""
    return datetime.combine(day, clock_time.fromisoformat(task["time"])).timestamp()


def due_times(task: dict, after: float, until: float) -> list[float]:
    """(after, until] 内的全部触发时刻，从早到晚。"""
    if task.get("date"):  # 只有一次，停机再久也要算到
        at = _moment(task, date.fromisoformat(task["date"]))
        return [at] if after < at <= until else []
    last = datetime.fromtimestamp(until).date()
    day = max(datetime.fromtimestamp(after).date(), last - timedelta(days=MAX_LOOKBACK_DAYS))
    found = []
    while day <= last:
        if day.isoweekday() in task["days"] and after < (at := _moment(task, day)) <= until:
            found.append(at)
        day += timedelta(days=1)
    return found


def next_time(task: dict, now: float) -> float | None:
    """now 之后的下一次触发时刻；只运行一次的已经过了，返回 None。"""
    if task.get("date"):
        at = _moment(task, date.fromisoformat(task["date"]))
        return at if at > now else None
    today = datetime.fromtimestamp(now).date()
    return next(
        at for offset in range(9)  # 最多隔一周；多看一天以防夏令时切换
        if (today + timedelta(days=offset)).isoweekday() in task["days"]
        and (at := _moment(task, today + timedelta(days=offset))) > now
    )


def run_id(task: dict, due: float) -> str:
    """一次运行的编号；同一任务同一天只有一个。"""
    return f"schedule-{task['id']}-{datetime.fromtimestamp(due):%Y-%m-%d}"


class ScheduleStore:
    def __init__(
        self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("定时任务文件格式错误：应为列表")
        return data

    def list(self) -> list[dict]:
        return self._load()

    @staticmethod
    def _find(tasks: list[dict], task_id: str) -> dict:
        for task in tasks:
            if task["id"] == task_id:
                return task
        raise KeyError(f"定时任务不存在: {task_id}")

    def get(self, task_id: str) -> dict:
        return self._find(self._load(), task_id)

    def add(
        self, name: str, group_id: str, at: str, days: str, prompt: str, actor: str,
        patrol: bool = False, enabled: bool = True, key: str = "", text: str = "", on: str = "",
        number: int = 0, **fields,
    ) -> dict:
        """新建任务。从现在起算，今天已过的时刻不补跑。patrol 为真是巡检，没有任务要求。

        text 是到点照发的固定内容，此时没有任务要求；on 是只运行一次的日期（YYYY-MM-DD），此时 days 不用。
        这两种只来自群里提出、直属上级批准过的，number 是给群成员看的编号。
        key 给定时，同一个 key 只建一次（导入和群里提出的用）。fields 原样写入审计。
        """
        name, prompt, text = " ".join(name.split()), prompt.strip(), text.strip()
        if patrol and prompt:
            raise ValueError("巡检不接受任务要求")
        if text and (prompt or patrol):
            raise ValueError("固定内容不能再写任务要求")
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"内容超过 {MAX_TEXT_CHARS} 字")
        if not name or not (prompt or patrol or text) or not actor.strip():
            raise ValueError("名称、任务要求与操作人不能为空")
        if len(name) > MAX_NAME_CHARS:
            raise ValueError(f"名称超过 {MAX_NAME_CHARS} 字")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ValueError(f"任务要求超过 {MAX_PROMPT_CHARS} 字")
        task = {
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "group_id": group_id,
            "time": parse_time(at),
            "days": [date.fromisoformat(on).isoweekday()] if on else parse_days(days),
            "prompt": prompt,
            "patrol": patrol,
            "enabled": enabled,
            "created_by": actor,
            "created_at": utc_now_iso(),
            "handled_until": self._clock(),  # 此刻及以前的触发时刻都已处理
        }
        task.update({name: value for name, value in (
            ("import_key", key), ("text", text), ("date", on), ("number", number)) if value})
        with file_lock(self.path):
            tasks = self._load()
            if key and (old := next((t for t in tasks if t.get("import_key") == key), None)):
                return old
            write_json(self.path, [*tasks, task])
        self._record(actor, "schedule.add", task, describe(task) + (" 巡检" if patrol else "")
                     + ("" if enabled else " 已暂停"), **fields)
        return task

    def set_enabled(self, task_id: str, enabled: bool, actor: str) -> dict:
        """暂停或恢复。暂停期间的触发时刻不补跑。"""
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with file_lock(self.path):
            tasks = self._load()
            task = self._find(tasks, task_id)
            if task["enabled"] == enabled:
                raise ValueError(f"任务「{task['name']}」已经是{'启用' if enabled else '暂停'}状态")
            task["enabled"] = enabled
            if enabled:
                task["handled_until"] = self._clock()
            write_json(self.path, tasks)
        self._record(actor, "schedule.resume" if enabled else "schedule.pause", task)
        return task

    def remove(self, task_id: str, actor: str) -> dict:
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with file_lock(self.path):
            tasks = self._load()
            task = self._find(tasks, task_id)
            write_json(self.path, [t for t in tasks if t is not task])
        self._record(actor, "schedule.remove", task)
        return task

    def _is_over(self, task: dict) -> bool:
        """只运行一次的，运行过（或错过并报告过）、暂停着到期了，隔一天就清掉。"""
        if not task.get("date"):
            return False
        at = _moment(task, date.fromisoformat(task["date"]))
        return self._clock() - at > KEEP_FINISHED_SECONDS and (at <= task["handled_until"] or not task["enabled"])

    def _record(self, actor: str, action: str, task: dict, detail: str = "", **fields) -> None:
        """任务要求的正文不进审计；群里提出的，名称由模型从正文概括，也只记编号。"""
        name = f"number={task['number']}" if task.get("number") else f"name={task['name']}"
        self.audit.append(
            actor, action, task["id"],
            f"{name} group={task['group_id']} {detail}".rstrip(), **fields,
        )

    def collect(
        self,
        enqueue: Callable[[dict, float], object],
        active: bool,
        groups: Collection[str] | None = None,
    ) -> list[str]:
        """把到点的任务交给 enqueue(任务, 触发时刻)，返回需要告诉直属上级的话。

        enqueue 须按 run_id 去重。active 为假（同事未在职）时只推进进度，
        不排队也不通知。groups 给定时只处理这些群的任务。
        """
        notes = []
        with file_lock(self.path):
            tasks = self._load()
            for task in list(tasks):
                if self._is_over(task):
                    tasks.remove(task)
                    write_json(self.path, tasks)
                    continue
                if not task["enabled"] or (groups and task["group_id"] not in groups):
                    continue
                now = self._clock()
                due = due_times(task, task["handled_until"], now)
                if not due:
                    continue
                missed = due
                if active and now - due[-1] <= late_limit(bool(task.get("text"))):
                    enqueue(task, due[-1])
                    missed = due[:-1]
                task["handled_until"] = due[-1]
                write_json(self.path, tasks)
                if not missed:
                    continue
                last = f"{datetime.fromtimestamp(missed[-1]):%Y-%m-%d %H:%M}"
                self._record(
                    "scheduler", "schedule.missed", task,
                    f"count={len(missed)} last={last}" + ("" if active else " 同事未在职"),
                    via="auto",
                )
                if active:
                    notes.append(
                        f"定时任务「{task['name']}」错过了 {len(missed)} 次（最近一次是 {last}），"
                        "当时定时任务没有在运行，隔得太久不再补跑。"
                    )
        return notes
