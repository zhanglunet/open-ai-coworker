"""免逐条审批的种类、每日上限，和按内容判断某一条能不能免（见 docs/MODEL-DESIGN.md「指定的群免逐条审批」）。

这里只看内容；档案有没有授权见 permissions.authorize_exemption，暂停、上限和放行见 exemptions。
没列在 KINDS 里的都不能免：入职、记住和教做法、工作要求、群内巡检、改动资料里已有的内容，以及要由申请人
本人确认的审批单。
"""
from __future__ import annotations

import re

from .changes import UPDATE_RECORD, wording_note
from .meetings import CREATE

TODO = "todo"
REMINDER = "reminder"
MEETING = "meeting"
WRITE = "write"
SCHEDULE = "schedule"
TIMER = "timer"  # 在群里设定时消息。不单独授权，开了定时消息免审的群就能直接设

NAMES = {TODO: "建任务", REMINDER: "任务提醒", MEETING: "约会议", WRITE: "写资料", SCHEDULE: "定时消息",
         TIMER: "设定时消息"}
KINDS = (TODO, REMINDER, MEETING, WRITE, SCHEDULE)  # 能在档案里授权的

# 超过的那几条改为逐条审批。审批卡片上写明，所以改大须让各实例重新审批
GROUP_DAILY = {TODO: 10, REMINDER: 20, MEETING: 5, WRITE: 10, SCHEDULE: 5, TIMER: 10}
PERSON_DAILY = {TODO: 3, MEETING: 3, WRITE: 5, TIMER: 3}
MAX_ATTENDEES = 10

# 资料中的日期由程序校验过格式，原话里多半是「下周三」这类说法，没法逐字比对
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}( [0-9]{2}:[0-9]{2})?")
_LINK = re.compile(r"https?://|www\.", re.IGNORECASE)


def parse_kinds(text: str) -> list[str]:
    """「建任务,约会议」换成种类；写「全部」就是每一种。"""
    names = [part.strip() for part in re.split(r"[,，、]", text) if part.strip()]
    if names == ["全部"]:
        return list(KINDS)
    by_name = {NAMES[kind]: kind for kind in KINDS}
    if unknown := [name for name in names if name not in by_name]:
        raise ValueError(f"不能免审：{'、'.join(unknown)}；可以写：{'、'.join(by_name)}，或「全部」")
    return [by_name[name] for name in dict.fromkeys(names)]


def kinds_text(kinds: list[str]) -> str:
    return "、".join(NAMES[kind] for kind in KINDS if kind in kinds)


def _plain(text: str) -> str:
    return re.sub(r"\s", "", text)


def _unsaid(change: dict) -> list[str]:
    """新增一行时，提出人的原话里没有的那几格。"""
    said, found = _plain(change["request"]), []
    shown = {cell["name"]: cell["after"] for cell in change["cells"]}
    for name, value in change["values"].items():
        if isinstance(value, bool) or _DATE.fullmatch(shown[name]):
            continue
        parts = value if isinstance(value, list) else [value if isinstance(value, str) else shown[name]]
        if any(_plain(part) not in said for part in parts):
            found.append(name)
    return found


def objection(kind: str, item: dict, meeting: dict | None = None) -> str:
    """这一条为什么仍要人批准；可以免则为空。meeting 是要改期或取消的那个会议。"""
    if kind in (TODO, WRITE) or (kind == MEETING and item["action"] == CREATE):
        # 只凭提出人自己写的话和他回复的那条消息就能办的才免，群里别的消息左右不了
        if not item.get("own_words"):
            return "要参考群里其他消息才能整理出来"
    if kind == TODO and item["similar"]:
        return f"和{'、'.join(item['similar'])}相近，可能重复"
    if kind == MEETING:
        if item["guests"]:
            return "参会人里有公司以外的人"
        if meeting is not None and meeting["requester_open_id"] != item["requester_open_id"]:
            return "不是由约这个会的人提出"
        if len(item["attendees"]) > MAX_ATTENDEES:
            return f"参会人超过 {MAX_ATTENDEES} 人"
        if item["busy"] or item["unseen"]:
            return "有人那时有安排，或没有查到忙闲"
        if item["notes"]:
            return "有需要人确认的地方"
    if kind == WRITE:
        if item["action"] == UPDATE_RECORD:
            return "要改资料里已有的内容"
        if item["content"] and wording_note(item["request"], item["content"]):
            return "要追加的内容和提出人的原话不同"
        if names := _unsaid(item):
            return f"「{'」「'.join(names)}」填的内容不在提出人的原话里"
    if kind == TIMER and _LINK.search(item["content"]):
        return "内容里有链接"
    if kind == SCHEDULE:
        if item.get("about") or item.get("todo") or not item.get("run_id"):
            return "只有定时起草的消息可以免审"
        if item.get("allow_mentions"):
            return "会 @ 人"
        if _LINK.search(item["content"]):
            return "正文里有链接"
    return ""
