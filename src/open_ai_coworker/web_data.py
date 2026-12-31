"""后台各页要显示的内容：从状态文件汇总，决定哪些正文不能显示。见 docs/WEB-DESIGN.md。

只读：不加锁、不建文件、不改权限。状态文件是整份替换写入的，不会读到半截。
每次请求新建一个 View，一次请求里档案和名册只读一遍。
"""
from __future__ import annotations

import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Mapping

from . import changes, filings, importing, meetings, onboarding, timers, todos, works
from .approval_types import by_code
from .approvals import (
    KIND_CHANGE,
    KIND_DEPARTMENT,
    KIND_DRAFT,
    KIND_FILING,
    KIND_IMPORT,
    KIND_MEETING,
    KIND_MEMORY,
    KIND_PRACTICE,
    KIND_REQUIREMENTS,
    KIND_SUPERVISOR,
    KIND_TIMER,
    KIND_TODO,
    KIND_WORK,
)
from .approvals import PENDING as REQUEST_PENDING
from .autodraft import DONE, FAILED, QUEUED, RECALLED_REASON, RUNNING, SKIPPED, JobQueue
from .drafts import AUTO_REPLY, CANCELLED, EXEMPT, PENDING, PRESET, RECALLED, REJECTED, SENDABLE, SENT
from .im import readable_mentions
from .timings import duration
from .topics import is_flagged
from .usage import DAY, PRECHECK, PRIVATE, PURPOSE_NAMES, Call, Limit, UsageLog
from .usage import MAIL as MAIL_PURPOSE
from .work_content import KIND_NAMES

QUESTION, PRIVATE_QUESTION, SCHEDULED, WRITE, TODO, MEETING, FILING, CHECK, MAIL, WORK, TIMER, MANUAL = (
    "群里提问", "私聊提问", "定时任务和巡检", "写资料", "任务", "会议", "代拟审批", "审批预审", "邮件", "PPT 和图片", "设定时消息", "其他草稿")
KINDS = (QUESTION, PRIVATE_QUESTION, SCHEDULED, WRITE, TODO, MEETING, FILING, CHECK, MAIL, WORK, TIMER, MANUAL)

R_SENT, R_DONE, R_WAITING, R_RUNNING, R_REFUSED, R_FAILED, R_OTHER = (
    "已发出", "已办成", "等批准", "处理中", "没有获批", "没有成功", "没有处理")
RESULTS = (R_SENT, R_DONE, R_WAITING, R_RUNNING, R_REFUSED, R_FAILED, R_OTHER)

ONBOARDING_NAMES = {
    onboarding.DRAFT: "还没有提交入职", onboarding.PENDING_SUPERVISOR: "等上级批准入职",
    onboarding.PENDING_DEPARTMENT: "等部门批准入职", onboarding.ACTIVE: "在职",
    onboarding.SUSPENDED: "已停用",
}
# 写资料、任务、会议、代拟审批的状态 -> 活动记录里的结果；没列出的算没有处理
_RESULTS = {
    "pending": R_WAITING, "choosing": R_WAITING, "approved": R_RUNNING, "creating": R_RUNNING,
    "writing": R_RUNNING, "sending": R_RUNNING, "open": R_DONE, "done": R_DONE, "active": R_DONE, "expired": R_REFUSED,
    "rejected": R_REFUSED, "failed": R_FAILED, "unknown": R_FAILED,
}
# 卡片或回复没送达时，草稿和提议会停在这些状态
_UNDECIDED = (PENDING, SENDABLE, meetings.CHOOSING)
_CARDS = {WRITE: KIND_CHANGE, TODO: KIND_TODO, MEETING: KIND_MEETING, FILING: KIND_FILING,
          WORK: KIND_WORK, TIMER: KIND_TIMER}
_CHANGE_STATUS = {
    changes.PENDING: "等上级批准", changes.APPROVED: "已批准，还没写", changes.REJECTED: "没有获批",
    changes.WRITING: "正在写", changes.DONE: "已写入", changes.FAILED: "没有写成",
    changes.UNKNOWN: "不知道写没写成", changes.CONFLICT: "原内容被改过，已重新送审",
}
_MEETING_ACTIONS = {meetings.CREATE: "约会议", meetings.MOVE: "改期", meetings.CANCEL: "取消会议"}

HIDDEN_PRIVATE = "私聊提问，不显示问题和回答"
HIDDEN_TOPIC = "涉及要先确认的话题，不显示问题和回答"
HIDDEN_LIMITED = "用到了限定谁能问的资料，不显示问题和回答"
HIDDEN_SENSITIVE = "敏感群，不显示内容"
HIDDEN_UNKNOWN_GROUP = "这个群已不在档案里，不显示内容"
HIDDEN_FILING = "审批单只显示种类和结果"
HIDDEN_MAIL = "私聊里查邮件，不显示要求、邮件和结果"
HIDDEN_MEETING = "不显示会议主题、参会人和时间"

_IDS = re.compile(r"\b(?:ou|on|cli)_[A-Za-z0-9_-]+")
NOT_IN_ROSTER = "不在名册里的人"
NOT_RECORDED = "没有记录提问人"  # 旧版本不记


def scrub(text: str) -> str:
    """去掉正文里的飞书账号编号和 @ 占位符。"""
    return _IDS.sub("（账号）", readable_mentions(text or ""))


def timestamp(text: str | None) -> float:
    return datetime.fromisoformat(text).timestamp() if text else 0.0


@dataclass
class Waiting:
    """等人处理的一件事。"""

    title: str
    where: str
    who: str
    since: float
    left: str  # 卡片还剩多久，或为什么点不了
    stuck: bool = False  # 没有能点的卡片
    note: str = ""


@dataclass
class Activity:
    time: float
    kind: str
    where: str
    group: str
    who: str
    result: str
    status: str
    hidden: str = ""  # 不显示正文的原因
    question: str = ""
    answer: str = ""
    steps: list[tuple[float, str]] = field(default_factory=list)


class View:
    def __init__(
        self, store, clock: Callable[[], float] = time.time, env: Mapping[str, str] | None = None,
    ):
        self.store = store
        self.now = clock()
        self.onboarding = store.coworker.load()
        self.profile = self.onboarding.profile
        self._people = store.people.list()
        names = {g: item.get("name") or "" for g, item in store.learned.groups().items()}
        names.update(store.chat_names.load())
        self._chat_names = {g: name for g, name in names.items() if name}
        self.usage_error = ""
        path = store.dir / "usage.jsonl"
        try:
            self.usage = UsageLog.from_env(path, os.environ if env is None else env)
            self.usage._clock = clock
        except ValueError as exc:  # 只含变量名，不含值
            self.usage_error = str(exc)
            self.usage = UsageLog(path, clock=clock)

    # ---- 名称 ----

    def group(self, group_id: str) -> str:
        return self._chat_names.get(group_id) or group_id

    def groups(self, group_ids) -> str:
        return "、".join(self.group(g) for g in group_ids)

    def person(self, *, person_id: str = "", open_id: str = "") -> str:
        """名册里的姓名，含已停用的；找不到时不显示编号。"""
        for person in reversed(self._people):
            if (person_id and person["id"] == person_id) or (open_id and person.get("open_id") == open_id):
                return person["name"]
        return NOT_IN_ROSTER if person_id or open_id else NOT_RECORDED

    def requester(self, item: dict) -> str:
        """提出人；记录里没有姓名的按飞书账号查名册。"""
        return (item.get("requester") or item.get("proposer")
                or self.person(open_id=item.get("requester_open_id") or item.get("proposer_open_id") or ""))

    # ---- 哪些正文不显示 ----

    def hidden_group(self, group_id: str) -> str:
        if group_id in self.profile.sensitive_groups:
            return HIDDEN_SENSITIVE
        return "" if group_id in self.profile.group_allowlist else HIDDEN_UNKNOWN_GROUP

    def hidden_draft(self, draft: dict) -> str:
        """这份草稿的正文为什么不能显示；能显示时为空串。拿不准的按不能显示算。"""
        if draft.get("private_to"):
            return HIDDEN_PRIVATE
        if is_flagged(draft):
            return HIDDEN_TOPIC
        open_documents = {d.url for d in self.profile.documents if not d.restricted}
        if draft.get("answer_to") or not set(draft.get("documents") or ()) <= open_documents:
            return HIDDEN_LIMITED
        # 用到了别的群的记忆时，那些群也要都能显示
        return next(filter(None, map(self.hidden_group, [
            draft["group_id"], *draft.get("memory_groups", ())])), "")

    def _document_names(self, urls) -> str:
        known = {d.url: d.name for d in self.profile.documents}
        return "、".join(f"「{known[url]}」" if url in known else "已撤回登记的资料" for url in urls)

    # ---- 待处理 ----

    def _left(self, request: dict | None) -> tuple[str, bool]:
        if self.onboarding.auth_mode != onboarding.AUTH_FEISHU and request is None:
            return "在命令行批准", False
        if request is None or request["status"] != REQUEST_PENDING:
            return "没有能点的卡片，请管理员重发", True
        seconds = request["expires_at"] - self.now
        if seconds <= 0:
            return "卡片已过期，请管理员重发", True
        return (f"{int(seconds // 3600)} 小时" if seconds >= 3600 else f"{int(seconds // 60) + 1} 分钟"), False

    def waiting(self) -> list[Waiting]:
        """等人处理的事，等得最久的在前。"""
        requests = {(r["kind"], r["target"]): r for r in self.store.approvals.list()}
        supervisor = self.profile.supervisor
        found: list[Waiting] = []

        def add(kind: str, target: str, title: str, where: str, since: str, who: str = supervisor,
                note: str = "") -> None:
            request = requests.get((kind, target))
            if request and request["status"] == REQUEST_PENDING and request["approver_ids"] != [""]:
                who = "、".join(self.person(person_id=p) for p in request["approver_ids"])
            if kind == KIND_FILING:
                who = "申请人本人"
            left, stuck = self._left(request)
            found.append(Waiting(scrub(title), where, who, timestamp(since) or self.now, left, stuck, note))

        status = self.onboarding.status
        if status in (onboarding.PENDING_SUPERVISOR, onboarding.PENDING_DEPARTMENT):
            department = status == onboarding.PENDING_DEPARTMENT
            kind = KIND_DEPARTMENT if department else KIND_SUPERVISOR
            request = requests.get((kind, self.profile.name))
            add(kind, self.profile.name, f"{self.profile.name}的入职审批", "档案",
                request["created_at"] if request else "",
                self.profile.department_approver if department else supervisor)
        drafters = "、".join(dict.fromkeys([supervisor, *self.profile.draft_approvers]))
        for draft in self.store.drafts.list():
            if draft["status"] not in (PENDING, SENDABLE):
                continue
            hidden = self.hidden_draft(draft)
            title = "任务提醒" if draft.get("todo") else "回复草稿"
            if not hidden:
                title += f"：{_short(draft['content'])}"
            where = "私聊" if draft.get("private_to") else self.group(draft["group_id"])
            if draft["status"] == PENDING:
                add(KIND_DRAFT, draft["id"], title, where, draft["created_at"], drafters, hidden)
            else:
                found.append(Waiting(scrub(title), where, "管理员", timestamp(draft["decided_at"]),
                                     "已批准，但没有发出", True, hidden))
        for kind, label, items, text in (
            (KIND_MEMORY, "记住", self.store.proposals.list(), "content"),
            (KIND_PRACTICE, "做法", self.store.practices.list(), "name"),
        ):
            for item in items:
                if item["status"] == PENDING:
                    hidden = self.hidden_group(item["group_id"])
                    add(kind, item["id"], label if hidden else f"{label}：{_short(item[text])}",
                        f"{self.group(item['group_id'])} · {self.requester(item)}",
                        item["created_at"], note=hidden)
        if version := self.store.requirements.pending():
            add(KIND_REQUIREMENTS, version["id"], "新的工作要求", version["created_by"], version["created_at"])
        for batch in self.store.imports.list():
            if batch["status"] in (importing.PENDING, importing.APPLYING):
                add(KIND_IMPORT, batch["id"], f"导入 {len(batch['rows'])} 条内容", batch["created_by"],
                    batch["created_at"])
        for item in self.store.changes.list(changes.PENDING):
            add(KIND_CHANGE, item["id"], f"写资料：「{item['document']}」",
                f"{self.group(item['group_id'])} · {self.requester(item)}", item["created_at"])
        for item in self.store.todos.list(todos.PENDING):
            hidden = self.hidden_group(item["group_id"])
            add(KIND_TODO, item["id"],
                f"建任务 {item['number']}" + ("" if hidden else f"：{_short(item['title'])}"),
                f"{self.group(item['group_id'])} · {self.requester(item)}", item["created_at"], note=hidden)
        for item in self.store.timers.list(timers.PENDING):
            hidden = self.hidden_group(item["group_id"])
            add(KIND_TIMER, item["id"],
                f"设定时 {item['number']}" + ("" if hidden else f"：{_short(item['name'])}"),
                f"{self.group(item['group_id'])} · {self.requester(item)}", item["created_at"], note=hidden)
        for item in self.store.meetings.list():
            where = f"{self.group(item['group_id'])} · {self.requester(item)}"
            title = f"{_MEETING_ACTIONS.get(item['action'], '会议')} {item['number']}"
            if item["status"] == meetings.PENDING:
                add(KIND_MEETING, item["id"], title, where, item["created_at"])
            elif item["status"] == meetings.CHOOSING:
                found.append(Waiting(title, where, self.requester(item), timestamp(item["created_at"]),
                                     "等提出人选时间"))
        for item in self.store.filings.list():
            fresh = self.now - timestamp(item["created_at"]) < filings.KEEP_PENDING_SECONDS
            if item["status"] == filings.PENDING and fresh:
                add(KIND_FILING, item["id"], f"代拟审批单：{item['type']}", self.group(item["group_id"]),
                    item["created_at"])
        for item in self.store.works.list(works.PENDING):
            if self.now - timestamp(item["created_at"]) < works.KEEP_PENDING_SECONDS:
                hidden, name = self.hidden_group(item["group_id"]), KIND_NAMES[item["kind"]]
                add(KIND_WORK, item["id"], f"做 {name}" if hidden else f"做 {name}：{_short(item['title'])}",
                    f"{self.group(item['group_id'])} · {self.requester(item)}", item["created_at"], note=hidden)
        return sorted(found, key=lambda w: w.since)

    # ---- 活动记录 ----

    def activities(self, days: int) -> list[Activity]:
        """最近几天的活动，新的在前。任务队列只留 7 天，更早的只有草稿和各类提议。"""
        since = self.day_start(days - 1)
        drafts = self.store.drafts.list()
        by_id = {d["id"]: d for d in drafts}
        objects = {}
        for kind, items in ((WRITE, self.store.changes.list()), (TODO, self.store.todos.list()),
                            (MEETING, self.store.meetings.list()), (FILING, self.store.filings.list()),
                            (WORK, self.store.works.list()), (TIMER, self.store.timers.list())):
            for item in items:
                objects[(kind, item["message_id"])] = item
        calls: dict[str, list[Call]] = {}
        for call in self.usage.calls():
            if call.job:
                calls.setdefault(call.job, []).append(call)
        found, seen = [], set()
        for job in JobQueue(self.store.dir / "jobs.json").list():
            if job.get("unseen"):  # 比提问先到的撤回，不是任务
                continue
            draft = by_id.get(job["draft_id"])
            kind = _job_kind(job)
            item = objects.get((kind, job["message_id"]))
            if draft:
                seen.add(draft["id"])
            if item:
                seen.add((kind, item["id"]))
            found.append(self._from_job(job, kind, draft, item, calls.get(job["message_id"], [])))
        found += [self._from_draft(d, calls.get(d.get("reply_to") or d.get("run_id") or "", []))
                  for d in drafts if d["id"] not in seen]
        found += [self._from_object(kind, item) for (kind, _), item in objects.items()
                  if (kind, item["id"]) not in seen]
        return sorted((a for a in found if a.time >= since), key=lambda a: a.time, reverse=True)

    def _from_job(self, job: dict, kind: str, draft: dict | None, item: dict | None,
                  calls: list[Call]) -> Activity:
        private = kind == MAIL or bool(job.get("private_to"))
        group_id = job["group_id"]
        if kind == CHECK:
            approval = by_code(self.profile.approval_types, job.get("code", ""))
            where, who = approval.name if approval else "已撤回登记的审批", ""
        else:
            where = "私聊" if private else self.group(group_id)
            who = (self.person(person_id=job["private_to"]) if job.get("private_to")
                   else job.get("schedule") or job.get("requester_name")
                   or self.person(open_id=job.get("asker") or job.get("requester") or ""))
        steps = [(job["asked_at"], "到点运行" if kind == SCHEDULED else "收到审批任务" if kind == CHECK
                  else "收到要求" if kind in (WRITE, TODO, MEETING, FILING, MAIL, WORK, TIMER) else "收到提问")]
        if job.get("started_at"):
            steps.append((job["started_at"], "开始处理"))
        steps += _call_steps(calls)
        activity = Activity(job["asked_at"], kind, where, "" if private or kind == CHECK else group_id, who,
                            R_OTHER, "", steps=steps)
        if draft:
            self._add_draft(activity, draft)
            if job["status"] == FAILED:
                self._add_undelivered(activity, job, KIND_DRAFT, draft)
        elif item:
            self._add_object(activity, kind, item)
            if job["status"] in (FAILED, SKIPPED) and job["reason"] != RECALLED_REASON:
                self._add_undelivered(activity, job, _CARDS[kind], item)
        else:
            activity.hidden = (HIDDEN_MAIL if kind == MAIL else HIDDEN_PRIVATE if private
                               else HIDDEN_FILING if kind in (FILING, CHECK) else HIDDEN_MEETING if kind == MEETING else self.hidden_group(group_id))
            if job["status"] in (QUEUED, RUNNING):
                activity.result = R_RUNNING
                activity.status = "排队中" if job["status"] == QUEUED else "正在处理"
            elif job["status"] == DONE:
                activity.result, activity.status = R_DONE, "已处理"
            else:
                activity.result = R_FAILED if job["status"] == FAILED else R_OTHER
                activity.status = self._reason(activity, job)
            if job["finished_at"]:
                activity.steps.append((job["finished_at"], activity.status))
        return activity

    @staticmethod
    def _reason(activity: Activity, job: dict) -> str:
        """没有办成的原因。原因里可能带着正文，正文不能显示时原因也不显示。"""
        reason = job["reason"] if job["reason"] == RECALLED_REASON or not activity.hidden else ""
        return scrub(reason) or f"{activity.result}，管理员可用 model jobs 看原因"

    def _add_undelivered(self, activity: Activity, job: dict, card: str, item: dict) -> None:
        """草稿或提议已保存，但审批卡片或回复没有发出去。之后重发了卡片、有人处理过的，以现在的状态为准。"""
        failed_at = job["finished_at"] or job["asked_at"]
        handled = item["status"] not in _UNDECIDED or timestamp(item.get("decided_at")) > failed_at or any(
            r["kind"] == card and r["target"] == item["id"] and r["status"] == REQUEST_PENDING
            and timestamp(r["created_at"]) > failed_at for r in self.store.approvals.list())
        now = activity.result, activity.status
        activity.result = R_FAILED
        activity.status = self._reason(activity, job)
        activity.steps.append((failed_at, activity.status))
        activity.steps.sort(key=lambda step: step[0])
        if handled:
            activity.result, activity.status = now

    def _from_draft(self, draft: dict, calls: list[Call]) -> Activity:
        kind = (PRIVATE_QUESTION if draft.get("private_to") else TODO if draft.get("todo")
                else SCHEDULED if draft.get("run_id") else QUESTION if draft.get("reply_to") else MANUAL)
        private = kind == PRIVATE_QUESTION
        who = (self.person(person_id=draft["private_to"]) if private
               else (draft.get("answer_person") or {}).get("name")
               or draft.get("schedule") or ("" if kind == QUESTION else scrub(draft["created_by"])))
        activity = Activity(
            timestamp(draft["created_at"]), kind, "私聊" if private else self.group(draft["group_id"]),
            "" if private else draft["group_id"], who, R_OTHER, "", steps=_call_steps(calls))
        self._add_draft(activity, draft)
        return activity

    def _add_draft(self, activity: Activity, draft: dict) -> None:
        activity.hidden = self.hidden_draft(draft)
        if not activity.hidden:
            activity.question, activity.answer = scrub(draft.get("question", "")), scrub(draft["content"])
        used = []
        if draft.get("source_groups") and draft.get("private_to"):
            used.append(f"可用的群：{self.groups(draft['source_groups'])}")
        if draft.get("documents"):
            used.append(f"读了资料：{self._document_names(draft['documents'])}")
        if draft.get("memory_groups"):
            used.append(f"用了别的群的记忆：{self.groups(draft['memory_groups'])}")
        if draft.get("practice_ids"):
            used.append(f"参考了 {len(draft['practice_ids'])} 套做法")
        activity.steps.append((timestamp(draft["created_at"]), "；".join(["写好草稿", *used])))
        by, status = draft["decided_by"], draft["status"]
        if draft["decided_at"]:
            activity.steps.append((timestamp(draft["decided_at"]), (
                "按档案授权直接回复，没有人逐条看过" if by == AUTO_REPLY
                else "免审，由程序放行，没有人逐条看过" if by == EXEMPT
                else "设定时已批准过原文，到点照发" if by == PRESET else RECALLED_REASON if by == RECALLED
                else "定时消息已取消" if by == CANCELLED
                else f"{scrub(by)} {'拒绝' if status == REJECTED else '批准'}")))
        if draft["sent_at"]:
            to = "私聊发给提问人" if draft.get("private_to") or draft.get("answer_to") else "发到群里"
            activity.steps.append((timestamp(draft["sent_at"]), to))
        activity.result, activity.status = {
            PENDING: (R_WAITING, "等批准"), SENDABLE: (R_WAITING, "已批准，但没有发出"),
            SENT: (R_SENT, "已发出"),
        }.get(status, (R_OTHER, RECALLED_REASON) if by == RECALLED
           else (R_OTHER, "定时消息已取消") if by == CANCELLED else (R_REFUSED, "没有获批"))

    def _from_object(self, kind: str, item: dict) -> Activity:
        at = timestamp(item["created_at"])
        activity = Activity(at, kind, self.group(item["group_id"]), item["group_id"],
                            "" if kind == FILING else self.requester(item), R_OTHER, "")
        self._add_object(activity, kind, item)
        return activity

    def _add_object(self, activity: Activity, kind: str, item: dict) -> None:
        names = {WRITE: _CHANGE_STATUS, TODO: todos.STATUS_NAMES, MEETING: meetings.STATUS_NAMES,
                 FILING: filings.STATUS_NAMES, WORK: works.STATUS_NAMES, TIMER: timers.STATUS_NAMES}[kind]
        activity.result = _RESULTS.get(item["status"], R_OTHER)
        activity.status = names.get(item["status"], item["status"])
        if kind == FILING:
            activity.hidden, activity.who = HIDDEN_FILING, ""
            made = f"代拟审批单：{item['type']}"
        elif kind == MEETING:
            activity.hidden = HIDDEN_MEETING
            made = f"整理成提议：{_MEETING_ACTIONS.get(item['action'], '会议')} {item['number']}"
        elif kind == WORK:
            activity.hidden = self.hidden_group(item["group_id"])
            made = f"做好{KIND_NAMES[item['kind']]}" + ("" if activity.hidden else f"：{scrub(item['title'])}")
        elif kind == TIMER:
            activity.hidden = self.hidden_group(item["group_id"])
            made = f"整理成定时 {item['number']}" + ("" if activity.hidden else f"：{scrub(item['name'])}")
        elif kind == TODO:
            activity.hidden = self.hidden_group(item["group_id"])
            made = f"整理成任务 {item['number']}" + ("" if activity.hidden else f"：{scrub(item['title'])}")
        else:
            activity.hidden = self.hidden_group(item["group_id"])
            made = f"整理成提议：写「{item['document']}」"
        activity.steps.append((timestamp(item["created_at"]), made))
        if item.get("decided_at"):
            by = "申请人" if kind == FILING else scrub(item.get("decided_by") or "")
            verb = (("没有提交" if item["status"] == filings.REJECTED else "确认") if kind == FILING
                    else "拒绝" if item["status"] == "rejected" else "批准")
            activity.steps.append((timestamp(item["decided_at"]), "免审，由程序放行，没有人逐条看过" if by == EXEMPT
                                   else f"{by} {verb}".strip()))
        if at := timestamp(item.get("finished_at") or item.get("closed_at")):
            activity.steps.append((at, activity.status))

    # ---- 数字 ----

    def day_start(self, days_ago: int = 0) -> float:
        """服务器本地时区几天前的零点。"""
        today = datetime.fromtimestamp(self.usage.period_start(DAY))
        return (today - timedelta(days=days_ago)).timestamp()

    def answered(self, days: int = 7) -> list[tuple[datetime, int]]:
        """每天发出的回答数，从早到晚，最后一项是今天。只算提问的回答，不算定时任务和提醒。"""
        counts = Counter(
            datetime.fromtimestamp(timestamp(d["sent_at"])).date() for d in self.store.drafts.list()
            if d["status"] == SENT and d["sent_at"] and d.get("reply_to"))
        starts = [datetime.fromtimestamp(self.day_start(ago)) for ago in range(days - 1, -1, -1)]
        return [(day, counts[day.date()]) for day in starts]

    def failed_today(self) -> list[Activity]:
        return [a for a in self.activities(1) if a.result == R_FAILED]

    def last_activity(self) -> float:
        """最近一次有记录的活动；没有为 0。只说明有过活动，不说明服务现在是否在运行。"""
        times = [call.time for call in self.usage.calls()]
        for draft in self.store.drafts.list():
            times += [timestamp(draft[key]) for key in ("created_at", "decided_at", "sent_at")]
        for job in JobQueue(self.store.dir / "jobs.json").list():
            times += [job["asked_at"], job["finished_at"] or 0]
        return max(times, default=0)

    def limits(self) -> list[tuple[Limit, int]]:
        return self.usage.used()

    def usage_rows(self, by: str, days: int) -> list[tuple[str, dict]]:
        """按 day / group / purpose / model 分组的用量。除按天外，token 多的在前。"""
        # 记录用途之前的旧记录，按私聊草稿认出是哪些会话
        private = {d["group_id"] for d in self.store.drafts.list() if d.get("private_to")}

        def group_name(call: Call) -> str:
            # 私聊会话和审批没有群名，合在一起
            if call.purpose in (PRIVATE, PRECHECK, MAIL_PURPOSE):
                return PURPOSE_NAMES[call.purpose]
            if call.group in private:
                return PURPOSE_NAMES[PRIVATE]
            return self.group(call.group)

        key = {
            "day": lambda c: f"{datetime.fromtimestamp(c.time):%Y-%m-%d}", "group": group_name,
            "purpose": lambda c: PURPOSE_NAMES.get(c.purpose, c.purpose), "model": lambda c: c.model,
        }[by]
        groups: dict[str, list[Call]] = {}
        for call in self.usage.calls(self.day_start(days - 1)):
            groups.setdefault(key(call), []).append(call)
        rows = [(name, self.usage.summarize(calls)) for name, calls in groups.items()]
        if by == "day":
            return sorted(rows, reverse=True, key=lambda row: row[0])
        return sorted(rows, key=lambda row: row[1]["input_tokens"] + row[1]["output_tokens"], reverse=True)


def _short(text: str, most: int = 40) -> str:
    text = " ".join(text.split())
    return text if len(text) <= most else text[:most] + "…"


def _job_kind(job: dict) -> str:
    if job.get("private_to"):
        return PRIVATE_QUESTION
    if job.get("task_id"):
        return CHECK
    if job.get("schedule_id"):
        return SCHEDULED
    for key, kind in (("write_to", WRITE), ("todo", TODO), ("meeting", MEETING), ("filing", FILING), ("mail", MAIL),
                      ("work", WORK), ("timer", TIMER)):
        if job.get(key):
            return kind
    return QUESTION


def _call_steps(calls: list[Call]) -> list[tuple[float, str]]:
    if not calls:
        return []
    tokens = sum(c.tokens for c in calls)
    return [(min(c.time for c in calls),
             f"请求模型 {len(calls)} 次，用时 {duration(sum(c.seconds for c in calls))}"
             + (f"，{tokens} token" if tokens else ""))]
