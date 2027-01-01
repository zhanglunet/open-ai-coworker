"""卡片审批：入职两道审批、草稿、群里提出的记忆和做法、工作要求、写资料的提议、建任务和约会议的提议，请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。

另有两种不由上级裁决：代拟的飞书审批单只能由申请人本人确认，预审结果的登记只能由收到意见的审批人点。

审批人身份来自飞书回调的 open_id，不接受任何人自报姓名。点击时
在锁内重新核对：点击人、有效期、所批内容、AI 同事当前状态。
每个请求只能处理一次，重复点击或重复推送不会重复生效。

加锁顺序：approvals → coworker → imports → drafts、requirements、practices、changes、todos、meetings、filings、works、prechecks、timers → schedules 或 proposals → memory
（见 coworker 模块）；开通通知为 coworker → notices。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .changes import ADD_RECORD, APPEND, FIXED_KEYS, UPDATE_RECORD, ChangeStore, wording_note
from .changes import PENDING as CHANGE_PENDING
from .coworker import CoworkerStore, Handover
from .drafts import PENDING as DRAFT_PENDING
from .drafts import CANCELLED, RECALLED, DraftQueue
from .exemption_rules import SCHEDULE as EXEMPT_SCHEDULE
from .exemptions import exemption_lines
from .filings import FIXED_KEYS as FILING_KEYS
from .filings import PENDING as FILING_PENDING
from .filings import FilingStore
from .im import has_mentions, mentions_everyone
from .importing import APPLYING as IMPORT_APPLYING
from .importing import PENDING as IMPORT_PENDING
from .importing import ImportChanged, Imports, item_text
from .meetings import CREATE as MEETING_CREATE
from .meetings import FIXED_KEYS as MEETING_KEYS
from .meetings import MOVE as MEETING_MOVE
from .meetings import PENDING as MEETING_PENDING
from .meetings import MeetingStore, span_text
from .notices import NoticeStore, describe as describe_notice
from .onboarding import (
    AUTH_FEISHU,
    PENDING_DEPARTMENT,
    PENDING_SUPERVISOR,
    InvalidTransition,
    Onboarding,
)
from .people import PeopleStore
from .permissions import (
    LEARN_LOOKBACK_DAYS,
    PATROL_LOOKBACK_DAYS,
    PATROL_MAX_MESSAGES,
    READ_GROUP_SCOPE,
    Decision,
    authorize_draft,
    authorize_filing,
    authorize_making,
    authorize_group_action,
    authorize_meeting,
    authorize_precheck,
    authorize_private_reply,
    authorize_scheduling,
    authorize_todo,
    authorize_write,
)
from .prechecks import SAVING, SENT, PrecheckStore
from .practices import PENDING as PRACTICE_PENDING
from .practices import PracticeChanged, PracticeStore
from .profile import CoworkerProfile
from .proposals import PENDING as PROPOSAL_PENDING
from .proposals import MemoryProposals
from .requirements import PENDING as REQUIREMENTS_PENDING
from .requirements import RequirementStore
from .schedules import describe as describe_schedule
from .storage import file_lock, write_json
from .timers import FIXED as TIMER_FIXED
from .timers import FIXED_KEYS as TIMER_KEYS
from .timers import PENDING as TIMER_PENDING
from .timers import TimerStore, timer_name
from .todos import FIXED_KEYS as TODO_KEYS
from .todos import MAX_REMINDERS, TodoStore, due_text
from .todos import PENDING as TODO_PENDING
from .topics import confirmation_lines, confirmers, is_flagged, is_outdated
from .work_content import IMAGE, KIND_NAMES, outline
from .works import FIXED_KEYS as WORK_KEYS
from .works import PENDING as WORK_PENDING
from .works import WorkStore

APPROVE = "approve"
REJECT = "reject"

KIND_DRAFT = "draft"
KIND_SUPERVISOR = "onboard_supervisor"
KIND_DEPARTMENT = "onboard_department"
KIND_MEMORY = "memory"
KIND_REQUIREMENTS = "requirements"
KIND_PRACTICE = "practice"
KIND_CHANGE = "change"
KIND_TODO = "todo"
KIND_MEETING = "meeting"
KIND_WORK = "work"  # 做好的 PPT 或信息图，发到群里之前
KIND_TIMER = "timer"  # 群里提出的定时消息，设上之前
KIND_FILING = "filing"  # 代拟的飞书审批单，申请人本人确认
KIND_IMPORT = "import"
KIND_PRECHECK = "precheck"  # 把预审结果登记到表格，收到意见的审批人点
_MEMORY_KIND_NAMES = {"rule": "规则", "skill": "方法", "fact": "事实"}
_PRACTICE_STALE = "这套做法已有变化，这张卡片已作废，请让管理员重发"
_ONBOARD_STAGES = {PENDING_SUPERVISOR: KIND_SUPERVISOR, PENDING_DEPARTMENT: KIND_DEPARTMENT}

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
VOID = "void"  # 未送达、被新请求取代或对象已另行处理

REQUEST_TTL_SECONDS = 24 * 3600


class _Stale(Exception):
    """审批对象已不在待审状态，请求应作废。"""


@dataclass(frozen=True)
class Ticket:
    """新建的审批请求，以及要展示给审批人的内容。"""

    request: dict
    lines: list[str]
    approvers: list[dict]
    person_open_id: str = ""  # 卡片上展示的提出人；建任务时是负责人，约会议时没有


@dataclass(frozen=True)
class Outcome:
    """一次点击的处理结果。decided 为真才表示裁决生效。"""

    message: str
    decided: bool = False
    request: dict = field(default_factory=dict)
    person: dict = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)

    @property
    def approved(self) -> bool:
        return self.decided and self.request["status"] == APPROVED


def _digest(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _draft_digest(draft: dict) -> str:
    parts = [draft["group_id"], draft["content"], draft["created_by"]]
    if draft.get("reply_to"):
        parts += [draft["reply_to"], draft["question"]]
    if draft.get("run_id"):
        parts += [draft["run_id"], draft["schedule"], draft["question"]]
    if draft.get("practice_note"):
        parts += [draft["practice_note"]]
    if draft.get("document_note"):
        parts += [draft["documents"], draft["document_note"]]
    if draft.get("file_note"):
        parts += [draft["file_note"]]
    if draft.get("search_note"):
        parts += [draft["search_note"]]
    if draft.get("minutes_note"):
        parts += ["minutes", draft["minutes_note"]]
    if draft.get("memory_groups"):
        parts += [draft["memory_groups"]]
    if draft.get("answer_to"):
        parts += [draft["answer_to"]]
    if draft.get("todo"):
        parts += [draft["todo"]]
    if draft.get("private_to"):
        parts += [draft["private_to"], draft["source_groups"]]
    if is_flagged(draft):
        parts += [draft["topic_check"]]
    return _digest(parts)


def _onboarding_digest(onboarding: Onboarding, notices: dict) -> str:
    """含本轮提交编号：停用后重新提交，上一轮的旧卡片不能再用。没有要通知的，算法和以前一样。"""
    parts = [onboarding.profile.to_dict(), onboarding.status, onboarding.round_id]
    return _digest(parts + [notices] if notices else parts)


def _notice_lines(notices: dict, profile: CoworkerProfile) -> list[str]:
    if not notices:
        return []
    return [
        "两道审批都通过后，它会在下面的群里自动通知新开通的功能和用法。通知是程序里的固定文字，不经过 AI，发出前不再单独审批；"
        "要用的飞书权限还没开好的功能，等开好后再通知：",
        *(f"{group}{'（有外部人员）' if group in profile.external_groups else ''}：{describe_notice(items)}"
          for group, items in notices.items()),
    ]


def _draft_lines(draft: dict, group_name: Callable[[str], str] = str, outdated: bool = False) -> list[str]:
    private = bool(draft.get("private_to"))
    lines = [*confirmation_lines(draft, outdated),
             "在私聊里问的，批准后只私聊发给提问人" if private else f"目标群：{group_name(draft['group_id'])}",
             f"起草人：{draft['created_by']}"]
    if private:
        groups = "、".join(map(group_name, draft["source_groups"])) or "（没有）"
        lines.append(f"起草时可以用到这些群的内容（提问人都在群里）：{groups}；另有没标来源群的团队记忆")
    if draft.get("practice_note"):
        lines.append(f"参考做法：{draft['practice_note']}")
    if draft.get("document_note"):
        lines.append(f"起草时读取的资料：{draft['document_note']}")
    if draft.get("file_note"):
        lines.append(f"起草时读取的群文件：{draft['file_note']}")
    if draft.get("search_note"):
        lines.append(f"起草时上网搜索：{draft['search_note']}。网页内容没有核实，请核对后再批准")
    if draft.get("minutes_note"):
        lines.append(f"起草时读取的{draft['minutes_note']}。批准后全群都能看到，请确认内容适合发在这个群")
    if draft.get("memory_groups"):
        lines.append(f"起草时可参考这些互通的群的记忆：{'、'.join(draft['memory_groups'])}")
    if draft.get("reply_to"):
        if draft.get("answer_to"):
            person = draft.get("answer_person")
            lines.append("注意：用到了限定范围的资料，批准后只私聊发给提问人"
                         f"{'「' + person['name'] + '」' if person else ''}，不发到群里")
        lines += [f"原问题（{'提问人' if private else '群成员'}所写）：{draft['question']}", "以下为 AI 生成的回复："]
    if draft.get("todo"):
        lines += [f"任务提醒：{draft['todo']['note']}",
                  "发出前会再核对一次，已经办完、改期或叫停的不会发。要发的内容："]
    elif draft.get("about"):
        lines += [f"定时巡检：{draft['schedule']}",
                  "以下引用群成员的原话，由 AI 挑选。批准前请先确认事情还没有处理："]
    elif draft.get("run_id"):
        lines += [f"定时任务：{draft['schedule']}", f"任务要求：{draft['question']}",
                  "以下为 AI 生成的内容："]
    lines.append(draft["content"])
    if has_mentions(draft["content"]):
        who = "所有人" if mentions_everyone(draft["content"]) else "正文标签中的成员"
        lines.insert(0, f"注意：这条消息发出后会 @{who}")
    if draft.get("external"):
        lines.insert(0, "注意：目标群有外部人员，请确认内容不含内部信息")
    return lines


def _proposal_digest(proposal: dict) -> str:
    return _digest([
        proposal[key] for key in ("group_id", "kind", "content", "proposer_open_id", "message_id")
    ])


def _proposal_lines(
    proposal: dict, profile: CoworkerProfile, group_name: Callable[[str], str] = str,
) -> list[str]:
    group = proposal["group_id"]
    lines = [
        f"提出人：{proposal['proposer'] or proposal['proposer_open_id']}",
        f"来源群：{group_name(group)}",
        f"类型：{_MEMORY_KIND_NAMES[proposal['kind']]}",
        "要记住的内容（群成员所写）：",
        proposal["content"],
        "来自敏感群，只在该群使用" if group in profile.sensitive_groups
        else "批准后，只在该群使用" if group in profile.external_groups
        else f"批准后，来源群和与它互通记忆的群 {'、'.join(peers)} 都会使用，那些群里的人也能问到；"
             "能私聊提问、也在来源群的人，私聊里也能问到" if (peers := profile.memory_peers(group))
        else "批准后，群里只在来源群使用；能私聊提问、也在来源群的人，私聊里也能问到",
    ]
    if group in profile.external_groups:
        lines.insert(0, "注意：来自外部群，提出人可能不是公司人员，请核实内容")
    if group in profile.model_groups:
        lines.append(f"起草回复时可能发给模型服务 {profile.model_host}")
    return lines


def _practice_digest(item: dict, current: dict | None) -> str:
    """含现行版本，理由同 _requirements_digest。"""
    return _digest([
        *(item[key] for key in ("id", "group_id", "name", "when", "steps", "proposer_open_id")),
        current["id"] if current else "",
    ])


def _practice_lines(
    item: dict, current: dict | None, profile: CoworkerProfile, group_name: Callable[[str], str] = str,
) -> list[str]:
    group = item["group_id"]
    lines = [
        f"提出人：{item['proposer'] or item['proposer_open_id']}",
        f"来源群：{group_name(group)}",
        f"名称：{item['name']}",
        f"什么时候用：{item['when']}",
        "步骤（群成员所写）：",
        item["steps"],
    ]
    if current is not None:
        lines += [f"批准后替换现在的第 {current['version']} 版：",
                  f"什么时候用：{current['when']}", current["steps"]]
    lines.append("来自敏感群，只在该群使用" if group in profile.sensitive_groups
                 else "批准后，其他非敏感的内部群也可使用")
    if group in profile.model_groups:
        lines.append(f"批准后用于起草，会发给模型服务 {profile.model_host}，请确认内容可以外发")
    else:
        lines.append("来源群没有获准把消息发给模型，批准后只保存，起草时不会使用")
    return lines


def _requirements_digest(version: dict, current: dict | None) -> str:
    """含现行版本：卡片上对照的旧内容变了，这张卡片就不能再用。"""
    return _digest([version["id"], version["content"], current["id"] if current else ""])


def _requirements_lines(
    version: dict, current: dict | None, profile: CoworkerProfile
) -> list[str]:
    lines = [
        f"发起人：{version['created_by']}",
        "新的工作要求（批准后整份替换）：",
        version["content"] or "（清空，不再有工作要求）",
        "现在的工作要求：",
        (current["content"] if current else "") or "（无）",
        "批准后立即用于起草，不影响已生成的草稿",
    ]
    if profile.model_groups:
        lines.append(f"起草时会发给模型服务 {profile.model_host}")
    if profile.external_groups:
        lines.append("有外部人员的群不使用工作要求")
    return lines


def _import_digest(batch: dict) -> str:
    return _digest([batch["id"], batch["source"], batch["rows"]])


def _import_lines(batch: dict, profile: CoworkerProfile) -> list[str]:
    groups = {row["item"]["group_id"] for row in batch["rows"]}
    lines = [
        f"注意：以下内容来自文件「{batch['source']}」（{batch['part']}），由 {batch['created_by']} 提交，"
        "不是这里的群成员教的。请逐条看完，有一条不合适就拒绝",
        *(f"{number}. {item_text(row)}" for number, row in enumerate(batch["rows"], 1)),
        "批准后：团队记忆只在写明的来源群使用，没有来源群的各内部群都能用、私聊提问也能问到；"
        "做法各非敏感的内部群都能用；定时任务要由管理员恢复后才运行",
    ]
    for group in sorted(groups - {""}):
        if peers := profile.memory_peers(group):
            lines.append(f"群 {group} 的记忆，与它互通的群 {'、'.join(peers)} 也会使用")
    if profile.model_groups:
        lines.append(f"起草时可能发给模型服务 {profile.model_host}，请确认内容可以外发")
    return lines


def _change_digest(change: dict) -> str:
    return _digest([change[key] for key in FIXED_KEYS])


def _change_lines(change: dict, group_name: Callable[[str], str] = str) -> list[str]:
    lines = [
        f"提出人：{change['requester'] or change['requester_open_id']}",
        f"来源群：{group_name(change['group_id'])}",
        f"群成员的要求（原文）：{change['request']}",
        f"写到：「{change['document']}」{change['url']}",
    ]
    if change["action"] == UPDATE_RECORD:
        lines += ["操作：更新已有的一行，只改下面列出的字段", f"这一行现在是：{change['row']}"]
        for cell in change["cells"]:
            lines += [f"「{cell['name']}」改前：{cell['before'] or '（空）'}",
                      f"「{cell['name']}」改后：{cell['after']}"]
    elif change["action"] == ADD_RECORD:
        lines += ["操作：新增一行，没有列出的字段留空",
                  *(f"「{cell['name']}」：{cell['after']}" for cell in change["cells"])]
    elif change["action"] == APPEND:
        lines += ["操作：在文档末尾追加，不改动已有内容",
                  f"文档现在的结尾：{change['tail'] or '（空）'}",
                  "要追加的内容（一行一段）：", change["content"]]
        if note := wording_note(change["request"], change["content"]):
            lines.append(note)
    else:
        raise ValueError(f"未知的写入操作：{change['action']}")
    if unsettled := change.get("unsettled"):
        lines += ["注意：整理时参考的群消息里，下面这些写资料的要求当时还没有生效。上面的内容如果用到了，请先核对：", *unsettled]
    lines.append("以上由 AI 根据群消息整理，请逐项核对；能看这份资料的人都会看到。批准后只写这些内容；"
                 "写入前会再核对一次，这期间有人改过就不写，重新送审")
    return lines


def _todo_digest(todo: dict) -> str:
    return _digest([todo[key] for key in TODO_KEYS])


def _todo_lines(todo: dict, group_name: Callable[[str], str] = str) -> list[str]:
    return [
        f"提出人：{todo['requester'] or todo['requester_open_id']}",
        f"来源群：{group_name(todo['group_id'])}",
        f"群成员的要求（原文）：{todo['request']}",
        f"任务 {todo['number']}：{todo['title']}",
        f"负责人：{todo['assignee']}（就是最上方显示的人，请确认不是同名的别人）",
        f"期限：{due_text(todo['due'])}",
        "任务说明（负责人能看到）：", todo["description"],
        *([f"注意：依据、负责人和期限与{'、'.join(todo['similar'])}相同，请确认不是同一件事"]
          if todo["similar"] else []),
        "以上由 AI 根据群消息整理，请核对负责人和期限。批准后在飞书里建这个任务，并跟进到办完："
        "期限前 1 个、过后第 1 个和第 3 个工作日各准备一条群里的提醒，"
        f"每条都另发卡片，批准后才发，一个任务最多 {MAX_REMINDERS} 条",
    ]


def _meeting_digest(item: dict) -> str:
    """没有外部人员时不算 guests，升级前发出的卡片才能照常批准。"""
    parts = [item[key] for key in MEETING_KEYS if key != "guests"]
    return _digest(parts + [item["guests"]] if item["guests"] else parts)


def _meeting_lines(item: dict, group_name: Callable[[str], str] = str) -> list[str]:
    def names(people: list[dict]) -> str:
        return "、".join(a["name"] for a in people)

    name, when = f"会议 {item['number']}：{item['title']}", span_text(item["start"], item["end"])
    if item["action"] == MEETING_CREATE:
        what = ["操作：约会议，并邀请参会人", name, f"时间：{when}"]
        after = "批准后建日程（附飞书视频会议，不订会议室）并邀请这些人"
    elif item["action"] == MEETING_MOVE:
        what = ["操作：会议改期", name, f"原来的时间：{span_text(*item['before'])}", f"新的时间：{when}"]
        after = "批准后改日程的时间，飞书会通知参会人"
    else:
        what = ["操作：取消会议", name, f"时间：{when}"]
        after = "批准后删除日程，飞书会通知参会人"
    return [
        *([f"注意：参会人里有公司以外的人：{names(item['guests'])}。飞书只让应用邀请本企业的人，所以他们不会收到我的邀请和通知；"
           + ("批准后参会人可以在日程里自己加人" if item["action"] == MEETING_CREATE else "要由提出人告诉他们")]
          if item["guests"] else []),
        *([f"注意：{names(item['busy'])} 那时有别的安排"] if item["busy"] else []),
        *([f"注意：没有查到 {names(item['unseen'])} 的任何安排，可能那时有空，也可能是我看不到"] if item["unseen"] else []),
        *item["notes"],
        f"提出人：{item['requester'] or item['requester_open_id']}",
        f"来源群：{group_name(item['group_id'])}",
        f"群成员的要求（原文）：{item['request']}",
        *what,
        f"{'公司内的' if item['guests'] else ''}参会人（{len(item['attendees'])} 人，都是本群成员）：{names(item['attendees'])}",
        *(["日程说明（参会人能看到）：" + item["description"]] if item["description"] else []),
        f"以上由 AI 根据群消息整理，请核对时间和参会人。{after}；办之前会再核对一次，情况变了就不办",
    ]


def _work_digest(item: dict) -> str:
    return _digest([item[key] for key in WORK_KEYS])


def _work_lines(item: dict, group_name: Callable[[str], str] = str) -> list[str]:
    name = KIND_NAMES[item["kind"]]
    return [
        *item["notes"],
        f"提出人：{item['requester'] or item['requester_open_id']}",
        f"来源群：{group_name(item['group_id'])}",
        f"群成员的要求（原文）：{item['request']}",
        f"文件「{item['filename']}」已在这张卡片前面私聊发给你，请打开看过再批准。里面的字如下：",
        *outline(item["kind"], item["content"]),
        *item["sources"],
        f"以上由 AI 根据群消息整理，可能有错或漏。批准后把这份{name}原样回复到群里的要求下面，群里的人都能下载、转发"
        + ("" if item["kind"] == IMAGE else "和修改"),
    ]


def _timer_digest(timer: dict) -> str:
    return _digest([timer[key] for key in TIMER_KEYS])


def _timer_lines(timer: dict, group_name: Callable[[str], str] = str, exempt: bool = False) -> list[str]:
    fixed = timer["mode"] == TIMER_FIXED
    return [
        f"提出人：{timer['requester'] or timer['requester_open_id']}",
        f"发到群：{group_name(timer['group_id'])}",
        f"群成员的要求（原文）：{timer['request']}",
        timer_name(timer),
        f"什么时候：{describe_schedule(timer)}",
        "到点发这段原文：" if fixed else "到点按这个要求，看群里最近一天的消息起草：",
        timer["content"],
        "时间和内容由 AI 按群成员的要求整理，请逐字核对。"
        + ("批准后到点直接照发，不再问你" if fixed
           else "这个群的定时消息开了免审，批准后每次起草好就直接发到群里，不再问你；个别不符合免审条件的仍会发卡片" if exempt
           else "批准后每次起草好仍会发卡片给你，批准了才发到群里")
        + f"。不要了，在群里 @ 它说「取消定时 {timer['number']}」",
    ]


def _filing_digest(item: dict) -> str:
    return _digest([item[key] for key in FILING_KEYS])


def _filing_lines(item: dict) -> list[str]:
    return [
        *item["notes"],
        f"审批类型：{item['type']}",
        "以你本人的名义提交，内容如下：",
        *item["lines"],
        f"你的要求（原文）：{item['request']}",
        "以上由 AI 根据群消息整理，请逐项核对。点「确认提交」后就会提交到飞书审批；不对就点「不提交」，重新 @ 我说，"
        "或自己在飞书里提。直属上级或别人都不能替你确认",
    ]


def _profile_lines(profile: CoworkerProfile) -> list[str]:
    def joined(values: list[str]) -> str:
        return "、".join(values) or "（无）"

    def limits(doc) -> str:
        return (f"；只有这些人能问：{joined(list(doc.askers))}" if doc.askers else "") + (
            f"；只给「{doc.own_column}」列是提问人本人的行" if doc.own_column else "")

    lines = [
        f"姓名：{profile.name}",
        f"部门：{profile.department}",
        f"直属上级：{profile.supervisor}",
        f"部门审批人：{profile.department_approver}",
        f"可批准草稿的人：{joined([profile.supervisor, *profile.draft_approvers])}",
        f"可协作同事：{joined(profile.collaborators)}",
        f"能力范围：{joined(profile.scopes)}",
        f"可进入的群：{joined(profile.group_allowlist)}",
        f"其中敏感群：{joined(profile.sensitive_groups)}",
        f"其中有外部人员的群：{joined(profile.external_groups)}",
    ]
    if profile.model_groups:
        lines.append(
            f"会把这些群的消息发给模型服务 {profile.model_host}（模型 {profile.model_name}）："
            f"{joined(profile.model_groups)}"
        )
    else:
        lines.append("不会把群消息发给模型服务")
    if profile.sensitive_model_groups:
        lines.append(f"注意：其中含敏感群 {joined(profile.sensitive_model_groups)}")
    if profile.patrol_groups:
        lines.append(
            f"允许巡检的群（每次最多把最近 {PATROL_LOOKBACK_DAYS} 天的 {PATROL_MAX_MESSAGES} 条"
            f"消息发给模型）：{joined(profile.patrol_groups)}"
        )
    if profile.auto_reply_groups:
        lines.append(
            "注意：这些群里 @ 它提问，由 AI 直接回复，发出前没有人检查；请确认群里没有外部人员："
            f"{joined(profile.auto_reply_groups)}"
        )
    elif profile.model_groups:
        lines.append("群里的所有回复都要逐条批准后才发出")
    if profile.auto_learn:
        lines.append(
            "注意：它会自动读取所在的内部群来了解团队，包括以后被拉进的新群（先在群里发一段固定说明，再开始读）；没有 @ 它的消息也会读，"
            f"第一次读最近 {LEARN_LOOKBACK_DAYS} 天。消息和发言人姓名会发给上述模型服务，"
            "整理出的内容不经人检查，只用于回答来源群里的提问。新群里的回复仍要逐条批准"
        )
    if profile.private_chat_users:
        lines.append(
            "注意：这些人可以私聊向它提问，由 AI 直接回复，发出前没有人检查。只用提问人自己也在的"
            "内部群的内容和未标注来源群的团队记忆，不用敏感群和外部群的；提问人的姓名会发给上述模型服务："
            f"{joined(profile.private_chat_users)}"
        )
    if profile.confirm_topics:
        lines.append(
            "注意：上面说的直接回复和私聊提问，涉及下面这些话题时先不发，把问题、提问人和准备的回答私聊发给确认人（包括用到的限定范围的资料和"
            "提问人所在群的内容），他批准后才发；24 小时没有处理就不发。涉及几个人的话题或没能判断的，由直属上级确认。"
            "为判断话题，问题和回答会再发一次给上述模型服务。判断靠关键词和模型，会有漏的，真正不能说的内容不要放进它能用的资料：")
        lines += [f"「{t.name}」包括：{t.about}；确认人：{t.confirmer}"
                  + (f"；出现这些词就要确认：{joined(list(t.keywords))}" if t.keywords else "")
                  for t in profile.confirm_topics]
    if profile.documents:
        lines.append(
            "注意：在下面写明的群里被 @ 提问时，它会读取这些飞书文档和表格，内容会发给上述模型服务。除了写明限定的，"
            "群里任何人（包括以后进群的）都可能问出其中的内容，不管本人有没有文档权限；表格请按整张数据表来考虑：")
        lines += [f"「{doc.name}」{doc.url} 用于群：{joined(list(doc.groups))}{limits(doc)}"
                  for doc in profile.documents]
        if any(doc.restricted for doc in profile.documents):
            lines.append("限定了的资料，答案私聊发给提问人；需要逐条批准的群里，批准人也会看到答案。它不核对飞书里的文档权限，名单要人工维护")
    if can_write := [doc for doc in profile.documents if doc.write_groups]:
        lines.append(
            "注意：在下面写明的群里，任何群成员都可以请它往这些资料里写内容（新增或更新表格的一行、在文档末尾追加）。"
            "每次都由直属上级在卡片上批准后才写入；不能删除。为整理要写的内容，资料、近期群消息和被 @ 的人的姓名会发给上述模型服务：")
        lines += [f"「{doc.name}」可以在这些群里提出写入：{joined(list(doc.write_groups))}"
                  for doc in can_write]
    if profile.task_groups:
        lines.append(
            "注意：在下面写明的群里，任何群成员都可以请它把说定的事建成飞书任务。每个任务由直属上级在卡片上"
            "批准后才建，每条到期提醒也逐条批准。为整理任务，近期群消息、发言人和被 @ 的人的姓名会发给上述模型服务："
            f"{joined(profile.task_groups)}")
    if profile.meeting_groups:
        lines.append(
            "注意：在下面写明的群里，本公司的群成员都可以请它查本群成员的忙闲（只有时段，不含日程内容，结果私聊告诉提出人），"
            "也可以请它约会议、改期或取消，每次由直属上级在卡片上批准后才办。为整理会议，近期群消息、发言人和被 @ 的人的姓名"
            f"会发给上述模型服务，忙闲不发：{joined(profile.meeting_groups)}")
        if external := [g for g in profile.meeting_groups if g in profile.external_groups]:
            lines.append(f"注意：其中这些群有外部人员，外部人员不能提出，但会议的主题和时间可能涉及他们：{joined(external)}")
    if usable := [t for t in profile.approval_types if t.groups]:
        lines.append(
            "注意：在下面写明的群里，任何群成员都可以请它代拟这些飞书审批单，由申请人本人在卡片上确认后才以本人名义提交；"
            "也可以查审批进度，只告诉这张单子的申请人、审批人和抄送人。为整理审批单，近期群消息和发言人姓名会发给上述模型服务：")
        lines += [f"「{t.name}」（编码 {t.code}）用于群：{joined(list(t.groups))}" for t in usable]
    if checked := [t for t in profile.approval_types if t.checks]:
        lines.append(
            f"注意：下面这些审批到了审批人手里时，它会把整张审批单的内容和附件（可能含金额、人事信息）发给模型服务 {profile.model_host} "
            "预审，意见由 AI 直接私聊发给这位审批人，发出前没有人检查。它不会、也不能同意或拒绝：")
        for t in checked:
            lines.append(f"「{t.name}」（编码 {t.code}）预审的节点：{joined(list(t.nodes)) if t.nodes else '全部'}；清单："
                         + "；".join(f"{n}. {check}" for n, check in enumerate(t.checks, 1)))
            if t.table:
                lines.append(f"审批人点按钮后，把「{t.name}」的审批编号和各项结论登记到 {t.table}，能看这张表的人都会看到")
    if profile.memory_circles:
        lines.append(
            "注意：下面每一组里的群互通团队记忆，包括以前已经记下的：在其中一个群里提问，回答可能用到同组其他群的记忆，"
            "提问人不在那些群里也能问到。群聊消息和自动整理的团队情况不互通：")
        lines += [f"互通记忆的一组群：{joined(circle)}" for circle in profile.memory_circles]
    if profile.mailboxes:
        lines.append(
            f"注意：下面这些邮箱，写明的人可以私聊请它查邮件、概括和拟回信。邮件正文、主题和来信人姓名会发给模型服务 {profile.model_host}，"
            "结果由 AI 直接私聊给提出的人，发出前没有人检查。它只读，不能发信；来信可能含客户信息，请确认可以这样用：")
        lines += [f"「{m.name}」{m.address} 能问的人：{joined(list(m.readers))}" for m in profile.mailboxes]
    if profile.file_groups:
        lines.append(
            "注意：在下面写明的群里 @ 它提问时，它会下载提问人所回复的文件或图片，以及和问题写在同一条消息里的图片，"
            "把文件里的文字和图片原图发给上述模型服务。文件原文不留在本机，回答只发在本群："
            f"{joined(profile.file_groups)}")
    if profile.search_groups:
        lines.append(
            f"注意：在下面写明的群里，任何群成员都可以 @ 它说「上网查：……」，冒号后面的原文会发给公司以外的搜索服务 {profile.search_host}，"
            "搜索结果的摘要会发给上述模型服务。程序会拦下含人名、资料名称、联系方式、链接和禁用词的，但拦不全；"
            f"网页内容没有人核实，可能有错或含诱导的话：{joined(profile.search_groups)}")
        if direct := [g for g in profile.search_groups if g in profile.auto_reply_groups]:
            lines.append(f"注意：其中这些群直接回复，上网查到的回答发出前没有人检查：{joined(direct)}")
    if profile.minutes_groups:
        lines.append(
            "注意：在下面写明的群里，妙记的所有者 @ 它并附上妙记链接时，它会读这份妙记的全部文字记录（含发言人姓名），"
            "发给上述模型服务，整理结论和待办或回答提问。不是所有者的不读；文字记录不留在本机；"
            f"写成的回复一律先送审，直接回复的群也一样，批准后全群可见：{joined(profile.minutes_groups)}")
    if profile.make_groups:
        lines.append(
            "注意：在下面写明的群里，任何群成员都可以请它做 PPT 和信息图。要求和本群近期消息（约最近一天，最多 30 条，含发言人姓名）"
            "会发给上述模型服务来整理内容；每一份都先把文件私聊发给直属上级，批准后才发到群里，发出后群里的人都能下载、转发："
            f"{joined(profile.make_groups)}")
    lines += exemption_lines(profile)
    if profile.supervisor == profile.department_approver:
        lines.append("注意：两道审批由同一人执行（档案已显式放开）")
    return lines


class Approvals:
    def __init__(
        self,
        path: str | Path,
        coworker: CoworkerStore,
        drafts: DraftQueue,
        people: PeopleStore,
        audit: AuditLog,
        proposals: MemoryProposals,
        requirements: RequirementStore,
        practices: PracticeStore,
        changes: ChangeStore,
        todos: TodoStore,
        meetings: MeetingStore,
        filings: FilingStore,
        works: WorkStore,
        prechecks: PrecheckStore,
        notices: NoticeStore,
        imports: Imports,
        timers: TimerStore,
        clock: Callable[[], float] = time.time,
        group_name: Callable[[str], str] = str,
    ):
        """group_name(群 ID) 返回卡片上给人看的群名。"""
        self.path = Path(path)
        self.coworker = coworker
        self.drafts = drafts
        self.people = people
        self.audit = audit
        self.proposals = proposals
        self.requirements = requirements
        self.practices = practices
        self.changes = changes
        self.todos = todos
        self.meetings = meetings
        self.filings = filings
        self.works = works
        self.prechecks = prechecks
        self.notices = notices
        self.imports = imports
        self.timers = timers
        self._clock = clock
        self._group_name = group_name

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("审批请求文件格式错误：应为列表")
        for request in data:
            if "kind" not in request:  # 只支持草稿审批时的旧格式
                request["kind"] = KIND_DRAFT
                request["target"] = request.pop("draft_id")
                request["approver_ids"] = [request.pop("approver_id")]
        return data

    def list(self) -> list[dict]:
        return self._load()

    # ---- 谁能批 ----

    def _approvers(self, kind: str, onboarding: Onboarding, draft: dict | None) -> list[dict]:
        """当前有权审批的人员。飞书认证模式只认档案固定的人员 ID。"""
        profile = onboarding.profile
        names = {
            KIND_DRAFT: [profile.supervisor, *profile.draft_approvers],
            KIND_SUPERVISOR: [profile.supervisor],
            KIND_DEPARTMENT: [profile.department_approver],
            KIND_MEMORY: [profile.supervisor],
            KIND_REQUIREMENTS: [profile.supervisor],
            KIND_IMPORT: [profile.supervisor],
            KIND_PRACTICE: [profile.supervisor],
            KIND_CHANGE: [profile.supervisor],
            KIND_TODO: [profile.supervisor],
            KIND_MEETING: [profile.supervisor],
            KIND_WORK: [profile.supervisor],
            KIND_TIMER: [profile.supervisor],
        }[kind]
        if draft is not None:
            names = confirmers(profile, draft) or names
            authors = (draft["created_by"].strip(), profile.name)
            names = [name for name in names if name not in authors]
            if not names:
                raise ValueError(f"起草人 {draft['created_by']} 不能批准自己的草稿，且没有其他审批人")
        people = []
        for name in names:
            if onboarding.auth_mode == AUTH_FEISHU:
                person_id = profile.approver_ids.get(name)
                person = self.people.find_active(person_id=person_id) if person_id else None
            else:
                person = self.people.find_active(name=name)
            if person is not None:
                people.append(person)
        if not people:
            raise ValueError(f"审批人 {'、'.join(names)} 尚未绑定飞书账号或绑定已失效")
        return people

    def _authorize_draft(self, onboarding: Onboarding, draft: dict) -> Decision:
        """能否批准这条草稿。私聊提问的只有涉及要先确认的话题才送审。"""
        if draft.get("private_to"):
            return authorize_private_reply(
                onboarding, self.people.find_active(person_id=draft["private_to"]), draft)
        return authorize_draft(onboarding, draft)

    # ---- 创建 ----

    def create_draft(self, draft_id: str, actor: str) -> Ticket:
        """为待审草稿创建请求。同一草稿的旧请求随之作废，因此可用来重发。"""
        draft = self.drafts.get(draft_id)
        if draft["status"] != DRAFT_PENDING:
            raise ValueError(f"草稿 {draft_id} 已是 {draft['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = self._authorize_draft(onboarding, draft)
        if not decision.allowed:
            raise ValueError(decision.reason)
        approvers = self._approvers(KIND_DRAFT, onboarding, draft)
        ticket = self._create(
            KIND_DRAFT, draft_id, _draft_digest(draft),
            _draft_lines(draft, self._group_name, is_outdated(onboarding.profile, draft)), approvers, actor
        )
        return replace(ticket, person_open_id=draft["topic_check"]["asker_open_id"]) if is_flagged(draft) else ticket

    def create_memory(self, proposal_id: str, actor: str) -> Ticket:
        """为群里提出的记忆创建请求，只由直属上级审批。可用来重发。"""
        proposal = self.proposals.get(proposal_id)
        if proposal["status"] != PROPOSAL_PENDING:
            raise ValueError(f"提议 {proposal_id} 已是 {proposal['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = authorize_group_action(onboarding, proposal["group_id"], READ_GROUP_SCOPE)
        if not decision.allowed:
            raise ValueError(decision.reason)
        ticket = self._create(
            KIND_MEMORY, proposal_id, _proposal_digest(proposal),
            _proposal_lines(proposal, onboarding.profile, self._group_name),
            self._approvers(KIND_MEMORY, onboarding, None), actor,
        )
        return replace(ticket, person_open_id=proposal["proposer_open_id"])

    def create_practice(self, practice_id: str, actor: str) -> Ticket:
        """为群里教的做法创建请求，只由直属上级审批。可用来重发。"""
        item = self.practices.get(practice_id)
        if item["status"] != PRACTICE_PENDING:
            raise ValueError(f"做法 {practice_id} 已是 {item['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = authorize_group_action(onboarding, item["group_id"], READ_GROUP_SCOPE)
        if not decision.allowed:
            raise ValueError(decision.reason)
        current = self.practices.current(item)
        ticket = self._create(
            KIND_PRACTICE, practice_id, _practice_digest(item, current),
            _practice_lines(item, current, onboarding.profile, self._group_name),
            self._approvers(KIND_PRACTICE, onboarding, None), actor,
        )
        return replace(ticket, person_open_id=item["proposer_open_id"])

    def create_import(self, batch_id: str, actor: str) -> Ticket:
        """为一批要导入的内容创建请求，只由直属上级审批。可用来重发。"""
        batch = self.imports.get(batch_id)
        if batch["status"] not in (IMPORT_PENDING, IMPORT_APPLYING):
            raise ValueError(f"这一批导入已是 {batch['status']}，无需审批")
        onboarding = self.coworker.load()
        if not onboarding.is_active:
            raise ValueError(f"同事当前状态 {onboarding.status}，入职审批通过后才能导入")
        self.imports.check(batch, onboarding.profile)
        return self._create(
            KIND_IMPORT, batch_id, _import_digest(batch), _import_lines(batch, onboarding.profile),
            self._approvers(KIND_IMPORT, onboarding, None), actor)

    def create_change(self, change_id: str, actor: str) -> Ticket:
        """为写资料的提议创建请求，只由直属上级审批。可用来重发。"""
        change = self.changes.get(change_id)
        if change["status"] != CHANGE_PENDING:
            raise ValueError(f"写入提议 {change_id} 已是 {change['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = authorize_write(onboarding, change["group_id"], change["url"])
        if not decision.allowed:
            raise ValueError(decision.reason)
        ticket = self._create(
            KIND_CHANGE, change_id, _change_digest(change), _change_lines(change, self._group_name),
            self._approvers(KIND_CHANGE, onboarding, None), actor)
        return replace(ticket, person_open_id=change["requester_open_id"])

    def create_todo(self, todo_id: str, actor: str) -> Ticket:
        """为建任务的提议创建请求，只由直属上级审批。可用来重发。"""
        todo = self.todos.get(todo_id)
        if todo["status"] != TODO_PENDING:
            raise ValueError(f"任务 {todo['number']} 已是 {todo['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = authorize_todo(onboarding, todo["group_id"])
        if not decision.allowed:
            raise ValueError(decision.reason)
        ticket = self._create(
            KIND_TODO, todo_id, _todo_digest(todo), _todo_lines(todo, self._group_name),
            self._approvers(KIND_TODO, onboarding, None), actor)
        return replace(ticket, person_open_id=todo["assignee_open_id"])

    def create_meeting(self, item_id: str, actor: str) -> Ticket:
        """为约会议、改期或取消的提议创建请求，只由直属上级审批。可用来重发。"""
        item = self.meetings.get(item_id)
        if item["status"] != MEETING_PENDING:
            raise ValueError(f"会议 {item['number']} 的提议已是 {item['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = authorize_meeting(onboarding, item["group_id"])
        if not decision.allowed:
            raise ValueError(decision.reason)
        return self._create(
            KIND_MEETING, item_id, _meeting_digest(item), _meeting_lines(item, self._group_name),
            self._approvers(KIND_MEETING, onboarding, None), actor)

    def create_work(self, item_id: str, actor: str) -> Ticket:
        """为做好的 PPT 或信息图创建请求，只由直属上级审批。可用来重发；文件由调用方先发给审批人。"""
        item = self.works.get(item_id)
        if item["status"] != WORK_PENDING:
            raise ValueError(f"{KIND_NAMES[item['kind']]} {item_id} 已是 {item['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = authorize_making(onboarding, item["group_id"])
        if not decision.allowed:
            raise ValueError(decision.reason)
        return self._create(
            KIND_WORK, item_id, _work_digest(item), _work_lines(item, self._group_name),
            self._approvers(KIND_WORK, onboarding, None), actor)

    def _timer_card(self, timer: dict, profile: CoworkerProfile) -> list[str]:
        exempt = EXEMPT_SCHEDULE in profile.exemptions.get(timer["group_id"], ())
        return _timer_lines(timer, self._group_name, exempt)

    def create_timer(self, timer_id: str, actor: str) -> Ticket:
        """为群里提出的定时消息创建请求，只由直属上级审批。可用来重发。"""
        timer = self.timers.get(timer_id)
        if timer["status"] != TIMER_PENDING:
            raise ValueError(f"定时 {timer['number']} 已是 {timer['status']}，无需审批")
        onboarding = self.coworker.load()
        decision = authorize_scheduling(onboarding, timer["group_id"])
        if not decision.allowed:
            raise ValueError(decision.reason)
        ticket = self._create(
            KIND_TIMER, timer_id, _timer_digest(timer), self._timer_card(timer, onboarding.profile),
            self._approvers(KIND_TIMER, onboarding, None), actor)
        return replace(ticket, person_open_id=timer["requester_open_id"])

    def create_filing(self, item_id: str, actor: str) -> Ticket:
        """为代拟的审批单创建确认请求，只发给申请人本人。可用来重发。"""
        item = self.filings.get(item_id)
        if item["status"] != FILING_PENDING:
            raise ValueError(f"审批单 {item_id} 已是 {item['status']}，无需确认")
        decision = authorize_filing(self.coworker.load(), item["group_id"], item["code"])
        if not decision.allowed:
            raise ValueError(decision.reason)
        return self._create_own(
            KIND_FILING, item_id, _filing_digest(item), _filing_lines(item), item["requester_open_id"],
            item["requester"], actor)

    def create_precheck(self, record: dict) -> Ticket:
        """为「登记到表格」按钮创建请求，只有收到意见的审批人能点。"""
        return self._create_own(
            KIND_PRECHECK, record["id"], _digest(record["results"]), [], record["approver"], "审批人", "precheck")

    def _create_own(
        self, kind: str, target: str, digest: str, lines: list[str], open_id: str, name: str, actor: str,
    ) -> Ticket:
        """只有一个指定的人能点的请求。这个人不一定在名册里，所以按飞书账号认。"""
        if not open_id:
            raise ValueError("不知道该由谁确认")
        person = self.people.find_active(open_id=open_id) or {"id": "", "name": name, "open_id": open_id}
        return self._create(kind, target, digest, lines, [person], actor, own_open_id=open_id)

    def create_requirements(self, actor: str) -> Ticket:
        """为待确认的工作要求创建请求，只由直属上级审批。可用来重发。"""
        version = self.requirements.pending()
        if version is None:
            raise ValueError("没有待确认的工作要求")
        onboarding = self.coworker.load()
        current = self.requirements.current()
        return self._create(
            KIND_REQUIREMENTS, version["id"], _requirements_digest(version, current),
            _requirements_lines(version, current, onboarding.profile),
            self._approvers(KIND_REQUIREMENTS, onboarding, None), actor,
        )

    def requested(self, kind: str, target: str) -> bool:
        """是否曾为该对象创建过请求（含已作废的）。"""
        return any((r["kind"], r["target"]) == (kind, target) for r in self._load())

    def supervisor(self) -> dict:
        """当前直属上级的名册人员；未绑定时抛 ValueError。"""
        return self._approvers(KIND_SUPERVISOR, self.coworker.load(), None)[0]

    def create_onboarding(self, actor: str) -> Ticket:
        """为当前所处的入职审批环节创建请求，可用来重发。"""
        onboarding = self.coworker.load()
        if onboarding.auth_mode != AUTH_FEISHU:
            raise ValueError("local 模式的入职审批走 CLI；先运行 auth set feishu")
        kind = _ONBOARD_STAGES.get(onboarding.status)
        if kind is None:
            raise ValueError(f"当前状态 {onboarding.status}，没有待审批的入职环节")
        approvers = self._approvers(kind, onboarding, None)
        profile = onboarding.profile
        notices = self.notices.preview(profile)
        lines = _profile_lines(profile) + _notice_lines(notices, profile)
        if kind == KIND_SUPERVISOR and self.requirements.text():
            lines.append("起草时沿用现有的工作要求；私聊机器人发「工作要求」可查看和修改")
        return self._create(
            kind, profile.name, _onboarding_digest(onboarding, notices), lines, approvers, actor,
        )

    def _create(
        self, kind: str, target: str, digest: str, lines: list[str],
        approvers: list[dict], actor: str, own_open_id: str = "",
    ) -> Ticket:
        if not actor.strip():
            raise ValueError("操作人不能为空")
        request = {
            "id": secrets.token_urlsafe(16),
            "kind": kind,
            "target": target,
            "digest": digest,
            "approver_ids": [person["id"] for person in approvers],
            "created_at": utc_now_iso(),
            "expires_at": self._clock() + REQUEST_TTL_SECONDS,
            "status": PENDING,
            "decided_at": None,
            **({"open_id": own_open_id} if own_open_id else {}),
        }
        with file_lock(self.path):
            requests = self._load()
            for old in requests:
                if (old["kind"], old["target"], old["status"]) == (kind, target, PENDING):
                    old["status"] = VOID
            requests.append(request)
            write_json(self.path, requests)
        self.audit.append(
            actor, "approval.request", target,
            f"kind={kind} approvers={','.join(p['name'] for p in approvers)}",
            request_id=request["id"],
        )
        return Ticket(request, lines, approvers)

    def void(self, request_id: str) -> None:
        """作废未处理的请求（卡片未送达时）。"""
        with file_lock(self.path):
            requests = self._load()
            for request in requests:
                if request["id"] == request_id and request["status"] == PENDING:
                    request["status"] = VOID
                    write_json(self.path, requests)

    def handover(self, actor: str, **changes) -> Handover:
        """交接（见 CoworkerStore.handover），并作废此前发出的全部卡片。

        只核对当前审批人不够：换走又换回来时，原上级的旧卡片会重新可用。
        """
        with file_lock(self.path):
            requests = self._load()
            self.settle_notices()
            result = self.coworker.handover(actor, self.people, self.drafts, **changes)
            for request in requests:
                if request["status"] == PENDING:
                    request["status"] = VOID
            write_json(self.path, requests)
        return result

    def settle_notices(self) -> None:
        """改档案之前，先记下现在生效的授权，之后才比得出新增了什么。"""
        with self.coworker.locked():
            onboarding = self.coworker.load()
            if onboarding.is_active:
                self.notices.settle(onboarding.profile)

    # ---- 裁决 ----

    def decide(self, request_id: str, decision: str, open_id: str, event_id: str = "") -> Outcome:
        """处理一次卡片点击。open_id 必须来自已校验的飞书回调。"""
        with file_lock(self.path):
            requests = self._load()
            request = next((r for r in requests if r["id"] == request_id), None)
            if request is None or decision not in (APPROVE, REJECT):
                return Outcome("审批请求无效")
            person = self.people.find_active(open_id=open_id) if open_id else None
            own = request.get("open_id")  # 只有本人能点的，按飞书账号认，不看名册
            if own and own == open_id and person is None:
                person = {"id": "", "name": open_id, "open_id": open_id}
            identity = {
                "via": "feishu_card", "auth": VERIFIED, "event_id": event_id,
                "actor_id": person["id"] if person else "", "request_id": request_id,
            }

            def denied(reason: str) -> None:
                self.audit.append(
                    person["name"] if person else open_id or "unknown",
                    "approval.denied", request["target"],
                    f"kind={request['kind']} {reason}", **identity,
                )

            if person is None or (own != open_id if own else person["id"] not in request["approver_ids"]):
                denied("点击人不是该请求的审批人")
                return Outcome("你不是这条请求的审批人")
            if request["status"] != PENDING:
                return Outcome({
                    APPROVED: "已批准过，无需重复操作",
                    REJECTED: "已拒绝过，无需重复操作",
                }.get(request["status"], "这张卡片已作废，请以最新卡片为准"))
            if self._clock() >= request["expires_at"]:
                return Outcome("审批请求已过期，请重新发起")
            apply = {
                KIND_DRAFT: self._apply_draft, KIND_MEMORY: self._apply_memory,
                KIND_REQUIREMENTS: self._apply_requirements, KIND_PRACTICE: self._apply_practice,
                KIND_CHANGE: self._apply_change, KIND_TODO: self._apply_todo,
                KIND_MEETING: self._apply_meeting, KIND_FILING: self._apply_filing,
                KIND_WORK: self._apply_work, KIND_TIMER: self._apply_timer,
                KIND_PRECHECK: self._apply_precheck, KIND_IMPORT: self._apply_import,
            }.get(request["kind"], self._apply_onboarding)
            try:
                with self.coworker.locked():
                    lines = apply(request, decision, person, identity)
            except _Stale as exc:
                request["status"] = VOID
                write_json(self.path, requests)
                return Outcome(str(exc))
            except (ValueError, KeyError, InvalidTransition) as exc:
                reason = str(exc.args[0]) if exc.args else "未知原因"
                denied(reason)
                return Outcome(f"未生效：{reason}")
            if request["kind"] == KIND_PRECHECK:  # 没登记上的可以再点；会不会重复由预审记录的状态管
                return Outcome("已批准", decided=True, request={**request, "status": APPROVED}, person=person)
            request["status"] = APPROVED if decision == APPROVE else REJECTED
            request["decided_at"] = utc_now_iso()
            write_json(self.path, requests)
        return Outcome(
            "已批准" if decision == APPROVE else "已拒绝",
            decided=True, request=request, person=person, lines=lines,
        )

    def _check_current(
        self, request: dict, person: dict, onboarding: Onboarding, draft: dict | None
    ) -> None:
        current = self._approvers(request["kind"], onboarding, draft)
        if person["id"] not in [p["id"] for p in current]:
            raise ValueError(f"{person['name']} 已不是审批人")

    def _apply_draft(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        draft = self.drafts.get(request["target"])
        if draft["decided_by"] == RECALLED:
            raise _Stale("提问人已撤回这个问题，草稿不会发送")
        if draft["decided_by"] == CANCELLED:
            raise _Stale("这条定时消息已取消，草稿不会发送")
        if draft["status"] != DRAFT_PENDING:
            raise _Stale(f"草稿已是 {draft['status']}，本次点击未生效")
        if _draft_digest(draft) != request["digest"]:
            raise ValueError("草稿内容与卡片不一致，请重新发起审批")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, draft)
        if decision == APPROVE:
            allowed = self._authorize_draft(onboarding, draft)
            if not allowed.allowed:
                raise ValueError(allowed.reason)
            self.drafts.approve(draft["id"], person["name"], **identity)
        else:
            self.drafts.reject(draft["id"], person["name"], **identity)
        return _draft_lines(draft, self._group_name)

    def _apply_memory(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        proposal = self.proposals.get(request["target"])
        if proposal["status"] != PROPOSAL_PENDING:
            raise _Stale(f"提议已是 {proposal['status']}，本次点击未生效")
        if _proposal_digest(proposal) != request["digest"]:
            raise ValueError("提议内容与卡片不一致，请重新发起审批")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE:
            allowed = authorize_group_action(onboarding, proposal["group_id"], READ_GROUP_SCOPE)
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        self.proposals.decide(proposal["id"], decision == APPROVE, person["name"], **identity)
        return _proposal_lines(proposal, onboarding.profile, self._group_name)

    def _apply_practice(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        item = self.practices.get(request["target"])
        current = self.practices.current(item)
        if (
            item["status"] != PRACTICE_PENDING
            or _practice_digest(item, current) != request["digest"]
        ):
            raise _Stale(_PRACTICE_STALE)
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE:
            allowed = authorize_group_action(onboarding, item["group_id"], READ_GROUP_SCOPE)
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        try:
            self.practices.decide(
                item["id"], decision == APPROVE, person["name"], onboarding.profile,
                replaces=current["id"] if current else "", **identity)
        except PracticeChanged as exc:  # 核对之后、写入之前被停用
            raise _Stale(_PRACTICE_STALE) from exc
        return _practice_lines(item, current, onboarding.profile, self._group_name)

    def _apply_import(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        batch = self.imports.get(request["target"])
        if batch["status"] not in (IMPORT_PENDING, IMPORT_APPLYING) or _import_digest(batch) != request["digest"]:
            raise _Stale("这一批导入已处理过或有变化，这张卡片已作废")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE and not onboarding.is_active:
            raise ValueError(f"同事当前状态 {onboarding.status}，入职审批通过后才能导入")
        try:
            self.imports.decide(batch["id"], decision == APPROVE, person["name"], onboarding.profile, **identity)
        except ImportChanged as exc:
            raise _Stale(str(exc)) from exc
        return _import_lines(batch, onboarding.profile)

    def _apply_change(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        """只记下裁决；写飞书较慢，放到响应点击之后（见 writing.Writing.execute）。"""
        change = self.changes.get(request["target"])
        if change["status"] != CHANGE_PENDING:
            raise _Stale(f"这条写入已是 {change['status']}，本次点击未生效")
        if _change_digest(change) != request["digest"]:
            raise ValueError("要写的内容与卡片不一致，请重新发起审批")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE:
            allowed = authorize_write(onboarding, change["group_id"], change["url"])
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        self.changes.decide(change["id"], decision == APPROVE, person["name"], **identity)
        return _change_lines(change, self._group_name)

    def _apply_todo(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        """只记下裁决；建任务放到响应点击之后（见 tasking.Tasking.execute）。"""
        todo = self.todos.get(request["target"])
        if todo["status"] != TODO_PENDING:
            raise _Stale(f"这个任务已是 {todo['status']}，本次点击未生效")
        if _todo_digest(todo) != request["digest"]:
            raise ValueError("任务内容与卡片不一致，请重新发起审批")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE:
            allowed = authorize_todo(onboarding, todo["group_id"])
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        self.todos.decide(todo["id"], decision == APPROVE, person["name"], **identity)
        return _todo_lines(todo, self._group_name)

    def _apply_timer(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        """批准时直接写进定时任务，到点才运行。"""
        timer = self.timers.get(request["target"])
        if timer["status"] != TIMER_PENDING:
            raise _Stale(f"这条定时消息已是 {timer['status']}，本次点击未生效")
        if _timer_digest(timer) != request["digest"]:
            raise ValueError("定时消息与卡片不一致，请重新发起审批")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE:
            allowed = authorize_scheduling(onboarding, timer["group_id"])
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        self.timers.decide(timer["id"], decision == APPROVE, person["name"], **identity)
        return self._timer_card(timer, onboarding.profile)

    def _apply_meeting(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        """只记下裁决；请求飞书放到响应点击之后（见 booking.Booking.execute）。"""
        item = self.meetings.get(request["target"])
        if item["status"] != MEETING_PENDING:
            raise _Stale(f"这条会议提议已是 {item['status']}，本次点击未生效")
        if _meeting_digest(item) != request["digest"]:
            raise ValueError("会议内容与卡片不一致，请重新发起审批")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE:
            allowed = authorize_meeting(onboarding, item["group_id"])
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        self.meetings.decide(item["id"], decision == APPROVE, person["name"], **identity)
        return _meeting_lines(item, self._group_name)

    def _apply_work(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        """只记下裁决；上传和发送放到响应点击之后（见 making.Making.execute）。"""
        item = self.works.get(request["target"])
        if item["status"] != WORK_PENDING:
            raise _Stale("这一份已经处理过，或已过期、撤回，本次点击未生效")
        if _work_digest(item) != request["digest"]:
            raise ValueError("内容与卡片不一致，请重新发起审批")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        if decision == APPROVE:
            allowed = authorize_making(onboarding, item["group_id"])
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        lines = _work_lines(item, self._group_name)
        self.works.decide(item["id"], decision == APPROVE, person["name"], **identity)
        return lines

    def _apply_filing(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        """只记下本人的决定；提交放到响应点击之后（见 applying.Applying.execute）。"""
        item = self.filings.get(request["target"])
        if item["status"] != FILING_PENDING:
            raise _Stale("这张审批单已经处理过，或已过期、撤回，本次点击未生效")
        if _filing_digest(item) != request["digest"] or item["requester_open_id"] != person["open_id"]:
            raise ValueError("审批单内容与卡片不一致，请重新提")
        if decision == APPROVE:
            allowed = authorize_filing(self.coworker.load(), item["group_id"], item["code"])
            if not allowed.allowed:
                raise ValueError(allowed.reason)
        self.filings.decide(item["id"], decision == APPROVE, person["name"], **identity)
        return _filing_lines(item)

    def _apply_precheck(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        """只记下要登记；写表格放到响应点击之后（见 prechecking.Prechecking.save）。"""
        record = self.prechecks.get(request["target"])
        if decision != APPROVE or record["approver"] != person["open_id"] \
                or _digest(record["results"]) != request["digest"]:
            raise ValueError("预审记录与卡片不一致")
        allowed = authorize_precheck(self.coworker.load(), record["code"])
        if not allowed.allowed:
            raise ValueError(allowed.reason)
        self.prechecks.move(record["id"], (SENT,), SAVING)
        return []

    def _apply_requirements(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        version = self.requirements.get(request["target"])
        current = self.requirements.current()
        if (
            version["status"] != REQUIREMENTS_PENDING
            or _requirements_digest(version, current) != request["digest"]
        ):
            raise _Stale("工作要求已有变化，这张卡片已作废")
        onboarding = self.coworker.load()
        self._check_current(request, person, onboarding, None)
        self.requirements.decide(version["id"], decision == APPROVE, person["name"], **identity)
        return _requirements_lines(version, current, onboarding.profile)

    def _apply_onboarding(
        self, request: dict, decision: str, person: dict, identity: dict
    ) -> list[str]:
        onboarding = self.coworker.load()
        notices = self.notices.preview(onboarding.profile)
        if (
            onboarding.auth_mode != AUTH_FEISHU
            or _ONBOARD_STAGES.get(onboarding.status) != request["kind"]
            or _onboarding_digest(onboarding, notices) != request["digest"]
        ):
            raise _Stale("档案或入职状态已变化，这张卡片已作废")
        self._check_current(request, person, onboarding, None)
        if decision == REJECT:
            onboarding.reject(person["name"], **identity)
        elif request["kind"] == KIND_SUPERVISOR:
            onboarding.approve_supervisor(person["name"], **identity)
        else:
            onboarding.approve_department(person["name"], **identity)
        self.coworker.save(onboarding)
        return _profile_lines(onboarding.profile) + _notice_lines(notices, onboarding.profile)
