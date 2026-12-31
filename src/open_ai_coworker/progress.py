"""群里向它提过的写资料、建任务、约会议、设定时消息的要求，办到哪一步了。

结果只私聊告诉提出人，群消息里看不到。只看群消息，模型会把提了还没批准的当成已经办好，把已经办好的当成
还没做完，所以由程序按提议的状态附在消息上。回答会发到群里：没有获批的只说没有办成，不说是谁没批。
"""
from __future__ import annotations

from typing import Callable

from . import changes, meetings, timers, todos
from .changes import ChangeStore
from .im import remove_mention
from .meetings import MeetingStore
from .timers import TimerStore
from .todos import TodoStore

KEY = "办理情况"

_CHANGES = {
    changes.PENDING: "还没写入，在等批准", changes.APPROVED: "还没写完", changes.WRITING: "还没写完",
    changes.DONE: "已经写入", changes.UNKNOWN: "不知道有没有写成",
}
_TODOS = {
    todos.PENDING: "还没建，在等批准", todos.APPROVED: "还没建", todos.CREATING: "还没建", todos.OPEN: "任务已建，还没办完",
    todos.DONE: "任务已办完", todos.CANCELLED: "任务已建，后来不办了", todos.GONE: "任务已建，后来删除了",
    todos.UNKNOWN: "不知道有没有建成",
}
_MEETINGS = {
    meetings.CHOOSING: "还没办，在等提出人选时间", meetings.PENDING: "还没办，在等批准", meetings.APPROVED: "还没办",
    meetings.SENDING: "还没办", meetings.REPLACED: "没有办，后来另提了要求", meetings.OPEN: "会议已约好",
    meetings.DONE: "已办成", meetings.CANCELLED: "约好后取消了", meetings.GONE: "约好后删除了",
    meetings.UNKNOWN: "不知道有没有办成",
}
_TIMERS = {timers.PENDING: "还没设，在等批准", timers.ACTIVE: "定时消息已设好", timers.CANCELLED: "定时消息后来取消了"}
_NOT_WRITTEN, _NOT_CREATED, _NOT_DONE, _NOT_SET = "没有写入", "没有建任务", "没有办成", "没有设定时消息"


def asked_text(record: dict, bot_id: str) -> str:
    """收件箱记录里去掉 @ 本机器人之后的文字；没有 @ 它的为空。"""
    mentions = record.get("mentions") or []
    if not bot_id or bot_id not in mentions:
        return ""
    text = record["text"]
    for key, mentioned in zip(record.get("mention_keys") or [], mentions):
        if mentioned == bot_id:
            text = remove_mention(text, key)
    return text


def progress_notes(
    change_store: ChangeStore, todo_store: TodoStore, meeting_store: MeetingStore, bot_id: str = "",
    timer_store: TimerStore | None = None,
) -> Callable[[dict], dict]:
    """返回 note(收件箱记录)，给 drafting.recent_messages 用。没有整理成提议的要求按固定说法认，要有 bot_id。"""
    states: dict[str, str] = {}
    # 同一条消息有几条提议的，后面的是最近一次
    for item in change_store.list():
        states[item["message_id"]] = _CHANGES.get(item["status"], _NOT_WRITTEN)
    for item in todo_store.list():
        states[item["message_id"]] = _TODOS.get(item["status"], _NOT_CREATED)
    for item in meeting_store.list():
        for message_id in (item["message_id"], item["chosen_by"]):
            states[message_id] = _MEETINGS.get(item["status"], _NOT_DONE)
    for item in timer_store.list() if timer_store else ():
        states[item["message_id"]] = _TIMERS.get(item["status"], _NOT_SET)
    states.pop("", None)

    def note(record: dict) -> dict:
        if state := states.get(record.get("message_id")):
            return {KEY: state}
        text = asked_text(record, bot_id)
        if not text:
            return {}
        if todos.parse_create(text):
            return {KEY: _NOT_CREATED}
        meeting = meetings.parse_request(text)
        if meeting and meeting[0] in (meetings.CREATE, meetings.MOVE, meetings.CANCEL):
            return {KEY: _NOT_DONE}
        if changes.parse_request(text):
            return {KEY: _NOT_WRITTEN}
        return {KEY: _NOT_SET} if timer_store and timers.parse_request(text) else {}

    return note
