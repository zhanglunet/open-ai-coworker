"""免逐条审批：档案授权的群里，符合条件的操作由程序放行，不发审批卡片（见 docs/MODEL-DESIGN.md）。

放行前依次核对：档案授权（两道入职审批通过的）、直属上级有没有暂停、内容（exemption_rules）、飞书里这个群
现在没有外部人员、每日上限。任何一项不符，或者查不到，就照旧发卡片，并在卡片上写明原因。

每次放行都记审计，decided_by 记为 EXEMPT 而不是某个人；每天汇总给直属上级一次。直属上级私聊一句话就能暂停，
立即生效；恢复也只能由他来，且不会超出入职审批批准过的范围。

加锁顺序：coworker → exemptions，coworker → todos、meetings、changes、timers 或 drafts。
"""
from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import changes, meetings, timers, todos
from .audit import AuditLog
from .changes import ChangeStore
from .coworker import CoworkerStore
from .drafts import EXEMPT, PENDING, SENT, DraftQueue
from .exemption_rules import (
    GROUP_DAILY, KINDS, MEETING, NAMES, PERSON_DAILY, REMINDER, SCHEDULE, TIMER, TODO, WRITE, kinds_text,
    objection,
)
from .feishu import FeishuError
from .meetings import MeetingStore
from .permissions import Decision, authorize_draft, authorize_exemption
from .profile import CoworkerProfile
from .schedules import describe
from .storage import file_lock, write_json
from .timers import TimerStore, timer_name
from .todos import TodoStore

KEEP_SECONDS = 31 * 86400
REPORT_HOUR = 18
REPORT_RETRY_SECONDS = 10 * 60
MAX_LISTED = 30
MAX_CONTENT_CHARS = 80

SHOW, PAUSE, RESUME = "show", "pause", "resume"
_COMMANDS = tuple((action, re.compile(pattern + r"\s*(?P<number>[0-9]{1,3})?\s*[。.!！]?")) for action, pattern in (
    (PAUSE, r"(?:关闭|关掉|暂停|停止)\s*免审"), (RESUME, r"恢复\s*免审"), (SHOW, r"(?:查看)?\s*免审(?:记录|情况)?")))


def parse_command(text: str) -> tuple[str, int] | None:
    """「免审」「关闭免审」「关闭免审 2」「恢复免审 2」：(动作, 第几个群)，没写为 0。"""
    for action, pattern in _COMMANDS:
        if match := pattern.fullmatch((text or "").strip()):
            return action, int(match["number"] or 0)
    return None


@dataclass(frozen=True)
class Release:
    """released 为真是已放行。否则 reason 是开了免审、但这一条仍要批准的原因；没开的为空。"""

    released: bool
    reason: str = ""


class ExemptionStore:
    """exemptions.json：paused 是暂停了的群；log 是最近放行过的，算每日上限和写汇总用；reported_at 是汇总到了哪一刻。"""

    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> dict:
        if not self.path.exists():
            return {"paused": [], "log": [], "reported_at": 0.0}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not {"paused", "log", "reported_at"} <= set(data):
            raise ValueError("免审的文件格式错误")
        return data

    def paused(self) -> list[str]:
        return self._load()["paused"]

    def entries(self, since: float = 0.0) -> list[dict]:
        return [e for e in self._load()["log"] if e["at"] > since]

    def set_paused(self, groups: list[str], paused: bool, actor: str, **identity) -> None:
        with file_lock(self.path):
            data = self._load()
            others = [g for g in data["paused"] if g not in groups]
            data["paused"] = others + groups if paused else others
            write_json(self.path, data)
        for group in groups:
            self.audit.append(actor, "exempt.pause" if paused else "exempt.resume", group, **identity)

    def take(self, kind: str, group_id: str, person: str, target: str) -> str:
        """占用一次今天的名额；暂停了或用完了返回原因，此时不占用。"""
        now = self._clock()
        today = datetime.fromtimestamp(now).date()
        with file_lock(self.path):
            data = self._load()
            if group_id in data["paused"]:
                return "免审已暂停"
            used = [e for e in data["log"] if e["kind"] == kind and e["group_id"] == group_id
                    and datetime.fromtimestamp(e["at"]).date() == today]
            if len(used) >= GROUP_DAILY[kind]:
                return f"这个群今天免审的{NAMES[kind]}已满 {GROUP_DAILY[kind]} 次"
            limit = PERSON_DAILY.get(kind)
            if limit and sum(e["person"] == person for e in used) >= limit:
                return f"提出人今天免审的{NAMES[kind]}已满 {limit} 次"
            data["log"] = [e for e in data["log"] if now - e["at"] < KEEP_SECONDS] + [
                {"at": now, "kind": kind, "group_id": group_id, "person": person, "target": target}]
            write_json(self.path, data)
        return ""

    def due_report(self) -> tuple[float, list[dict]]:
        """该汇总的那一刻和其中的记录；还没到时候，或没有新的，记录为空。"""
        now = self._clock()
        at = datetime.fromtimestamp(now).replace(hour=REPORT_HOUR, minute=0, second=0, microsecond=0)
        if at.timestamp() > now:
            at -= timedelta(days=1)
        data = self._load()
        return at.timestamp(), [e for e in data["log"] if data["reported_at"] < e["at"] <= at.timestamp()]

    def reported(self, at: float) -> None:
        with file_lock(self.path):
            data = self._load()
            data["reported_at"] = max(at, data["reported_at"])
            write_json(self.path, data)


class Exempter:
    """is_internal(群 ID) 向飞书核对群里现在没有外部人员；alert(text) 私聊直属上级，返回是否送达；
    note(对象 ID, 原因) 记下没能免审的原因，发卡片时写上；group_name(群 ID) 返回给人看的群名。"""

    def __init__(
        self, store: ExemptionStore, coworker: CoworkerStore, todos: TodoStore, meetings: MeetingStore,
        changes: ChangeStore, drafts: DraftQueue, timers: TimerStore, is_internal: Callable[[str], bool],
        alert: Callable[[str], object], note: Callable[[str, str], None] = lambda target, reason: None,
        group_name: Callable[[str], str] = str, clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self._coworker = coworker
        self._items = {TODO: todos, MEETING: meetings, WRITE: changes, REMINDER: drafts, SCHEDULE: drafts,
                       TIMER: timers}
        self._is_internal = is_internal
        self._note = note
        self.alert = alert
        self._group_name = group_name
        self._clock = clock
        self._next_report = 0.0

    # ---- 放行 ----

    def applies(self, kind: str, group_id: str) -> bool:
        """这个群的这种操作现在是否免审。只看授权和暂停，用来决定怎么整理要求。"""
        return (authorize_exemption(self._coworker.load(), group_id, kind).allowed
                and group_id not in self.store.paused())

    def _objection(self, kind: str, item: dict) -> str:
        meeting = (self._items[MEETING].get(item["meeting_id"])
                   if kind == MEETING and item["action"] != meetings.CREATE else None)
        return objection(kind, item, meeting)

    def release(self, kind: str, target: str) -> Release:
        """能免就放行（把提议或草稿改为已批准），由调用方接着执行。"""
        item = self._items[kind].get(target)
        group_id = item["group_id"]
        if not authorize_exemption(self._coworker.load(), group_id, kind).allowed:
            return Release(False)
        reason = "免审已暂停" if group_id in self.store.paused() else self._objection(kind, item)
        if not reason:
            try:
                reason = "" if self._is_internal(group_id) else "飞书显示群里有外部人员，或没能确认没有"
            except (FeishuError, OSError, ValueError) as exc:
                print(f"[exempt] 没能核对群 {group_id}：{exc}", file=sys.stderr)
                reason = "没能向飞书确认群里没有外部人员"
        if not reason:
            with self._coworker.locked():  # 核对期间可能被停用或收回授权
                onboarding = self._coworker.load()
                decision = authorize_exemption(onboarding, group_id, kind, item)
                if decision.allowed and self._items[kind].get(target)["status"] != PENDING:
                    raise ValueError("这一条已经处理过")
                reason = ("" if decision.allowed else decision.reason) or self.store.take(
                    kind, group_id, item.get("requester_open_id", ""), target)
                if not reason:
                    detail = f"supervisor={onboarding.profile.supervisor} exempt={kind}"
                    if kind in (REMINDER, SCHEDULE):
                        self._items[kind].approve_auto(target, detail, EXEMPT)
                    else:
                        self._items[kind].decide(target, True, EXEMPT, via="auto")
                        self.store.audit.append(EXEMPT, "exempt.release", target,
                                                f"group={group_id} {detail}", via="auto")
                    return Release(True)
        self._note(target, reason)
        return Release(False, reason)

    def confirm(self, kind: str, item: dict) -> None:
        """动手之前的最后一次核对：放行之后被关掉或收回授权的，抛 ValueError，不再办。"""
        decision = authorize_exemption(self._coworker.load(), item["group_id"], kind, item)
        if not decision.allowed:
            raise ValueError(decision.reason)
        if item["group_id"] in self.store.paused():
            raise ValueError("免审刚被关闭")

    def authorize_send(self, draft: dict) -> Decision:
        """发送免审的提醒或定时消息之前再核对一次。"""
        kind = REMINDER if draft.get("todo") else SCHEDULE
        onboarding = self._coworker.load()
        decision = authorize_exemption(onboarding, draft["group_id"], kind, draft)
        if not decision.allowed:
            return decision
        if draft["group_id"] in self.store.paused():
            return Decision(False, "免审已暂停")
        if reason := self._objection(kind, draft):
            return Decision(False, reason)
        return authorize_draft(onboarding, draft)

    # ---- 给直属上级看 ----

    def _line(self, entry: dict) -> str:
        at = f"{datetime.fromtimestamp(entry['at']):%m-%d %H:%M}"
        kind = entry["kind"]
        try:
            item = self._items[kind].get(entry["target"])
        except KeyError:
            return f"{at} {NAMES[kind]}（记录已不在）"
        if kind == TODO:
            what, state = f"任务 {item['number']}「{item['title']}」给 {item['assignee']}", todos.STATUS_NAMES[item["status"]]
        elif kind == MEETING:
            what = f"{meetings.ACTION_NAMES[item['action']]}：会议 {item['number']}「{item['title']}」"
            state = meetings.STATUS_NAMES[item["status"]]
        elif kind == WRITE:
            what = f"「{item['document']}」" + ("新增一行" if item["action"] == changes.ADD_RECORD else "末尾追加")
            state = {changes.DONE: "已写入", changes.UNKNOWN: "不知道写没写成"}.get(item["status"], "没有写入")
        elif kind == TIMER:
            content = " ".join(item["content"].split())
            content = content[:MAX_CONTENT_CHARS] + ("……" if len(content) > MAX_CONTENT_CHARS else "")
            what = (f"{timer_name(item)}（{describe(item)}），到点"
                    + (f"发「{content}」" if item["mode"] == timers.FIXED else f"按「{content}」起草"))
            state = timers.STATUS_NAMES[item["status"]]
        else:
            what = item["todo"]["note"] if kind == REMINDER else item["schedule"]
            state = "已发出" if item["status"] == SENT else "没有发出"
        who = f"，{item['requester'] or '群成员'}提出" if "requester" in item else ""
        return f"{at} {NAMES[kind]}：{what}{who}，{state}"

    def _listing(self, entries: list[dict]) -> list[str]:
        lines = []
        for group in dict.fromkeys(e["group_id"] for e in entries):
            lines.append(f"群「{self._group_name(group)}」：")
            lines += ["- " + self._line(e) for e in entries if e["group_id"] == group]
        return lines[:MAX_LISTED] + ([f"还有 {len(lines) - MAX_LISTED} 行没有列出"] if len(lines) > MAX_LISTED else [])

    def report(self) -> None:
        """每天汇总一次给直属上级；没送达的隔一会儿再试。"""
        if self._clock() < self._next_report:
            return
        at, entries = self.store.due_report()
        if not entries:
            return
        text = "\n".join([f"免审汇总：有 {len(entries)} 件没有逐条问你，已经直接办了。", *self._listing(entries),
                          *(["不要的定时消息，在群里 @我 说「取消定时 编号」。"] if any(e["kind"] == TIMER for e in entries) else []),
                          "要关掉，私聊我说「关闭免审」，立即生效；说「免审」看现在开了哪些。"])
        if self.alert(text):
            self.store.reported(at)
        else:
            self._next_report = self._clock() + REPORT_RETRY_SECONDS

    def command(self, action: str, number: int, actor: str, **identity) -> str:
        """处理直属上级私聊的指令，返回答复。调用方须先确认是他本人。"""
        profile = self._coworker.load().profile
        groups = list(profile.exemptions)
        if not groups:
            return "没有给任何群开免审，都要逐条批准。"
        if number > len(groups):
            return f"没有第 {number} 个群，请说「免审」看编号。"
        if action != SHOW:
            chosen = [groups[number - 1]] if number else groups
            self.store.set_paused(chosen, action == PAUSE, actor, **identity)
            names = "、".join(f"「{self._group_name(g)}」" for g in chosen)
            return (f"已关闭{names}的免审，马上生效，之后每件都会先问你。已经办了的不受影响。说「恢复免审」可以再打开。"
                    if action == PAUSE else f"已恢复{names}的免审，范围还是入职审批批准过的那些。")
        paused = self.store.paused()
        today = datetime.fromtimestamp(self._clock()).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        entries = self.store.entries(today)
        return "\n".join([
            "开了免审的群：",
            *(f"{n}. 「{self._group_name(g)}」{kinds_text(profile.exemptions[g])}{'（已关闭）' if g in paused else ''}"
              for n, g in enumerate(groups, 1)),
            *(["今天直接办了的：", *self._listing(entries)] if entries else ["今天还没有直接办过。"]),
            "「关闭免审」全部关掉，「关闭免审 1」只关第 1 个，「恢复免审」再打开。"])


def confirm_exempt(exempter: Exempter | None, kind: str, item: dict) -> None:
    """建任务、办会议、写资料的前一刻调用；人批准的不受影响，核对不了的不办。"""
    if item["decided_by"] != EXEMPT:
        return
    if exempter is None:
        raise ValueError("没能核对免审")
    exempter.confirm(kind, item)


def exemption_lines(profile: CoworkerProfile) -> list[str]:
    """入职审批卡片上的说明。"""
    if not profile.exemptions:
        return []
    used = [kind for kind in KINDS if any(kind in kinds for kinds in profile.exemptions.values())]
    if SCHEDULE in used:
        used.append(TIMER)
    limits = "；".join(f"{NAMES[k]} {GROUP_DAILY[k]} 次" + (f"（每人 {PERSON_DAILY[k]} 次）" if k in PERSON_DAILY else "")
                      for k in used)
    explain = {
        TODO: "建任务：只凭提出人自己写的话和他回复的那条消息就能整理出来的才免",
        REMINDER: "任务提醒：固定文字，只 @ 任务负责人",
        MEETING: "约会议：同上，且参会人都有空、不超过 10 人；改期和取消只限约会的人自己提",
        WRITE: "写资料：只限在登记的可写资料里新增一行、在文末追加，且照提出人的原话写；改已有内容仍要批准",
        SCHEDULE: "定时消息：由 AI 按固定要求起草，直接发到群里，发出前没有人看过；含链接的仍要批准",
        TIMER: "设定时消息：群成员说一句就设上，可以每天或每周重复，设之前没有人看过；含链接的仍要批准。"
               "提出人或直属上级能取消；关闭免审后，到点先问直属上级",
    }
    return [
        "注意：下面这些群里写明的操作不再逐条问直属上级，由程序核对后直接办，任何群成员都可以提出。敏感群和有外部人员的群不能开：",
        *(f"{group}：{kinds_text(kinds)}" for group, kinds in profile.exemptions.items()),
        *(explain[kind] for kind in used),
        f"每个群每天最多：{limits}。超过的、不符合条件的，照旧发卡片。每天 {REPORT_HOUR} 点汇总给直属上级；"
        "直属上级私聊它说「关闭免审」立即停用",
    ]
