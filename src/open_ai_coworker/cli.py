"""命令行入口。

数据目录默认 ./.coworker，可用 --data-dir 指定。目录内文件：
coworker.json（档案+入职状态+认证模式）、memory.json、drafts.json、audit.jsonl、
inbox.jsonl（收到的群消息）、people.json（人员名册）、
approvals.json（卡片审批请求）、memory_proposals.json（群里提出的记忆）、requirements.json（工作要求）、practices.json（做法）、
usage.jsonl（模型用量）、
learned.json（自动整理的团队情况）、
jobs.json（自动起草任务）、schedules.json（定时任务）、timers.json（群里提出的定时消息）、changes.json（写资料的提议）、todos.json（飞书任务的提议和跟进状态）、meetings.json（会议的提议和状态）、works.json（PPT 和图片的提议，办完即清空内容）、filings.json（代拟的审批单，办完即清空内容）、prechecks.json（审批预审的结论，不含审批内容）、tasknet.json（领单幂等与处理状态）、imports.json（待批准和已处理的导入），
以及各状态文件的 .lock 锁文件。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .abilities import Service
from .approvals import (
    KIND_CHANGE,
    KIND_DEPARTMENT,
    KIND_DRAFT,
    KIND_FILING,
    KIND_IMPORT,
    KIND_MEETING,
    KIND_PRECHECK,
    KIND_MEMORY,
    KIND_PRACTICE,
    KIND_REQUIREMENTS,
    KIND_SUPERVISOR,
    KIND_TIMER,
    KIND_TODO,
    KIND_WORK,
    Approvals,
    Ticket,
)
from .applying import Applying
from .approval_forms import cannot_file, parse_fields
from .approval_types import ApprovalEdits, ApprovalType, types_for
from .audit import SELF_ASSERTED, VERIFIED, AuditLog
from .autodraft import (
    QUEUED_EMOJI, WORKING_EMOJI, AutoDrafter, JobQueue, can_respond, is_scheduled, note_key,
    parallel_from_env, question_for,
)
from .booking import Booking
from .bundle import MAX_FILE_BYTES, clean, parse, render
from .bundle import NAMES as BUNDLE_NAMES
from .changes import PENDING as CHANGE_PENDING
from .changes import ChangeStore, is_explicit, parse_request
from .coworker import CoworkerStore, pin_approvers
from .document_reader import DocumentReader
from .document_writer import DocumentWriter
from .documents import Document, for_group, grant_write, restrict, writable
from .drafting import format_time, generate_reply
from .drafts import PENDING as DRAFT_PENDING
from .drafts import SENT as DRAFT_SENT
from .drafts import AUTO_REPLY, CANCELLED, EXEMPT, PRESET, RECALLED, DraftQueue, send_draft
from .feishu import (
    FeishuAdapter,
    FeishuConfigError,
    FeishuError,
    FeishuVerificationError,
    approval_card,
    decision_response,
    done_response,
    notice_card,
    process_webhook,
    toast_response,
)
from .feishu_ws import LongConnection, LongConnectionError, uses_proxy
from .file_reader import FileReader
from .file_text import pdf_available
from .filings import PENDING as FILING_PENDING
from .filings import STATUS_NAMES as FILING_STATUS_NAMES
from .filings import FilingStore
from .filings import parse_request as parse_filing_request
from .im import strip_mentions
from .importing import APPLYING as IMPORT_APPLYING
from .importing import PENDING as IMPORT_PENDING
from .importing import STATUS_NAMES as IMPORT_STATUS_NAMES
from .importing import Imports, item_text
from .exporting import collect, left_out
from .exporting import summary as bundle_summary
from .exemption_rules import KINDS as EXEMPT_KINDS
from .exemption_rules import NAMES as EXEMPT_NAMES
from .exemption_rules import kinds_text, parse_kinds
from .exemptions import Exempter, ExemptionStore
from .exemptions import parse_command as parse_exempt_command
from .infographic import missing as image_missing
from .inbox import Inbox
from .learning import ACTIVE as LEARNED_ACTIVE
from .learning import Learner, LearnedStore, basis
from .making import Making
from .making import upload as upload_work
from .mailboxes import Mailbox
from .mailing import Mailing
from .mailing import describe as describe_mailboxes
from .mailing import parse_request as parse_mail_request
from .meetings import ACTION_NAMES, MeetingStore, parse_moment, span_text
from .meetings import CHOOSING as MEETING_CHOOSING
from .meetings import OPEN as MEETING_OPEN
from .meetings import PENDING as MEETING_PENDING
from .meetings import STATUS_NAMES as MEETING_STATUS_NAMES
from .meetings import parse_request as parse_meeting_request
from .memory import KINDS, MemoryStore
from .model import IMAGES_ENV, ModelClient, ModelError
from .notices import FEATURES, Announcer, NoticeStore
from .notices import describe as describe_notice
from .onboarding import AUTH_FEISHU, AUTH_LOCAL, SUSPENDED, InvalidTransition, Onboarding
from .patrol import PatrolResult, reminder, run_patrol
from .people import INVITE_TTL_SECONDS, PeopleStore
from .permissions import (
    DRAFT_REPLY_SCOPE,
    READ_GROUP_SCOPE,
    Decision,
    PermissionPolicy,
    authorize_auto_reply,
    authorize_draft,
    authorize_group_action,
    authorize_scheduling,
    check_draft_content,
)
from .practices import ACTIVE as PRACTICE_ACTIVE
from .practices import PENDING as PRACTICE_PENDING
from .practices import PracticeStore, parse_practice
from .prechecking import Prechecking, summary
from .prechecks import PrecheckStore
from .private_chat import NEW_CHAT_NOTE, ChatStarts, PrivateChat, parse_new_chat, private_question
from .profile import CoworkerProfile
from .progress import progress_notes
from .proposals import PENDING as PROPOSAL_PENDING
from .proposals import MemoryProposals, name_mentions, parse_remember
from .requirements import CLEAR, SHOW, RequirementStore, parse_command
from .requirements import PENDING as REQUIREMENTS_PENDING
from .schedules import ScheduleStore, describe, next_time
from .scheduling import Scheduling
from .storage import private_opener, tighten
from .tasking import REPLY_LOOKBACK_SECONDS, Tasking, todo_line
from .tasknet import (
    DeploymentConfig,
    TasknetClient,
    TasknetError,
    TaskStateStore,
    transport_from_config,
)
from .timings import describe as describe_stages
from .timings import model_calls, stages, summarize
from .todos import OPEN as TODO_OPEN
from .timers import PENDING as TIMER_PENDING
from .timers import TimerStore, timer_name
from .timers import parse_command as parse_timer_command
from .timers import parse_request as parse_timer_request
from .todos import PENDING as TODO_PENDING
from .todos import STATUS_NAMES, TodoStore, parse_create
from .todos import parse_command as parse_todo_command
from .screening import screen as screen_topics
from .search_answer import SearchReply, answer as answer_from_web
from .search_service import (
    API_KEY_ENV as SEARCH_KEY_ENV, HOST as SEARCH_HOST, SearchClient, SearchError, blocked_words,
    parse_request as parse_search_request,
)
from .minutes import (
    MinutesReader, answer as answer_from_minutes, has_link as has_minutes_link,
    links_for as minutes_links_for, parse_request as parse_minutes_request, parse_transcript, shape,
)
from .topics import Topic, confirmers, describe_topics, edit_topics, is_flagged, needs_confirmation
from .usage import DAY, MONTH, PRICES_ENV, PURPOSE_NAMES, SCHEDULE, TRY, Call, UsageLog
from .web_login import ChatNames, LoginCodes, is_login_command, supervisor_for_login
from .work_content import KIND_NAMES as WORK_NAMES
from .works import PENDING as WORK_PENDING
from .works import WorkStore
from .works import parse_request as parse_making_request
from .writing import Writing, refusal

DEFAULT_DATA_DIR = "./.coworker"
# 数据目录里的状态文件，启动时收紧旧版本留下的权限；新增状态文件时要加进来，
# 并同步 .gitignore
STATE_FILES = (
    "coworker.json", "memory.json", "aliases.json", "drafts.json", "audit.jsonl", "inbox.jsonl",
    "people.json", "approvals.json", "memory_proposals.json", "requirements.json",
    "practices.json", "usage.jsonl", "jobs.json", "schedules.json", "tasknet.json",
    "learned.json", "changes.json", "todos.json", "meetings.json",
    "filings.json", "prechecks.json", "web_codes.json", "chat_names.json", "exemptions.json",
    "notices.json", "imports.json", "private_chats.json", "works.json",
    "timers.json",
)
WEBHOOK_IDLE_SECONDS = 15  # 连上却不发数据的连接到时断开，不长期占用线程
RESEND_MAX_AGE_SECONDS = 7 * 86400  # 更早的草稿多半已过时，交接后不自动补发卡片

# 审批种类 -> (卡片标题, 批准按钮文字)
CARD_TEXT = {
    KIND_DRAFT: ("待审批：AI 同事回复草稿", "批准并发送"),
    KIND_SUPERVISOR: ("待审批：AI 同事入职（直属上级）", "批准"),
    KIND_DEPARTMENT: ("待审批：AI 同事入职（部门）", "批准"),
    KIND_MEMORY: ("待审批：记入团队记忆", "批准并记住"),
    KIND_PRACTICE: ("待审批：教 AI 同事一套做法", "批准并启用"),
    KIND_CHANGE: ("待审批：AI 同事要写入资料", "批准并写入"),
    KIND_TODO: ("待审批：AI 同事要建飞书任务", "批准并建任务"),
    KIND_MEETING: ("待审批：AI 同事要约会议或改动会议", "批准并执行"),
    KIND_WORK: ("待审批：AI 同事做好了 PPT 或图片", "批准并发到群里"),
    KIND_TIMER: ("待审批：AI 同事要设一条定时消息", "批准并设上"),
    KIND_FILING: ("请你本人确认：AI 同事代拟的审批单", "确认提交"),
    KIND_IMPORT: ("待审批：导入别处积累的内容", "全部批准并使用"),
    KIND_REQUIREMENTS: ("待确认：修改 AI 同事的工作要求", "批准并生效"),
}


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _documents(values: list[list[str]] | None) -> list[Document] | None:
    """命令行的「名称 链接 群ID」；没填返回 None。"""
    return None if values is None else [
        Document.create(name, url, _split(groups)) for name, url, groups in values]


def _mailboxes(args: argparse.Namespace) -> list[Mailbox]:
    return [Mailbox.create(name, address, _split(readers)) for name, address, readers in args.mailbox or []]


def _approval_edits(args: argparse.Namespace) -> ApprovalEdits | None:
    """命令行上对飞书审批的登记；都没写返回 None。"""
    edits = ApprovalEdits(
        remove=getattr(args, "remove_approval", None) or [],
        add=[ApprovalType.create(name, code, _split(groups)) for name, code, groups in args.approval or []],
        remove_checks=getattr(args, "remove_precheck", None) or [],
        checks=[(name, _read_checks(path)) for name, path in args.precheck or []],
        nodes=[(name, _split(nodes)) for name, nodes in args.precheck_nodes or []],
        tables=[(name, url) for name, url in args.precheck_table or []])
    return edits or None


def _read_checks(path: str) -> list[str]:
    try:
        checks = [line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"读不了预审清单 {path}：{type(exc).__name__}") from exc
    if not checks:
        raise ValueError(f"预审清单 {path} 是空的")
    return checks


def _describe_type(item: ApprovalType) -> str:
    text = f"「{item.name}」{item.code} 用于 {'、'.join(item.groups) or '（无）'}"
    if item.checks:
        text += (f"，预审 {len(item.checks)} 项（节点：{'、'.join(item.nodes) or '全部'}"
                 f"{f'；登记到 {item.table}' if item.table else ''}）")
    return text


def _write_grants(args: argparse.Namespace) -> list[tuple[str, list[str]]]:
    """命令行的「名称 群ID」；收回写成空的群。"""
    grants = [(name, _split(groups)) for name, groups in args.allow_write or []]
    if empty := [name for name, groups in grants if not groups]:
        raise ValueError(f"资料「{empty[0]}」须写明可以在哪些群里写；收回请用 --remove-write")
    return grants + [(name, []) for name in getattr(args, "remove_write", None) or []]


def _limits(args: argparse.Namespace) -> tuple[list[tuple[str, list[str]]], list[tuple[str, str]]]:
    """命令行限定的人和人员列；填空字符串即取消。"""
    askers = [(name, _split(people)) for name, people in args.document_askers or []]
    if bad := [name for (name, people), (_, raw) in zip(askers, args.document_askers or []) if raw and not people]:
        raise ValueError(f"资料「{bad[0]}」限定的人写得不对；取消限定请填空字符串")
    return askers, [(name, column) for name, column in args.document_own_rows or []]


def _circles(args: argparse.Namespace) -> list[list[str]] | None:
    """命令行写的互通记忆的几组群；没写为 None，填空字符串即全部收回。"""
    if args.share_memory is None:
        return None
    return [_split(value) for value in args.share_memory if value.strip()]


def _exemptions(args: argparse.Namespace) -> dict[str, list[str]] | None:
    """--exempt 群ID 种类；没写为 None。种类填空字符串就是不给这个群免审。"""
    if args.exempt is None:
        return None
    return {group.strip(): parse_kinds(kinds) for group, kinds in args.exempt}


def _topics(args: argparse.Namespace) -> tuple[list[Topic], list[tuple[str, list[str]]]]:
    """命令行登记的话题，和各话题的关键词（填空字符串即清空）。"""
    return ([Topic.create(*values) for values in args.confirm_topic or []],
            [(name, _split(words)) for name, words in args.topic_keywords or []])


def _describe_exemptions(profile: CoworkerProfile) -> str:
    return "；".join(f"{group}（{kinds_text(kinds)}）" for group, kinds in profile.exemptions.items())


def _describe_circles(profile: CoworkerProfile) -> str:
    return "；".join("、".join(circle) for circle in profile.memory_circles)


class Store:
    """数据目录内的全部状态文件。"""

    def __init__(self, data_dir: str):
        self.dir = Path(data_dir)
        self.audit = AuditLog(self.dir / "audit.jsonl")
        self.coworker = CoworkerStore(self.dir / "coworker.json", self.audit)
        # 真实别名表（身份注册表的导出）含姓名和账号，放在不入库的数据目录；
        # 没有时用仓库自带的虚构示例。
        aliases = self.dir / "aliases.json"
        self.memory = MemoryStore(
            self.dir / "memory.json",
            alias_file=aliases if aliases.exists() else Path("ontology/aliases.json"))
        self.drafts = DraftQueue(self.dir / "drafts.json", audit=self.audit)
        self.people = PeopleStore(self.dir / "people.json", audit=self.audit)
        self.task_state = TaskStateStore(self.dir / "tasknet.json")
        self.schedules = ScheduleStore(self.dir / "schedules.json", self.audit)
        self.timers = TimerStore(self.dir / "timers.json", self.schedules, self.audit)
        self.proposals = MemoryProposals(
            self.dir / "memory_proposals.json", self.memory, self.audit)
        self.requirements = RequirementStore(self.dir / "requirements.json", self.audit)
        self.learned = LearnedStore(self.dir / "learned.json", self.audit)
        self.practices = PracticeStore(self.dir / "practices.json", self.audit)
        self.changes = ChangeStore(self.dir / "changes.json", self.audit)
        self.todos = TodoStore(self.dir / "todos.json", self.audit)
        self.meetings = MeetingStore(self.dir / "meetings.json", self.audit)
        self.filings = FilingStore(self.dir / "filings.json", self.audit)
        self.works = WorkStore(self.dir / "works.json", self.audit)
        self.prechecks = PrecheckStore(self.dir / "prechecks.json", self.audit)
        self.login_codes = LoginCodes(self.dir / "web_codes.json", self.audit)
        self.chat_names = ChatNames(self.dir / "chat_names.json")
        self.exemptions = ExemptionStore(self.dir / "exemptions.json", self.audit)
        self.exempt_notes: dict[str, str] = {}  # 提议或草稿 ID -> 为什么没能免审，发卡片时写上
        self.chat_starts = ChatStarts(self.dir / "private_chats.json")
        self.notices = NoticeStore(self.dir / "notices.json", self.audit)
        self.imports = Imports(self.dir / "imports.json", self.audit, self.memory, self.practices,
                               self.requirements, self.schedules)
        self.approvals = Approvals(
            self.dir / "approvals.json", self.coworker, self.drafts, self.people, self.audit,
            self.proposals, self.requirements, self.practices, self.changes, self.todos,
            self.meetings, self.filings, self.works, self.prechecks, self.notices, self.imports, self.timers,
            group_name=self.group_name,
        )

    def group_name(self, group_id: str) -> str:
        """给人看的群名；不知道的，或和别的群重名的，带上群 ID。只用来显示，读不出时不影响审批。"""
        try:
            names = {**self.chat_names.load(),
                     **{g: s["name"] for g, s in self.learned.groups().items() if s.get("name")}}
        except (OSError, ValueError) as exc:
            print(f"[group] 没有读到群名：{exc}", file=sys.stderr)
            return group_id
        shown = {g: " ".join(str(name).split()) for g, name in names.items()}
        name = shown.get(group_id)
        if not name:
            return group_id
        return name if list(shown.values()).count(name) == 1 else f"{name}（{group_id}）"

    def load_onboarding(self) -> Onboarding:
        if not self.coworker.exists():
            raise SystemExit("尚未初始化：先运行 init 建档案")
        return self.coworker.load()

    def authorize_reply(self, group_id: str) -> Decision:
        """按当前档案判定能否在该群起草/发送。"""
        return authorize_group_action(self.load_onboarding(), group_id, DRAFT_REPLY_SCOPE)

    def readable_groups(self, only: list[str] | None = None) -> list[str]:
        """按当前档案返回可接收消息的群；only 只能缩小范围，不能扩大。"""
        onboarding = self.load_onboarding()
        return [
            group
            for group in onboarding.profile.group_allowlist
            if (not only or group in only)
            and authorize_group_action(onboarding, group, READ_GROUP_SCOPE).allowed
        ]


def cmd_init(store: Store, args: argparse.Namespace) -> int:
    with store.coworker.locked():
        return _init(store, args)


def _init(store: Store, args: argparse.Namespace) -> int:
    auth_mode, previous = AUTH_LOCAL, None
    if store.coworker.exists():
        if not args.force:
            print("档案已存在；确要覆盖请加 --force", file=sys.stderr)
            return 1
        previous = store.coworker.load()
        auth_mode = previous.auth_mode  # 重建档案不能顺带关掉认证
        if previous.is_active:  # 重建后新增的功能才比得出来
            store.notices.settle(previous.profile)
    try:
        documents = _documents(args.document) or []
        for name, groups in _write_grants(args):
            documents = grant_write(documents, name, groups)
        approvals = _approval_edits(args)
        askers, own_rows = _limits(args)
        for name, people in askers:
            documents = restrict(documents, name, askers=people)
        for name, column in own_rows:
            documents = restrict(documents, name, own_column=column)
        profile = CoworkerProfile(
            name=args.name,
            department=args.department,
            supervisor=args.supervisor,
            collaborators=_split(args.collaborators),
            scopes=_split(args.scopes),
            group_allowlist=_split(args.groups),
            sensitive_groups=_split(args.sensitive_groups),
            external_groups=_split(args.external_groups),
            department_approver=args.department_approver,
            draft_approvers=_split(args.draft_approvers),
            allow_same_approver=args.allow_same_approver,
            model_host=args.model_host,
            model_name=args.model_name,
            model_groups=_split(args.model_groups),
            allow_sensitive_model=args.allow_sensitive_model,
            patrol_groups=_split(args.patrol_groups),
            auto_reply_groups=_split(args.auto_reply_groups),
            auto_learn=args.auto_learn,
            private_chat_users=_split(args.private_chat),
            documents=documents,
            task_groups=_split(args.task_groups),
            file_groups=_split(args.file_groups),
            meeting_groups=_split(args.meeting_groups),
            approval_types=approvals.apply([]) if approvals else [],
            memory_circles=_circles(args) or [],
            mailboxes=_mailboxes(args),
            exemptions=_exemptions(args) or {},
            search_groups=_split(args.search_groups),
            make_groups=_split(args.make_groups),
            search_host=SEARCH_HOST if _split(args.search_groups) else "",
            minutes_groups=_split(args.minutes_groups),
            confirm_topics=edit_topics([], [], *_topics(args)),
        )
        if auth_mode == AUTH_FEISHU:
            pin_approvers(profile, store.people)
    except ValueError as exc:
        print(f"建档案失败：{exc}", file=sys.stderr)
        return 1
    store.coworker.save(Onboarding(profile, audit=store.audit, auth_mode=auth_mode))
    store.audit.append(args.actor, "coworker.init", profile.name,
                       f"department={profile.department} supervisor={profile.supervisor} "
                       f"department_approver={profile.department_approver or '-'} "
                       f"allow_same_approver={profile.allow_same_approver} auth_mode={auth_mode} "
                       f"model={profile.model_host or '-'}/{profile.model_name or '-'} "
                       f"model_groups={','.join(profile.model_groups) or '-'} "
                       f"sensitive_model_groups={','.join(profile.sensitive_model_groups) or '-'} "
                       f"external_groups={','.join(profile.external_groups) or '-'} "
                       f"patrol_groups={','.join(profile.patrol_groups) or '-'} "
                       f"auto_reply_groups={','.join(profile.auto_reply_groups) or '-'} "
                       f"auto_learn={profile.auto_learn} "
                       f"private_chat_users={','.join(profile.private_chat_users) or '-'} "
                       f"documents={','.join(d.name for d in profile.documents) or '-'} "
                       f"writable={','.join(d.name for d in profile.documents if d.write_groups) or '-'} "
                       f"restricted={','.join(d.name for d in profile.documents if d.restricted) or '-'} "
                       f"task_groups={','.join(profile.task_groups) or '-'} "
                       f"file_groups={','.join(profile.file_groups) or '-'} "
                       f"meeting_groups={','.join(profile.meeting_groups) or '-'} "
                       f"search_groups={','.join(profile.search_groups) or '-'} "
                       f"minutes_groups={','.join(profile.minutes_groups) or '-'} "
                       f"make_groups={','.join(profile.make_groups) or '-'} "
                       f"approval_types={','.join(t.name for t in profile.approval_types) or '-'} "
                       f"memory_circles={_describe_circles(profile) or '-'} "
                       f"mailboxes={','.join(m.name for m in profile.mailboxes) or '-'} "
                       f"exemptions={_describe_exemptions(profile) or '-'} "
                       f"confirm_topics={','.join(f'{t.name}:{t.confirmer}' for t in profile.confirm_topics) or '-'}")
    print(f"已建档案：{profile.name}（{profile.department}，直属上级 {profile.supervisor}），状态 draft")
    if profile.model_groups:
        print(f"注意：入职后可把群 {'、'.join(profile.model_groups)} 的消息发给模型服务 "
              f"{profile.model_host}（{profile.model_name}）")
    if profile.auto_reply_groups:
        print(f"注意：入职后在群 {'、'.join(profile.auto_reply_groups)} 里被 @ 提问会直接回复，不逐条审批")
    if profile.auto_learn:
        print("注意：入职后会自动读取所在的内部群来了解团队，包括以后被拉进的新群")
    if profile.private_chat_users:
        print(f"注意：入职后 {'、'.join(profile.private_chat_users)} 可以私聊提问，直接回复，不逐条审批")
    if profile.documents:
        print("注意：入职后会读取登记的资料来回答提问，用 document list 查看")
    if profile.memory_circles:
        print(f"注意：入职后这些群互通团队记忆：{_describe_circles(profile)}")
    if profile.file_groups:
        print(f"注意：入职后在群 {'、'.join(profile.file_groups)} 里会读提问所指的文件和图片，并发给模型")
    if profile.search_groups:
        print(f"注意：入职后在群 {'、'.join(profile.search_groups)} 里可以请它上网搜索，搜索词会发给 {profile.search_host}")
    if profile.minutes_groups:
        print(f"注意：入职后在群 {'、'.join(profile.minutes_groups)} 里会读所有者发来的妙记，并发给模型")
    if profile.make_groups:
        print(f"注意：入职后在群 {'、'.join(profile.make_groups)} 里可以请它做 PPT 和信息图，每一份由直属上级看过批准后才发到群里")
    if checked := [t.name for t in profile.approval_types if t.checks]:
        print(f"注意：入职后会把「{'」「'.join(checked)}」审批单的内容和附件发给模型预审，意见私聊给审批人")
    if profile.mailboxes:
        print(f"注意：入职后可以读这些邮箱，并把邮件内容发给模型：{describe_mailboxes(profile.mailboxes)}")
    if profile.exemptions:
        print(f"注意：入职后这些群的操作不再逐条审批，由程序核对后直接办：{_describe_exemptions(profile)}")
    if profile.confirm_topics:
        print(f"注意：入职后涉及这些话题的回答先由确认人批准（靠模型判断，会漏）：{describe_topics(profile.confirm_topics)}")
    if notices := store.notices.preview(profile):
        print("注意：入职后会自动在这些群里通知新开通的功能：" + "；".join(
            f"{group}（{describe_notice(items)}）" for group, items in notices.items()))
    if previous and store.requirements.text():
        print("原有的工作要求继续有效，用 requirements show 查看；要改由直属上级修改")
    unmarked = [g for g in (previous.profile.external_groups if previous else [])
                if g in profile.group_allowlist and g not in profile.external_groups]
    if unmarked:
        print(f"注意：群 {'、'.join(unmarked)} 原来标为外部群，这次没有标，起草时会用到未标注来源群的记忆和其他群教的做法；"
              "群里仍有外部人员的话，请加 --external-groups 重新建档案")
    return 0


def cmd_onboard(store: Store, args: argparse.Namespace) -> int:
    action = args.onboard_action.replace("-", "_")
    if action != "request_approval":
        with store.coworker.locked():
            onboarding = store.load_onboarding()
            try:
                status = getattr(onboarding, action)(args.actor)
            except (InvalidTransition, ValueError) as exc:
                print(f"迁移失败：{exc}", file=sys.stderr)
                return 1
            store.coworker.save(onboarding)
        print(f"{onboarding.profile.name} 状态 -> {status}")
        if action != "submit" or onboarding.auth_mode != AUTH_FEISHU:
            return 0
    return _request_onboarding(store, args.actor)


def _request_onboarding(store: Store, actor: str) -> int:
    """把当前入职环节的审批卡片发给审批人。"""
    try:
        names = _deliver(
            store, FeishuAdapter.from_env(), store.approvals.create_onboarding(actor)
        )
    except (FeishuError, OSError, ValueError) as exc:
        print(f"审批卡片未发出，排除问题后运行 onboard request-approval：{exc}", file=sys.stderr)
        return 1
    print(f"审批卡片已私聊发给 {names}，24 小时内有效；须运行 serve-webhook 或 serve-ws 才能接收点击结果")
    return 0


def cmd_handover(store: Store, args: argparse.Namespace) -> int:
    """换上级、部门或审批人，规则见 docs/AUTH-DESIGN.md「交接」；也用来改直接回复的群、自动了解团队、可私聊提问的人、可以读的资料、可以建任务的群、可以读文件的群、互通记忆的群、可以用的飞书审批和可以读的邮箱。"""
    try:
        mailboxes = _mailboxes(args)
        added, grants, approvals = _documents(args.add_document), _write_grants(args), _approval_edits(args)
        asker_limits, own_rows = _limits(args)
        exemptions = _exemptions(args)
        added_topics, topic_keywords = _topics(args)
    except ValueError as exc:
        print(f"交接失败，档案没有改动：{exc}", file=sys.stderr)
        return 1
    changes = {
        "supervisor": args.supervisor, "department": args.department,
        "department_approver": args.department_approver,
        "draft_approvers": None if args.draft_approvers is None else _split(args.draft_approvers),
        "auto_reply_groups": (
            None if args.auto_reply_groups is None else _split(args.auto_reply_groups)),
        "auto_learn": None if args.auto_learn is None else args.auto_learn == "on",
        "private_chat_users": None if args.private_chat is None else _split(args.private_chat),
        "add_documents": added, "remove_documents": args.remove_document,
        "write_grants": grants or None,
        "asker_limits": asker_limits or None, "own_rows": own_rows or None,
        "task_groups": None if args.task_groups is None else _split(args.task_groups),
        "file_groups": None if args.file_groups is None else _split(args.file_groups),
        "meeting_groups": None if args.meeting_groups is None else _split(args.meeting_groups),
        "search_groups": None if args.search_groups is None else _split(args.search_groups),
        "minutes_groups": None if args.minutes_groups is None else _split(args.minutes_groups),
        "make_groups": None if args.make_groups is None else _split(args.make_groups),
        "approvals": approvals,
        "memory_circles": _circles(args),
        "add_mailboxes": mailboxes or None, "remove_mailboxes": args.remove_mailbox,
        "exemptions": exemptions,
        "add_topics": added_topics or None, "remove_topics": args.remove_topic,
        "topic_keywords": topic_keywords or None,
    }
    if args.resend:
        if args.allow_same_approver or any(value is not None for value in changes.values()):
            print("--resend 只补发卡片，不能与其他交接选项同用", file=sys.stderr)
            return 1
        return _resend_pending(store, args.actor)
    store.load_onboarding()
    try:
        result = store.approvals.handover(
            args.actor, allow_same_approver=args.allow_same_approver, **changes)
    except ValueError as exc:
        print(f"交接失败，档案没有改动：{exc}", file=sys.stderr)
        return 1
    old, onboarding = result.before, result.onboarding
    new = onboarding.profile
    for label, before, after in (
        ("部门", old.department, new.department),
        ("直属上级", old.supervisor, new.supervisor),
        ("部门审批人", old.department_approver, new.department_approver),
        ("其他可批准草稿的人", "、".join(old.draft_approvers), "、".join(new.draft_approvers)),
        ("直接回复的群", "、".join(old.auto_reply_groups), "、".join(new.auto_reply_groups)),
        ("自动了解团队", *("开" if p.auto_learn else "关" for p in (old, new))),
        ("可私聊提问的人", "、".join(old.private_chat_users), "、".join(new.private_chat_users)),
        ("可以读的资料", *("；".join(
            f"「{d.name}」{d.url} 用于 {'、'.join(d.groups)}{_limit_note(d)}" for d in p.documents)
            for p in (old, new))),
        ("可以写的资料", *("；".join(
            f"「{d.name}」用于 {'、'.join(d.write_groups)}" for d in p.documents if d.write_groups)
            for p in (old, new))),
        ("可以建任务的群", "、".join(old.task_groups), "、".join(new.task_groups)),
        ("可以读文件的群", "、".join(old.file_groups), "、".join(new.file_groups)),
        ("可以约会议的群", "、".join(old.meeting_groups), "、".join(new.meeting_groups)),
        ("可以上网搜索的群", "、".join(old.search_groups), "、".join(new.search_groups)),
        ("可以整理会议纪要的群", "、".join(old.minutes_groups), "、".join(new.minutes_groups)),
        ("可以做 PPT 和图片的群", "、".join(old.make_groups), "、".join(new.make_groups)),
        ("互通记忆的群", *map(_describe_circles, (old, new))),
        ("可以用的飞书审批", *("；".join(map(_describe_type, p.approval_types)) for p in (old, new))),
        ("免逐条审批的群", *map(_describe_exemptions, (old, new))),
        ("可以读的邮箱", *(describe_mailboxes(p.mailboxes) for p in (old, new))),
        ("要先确认的话题", *(describe_topics(p.confirm_topics) for p in (old, new))),
    ):
        print(f"{label}：{before or '（无）'}"
              + (f" -> {after or '（无）'}" if after != before else "（不变）"))
    print("群白名单、模型授权、团队记忆、定时任务和工作要求都保留")
    if result.revoked:
        print(f"{result.revoked} 条已批准未发送的草稿退回待审批")
    if onboarding.status == SUSPENDED:
        print("同事仍是停用状态；要恢复请运行 onboard reinstate 再 onboard submit")
        return 0
    if notices := store.notices.preview(new):
        print("两道审批都通过、要用的飞书权限也开好后，会自动在群里通知新开通的功能：")
        for group, items in notices.items():
            print(f"  {group}：{describe_notice(items)}")
    print("已重新提交入职审批；两道都通过前，不接收群消息，不起草也不发送，"
          "期间的群消息和定时任务之后不会补上")
    if onboarding.auth_mode == AUTH_FEISHU:
        print("通过后运行 handover --resend，把还没处理的草稿、记忆、做法、写入提议、任务、会议、PPT 和图片、审批单、工作要求和导入发给现在的审批人")
        return _request_onboarding(store, args.actor)
    print("接下来运行 onboard approve-supervisor 和 onboard approve-department；"
          "通过后用 draft list --status pending 查看待审批的草稿，"
          "审批人已绑定飞书的可运行 handover --resend 补发卡片")
    return 0


def _resend_pending(store: Store, actor: str) -> int:
    """给还没处理的草稿、记忆、做法和工作要求重新发卡片，旧卡片随之作废。"""
    onboarding = store.load_onboarding()
    if not onboarding.is_active:
        print(f"同事当前状态 {onboarding.status}，入职审批通过后再补发", file=sys.stderr)
        return 1
    # 任务网的草稿不发到群里，走 tasknet submit-approved；私聊的只有涉及要先确认的话题才送审
    drafts = [d for d in store.drafts.list(status=DRAFT_PENDING)
              if (not d.get("private_to") or is_flagged(d)) and not (d.get("reply_to") or "").startswith("task:")]
    recent = [d for d in drafts if time.time() - datetime.fromisoformat(
        d["created_at"]).timestamp() < RESEND_MAX_AGE_SECONDS]
    items = [(f"草稿 [{d['id']}]", store.approvals.create_draft, (d["id"],)) for d in recent]
    items += [(f"记忆提议 [{p['id']}]", store.approvals.create_memory, (p["id"],))
              for p in store.proposals.list(status=PROPOSAL_PENDING)]
    items += [(f"做法 [{p['id']}]", store.approvals.create_practice, (p["id"],))
              for p in store.practices.list(PRACTICE_PENDING)]
    items += [(f"写入提议 [{c['id']}]", store.approvals.create_change, (c["id"],))
              for c in store.changes.list(CHANGE_PENDING)]
    items += [(f"任务 {t['number']}", store.approvals.create_todo, (t["id"],))
              for t in store.todos.list(TODO_PENDING)]
    items += [(f"会议 {m['number']}（{ACTION_NAMES[m['action']]}）", store.approvals.create_meeting, (m["id"],))
              for m in store.meetings.list(MEETING_PENDING)]
    store.works.purge()
    items += [(f"{WORK_NAMES[w['kind']]} [{w['id']}]", store.approvals.create_work, (w["id"],))
              for w in store.works.list(WORK_PENDING)]
    items += [(f"定时 {t['number']}", store.approvals.create_timer, (t["id"],))
              for t in store.timers.list(TIMER_PENDING)]
    store.filings.purge()
    items += [(f"审批单 [{f['id']}]（{f['type']}）", store.approvals.create_filing, (f["id"],))
              for f in store.filings.list(FILING_PENDING)]
    if store.requirements.pending():
        items.append(("工作要求", store.approvals.create_requirements, ()))
    items += [(f"导入 [{b['id']}]", store.approvals.create_import, (b["id"],))
              for b in store.imports.list() if b["status"] in (IMPORT_PENDING, IMPORT_APPLYING)]
    failed = 0
    if items:
        try:
            adapter = FeishuAdapter.from_env()
        except FeishuConfigError as exc:
            print(f"飞书未配置：{exc}", file=sys.stderr)
            return 1
        for label, create, target in items:
            try:
                print(f"{label} 审批卡片已发给 {_deliver(store, adapter, create(*target, actor))}")
            except (FeishuError, OSError, ValueError, KeyError) as exc:
                failed += 1
                print(f"{label} 没有发出：{exc}", file=sys.stderr)
    else:
        print("没有要补发的审批卡片")
    if len(drafts) > len(recent):
        print(f"另有 {len(drafts) - len(recent)} 条 7 天以前的待审批草稿没有补发，"
              "用 draft list --status pending 查看，仍需要的运行 feishu request-approval")
    return 1 if failed else 0


def cmd_auth(store: Store, args: argparse.Namespace) -> int:
    if args.auth_action == "set":
        store.load_onboarding()
        try:
            store.coworker.set_auth_mode(args.mode, args.actor, store.people, store.drafts,
                                         store.requirements)
        except ValueError as exc:
            print(f"切换失败：{exc}", file=sys.stderr)
            return 1
        if args.mode == AUTH_FEISHU and store.requirements.pending():
            print("注意：有工作要求待直属上级确认，运行 requirements request-approval 发卡片")
        print("以前的批准已作废：同事退回 draft，已批准未发送的草稿退回待审批；请重新 onboard submit")
    onboarding = store.load_onboarding()
    note = "审批只接受飞书卡片" if onboarding.auth_mode == AUTH_FEISHU else "操作人身份自报，未认证"
    print(f"认证模式 {onboarding.auth_mode}（{note}），同事状态 {onboarding.status}")
    return 0


def _deliver(store: Store, adapter: FeishuAdapter, ticket: Ticket) -> str:
    """把审批卡片私聊发给每个审批人，返回送达者姓名；一个都没送达则作废并抛错。"""
    request = ticket.request
    delivered, error = [], None
    why = store.exempt_notes.pop(request["target"], "")
    lines = [f"这个群开了免审，但这一条仍要你批准：{why}", *ticket.lines] if why else ticket.lines
    try:
        title, label = CARD_TEXT[request["kind"]]
        card = approval_card(title, lines, request["id"], label, ticket.person_open_id,
                             "不提交" if request["kind"] == KIND_FILING else "拒绝")
        preview, dedup = None, ""
        if request["kind"] == KIND_WORK:  # 先发文件再发卡片：没看到文件就没法批准
            item = store.works.get(request["target"])
            preview, dedup = upload_work(adapter, item), f"{item['uuid']}-p"
        for person in ticket.approvers:
            try:
                if preview is not None:
                    adapter.send_private_uploaded(person["open_id"], preview, dedup)
                adapter.send_private_card(person["open_id"], card)
                delivered.append(person["name"])
            except (FeishuError, OSError, ValueError) as exc:
                error = exc
                print(f"卡片未送达 {person['name']}：{exc}", file=sys.stderr)
        if not delivered:
            raise error
    except Exception:
        store.approvals.void(request["id"])
        raise
    return "、".join(delivered)


def _memory_proposals(store: Store, args: argparse.Namespace) -> int:
    if args.memory_action == "proposals":
        proposals = store.proposals.list(status=args.status)
        if not proposals:
            print("（没有群里提出的记忆）")
        for item in proposals:
            print(f"[{item['id']}] {item['status']} {item['kind']} group={item['group_id']} "
                  f"提出人={item['proposer'] or item['proposer_open_id']} {item['content']}")
        return 0
    try:
        names = _deliver(
            store, FeishuAdapter.from_env(),
            store.approvals.create_memory(args.proposal_id, args.by),
        )
    except (FeishuError, OSError, ValueError, KeyError) as exc:
        print(f"发起审批失败：{exc}", file=sys.stderr)
        return 1
    print(f"审批卡片已私聊发给 {names}，24 小时内有效；须运行 serve-webhook 或 serve-ws 才能接收点击结果")
    return 0


def _withdraw_memory(store: Store, args: argparse.Namespace) -> int:
    """撤回一条团队记忆，连同从提出它的那条群消息自动整理出的内容。"""
    try:
        entry = store.memory.withdraw(args.entry_id)
        store.audit.append(args.by, "memory.withdraw", entry["id"],
                           f"group={entry.get('source_group') or '-'}")
        proposed = {e.get("proposal_id") for e in store.memory.history(entry["id"])} - {None}
        messages = {p["message_id"] for p in store.proposals.list() if p["id"] in proposed}
        notes = store.learned.forget_sources(messages, args.by)
    except (ValueError, KeyError) as exc:
        print(f"撤回失败：{exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    print(f"[{entry['id']}] 已撤回，不再使用：{entry['content']}")
    for note in notes:
        print(f"一并删除自动整理的 [{note['id']}] {note['kind']}：{note['content']}")
    print("别的群消息也可能说过同一件事，请用 learned list 看一下，需要时用 learned forget 删除")
    return 0


def cmd_memory(store: Store, args: argparse.Namespace) -> int:
    if args.memory_action == "withdraw":
        return _withdraw_memory(store, args)
    if args.memory_action in ("proposals", "request-approval"):
        return _memory_proposals(store, args)
    policy = None
    if args.group:
        policy = PermissionPolicy(store.load_onboarding().profile)
        decision = policy.can_read_group(args.group)
        if not decision.allowed:
            print(f"记忆操作被拒绝：{decision.reason}", file=sys.stderr)
            return 1
    if args.memory_action == "add":
        try:
            entry = store.memory.add(
                args.kind, args.content, args.source,
                supersedes=args.supersedes, source_group=args.group,
                about_person=args.about_person if (args.about_person or "").startswith("urn:") else None,
                about_project=args.about_project if (args.about_project or "").startswith("urn:") else None,
                about_person_ref=None if (args.about_person or "").startswith("urn:") else args.about_person,
                about_project_ref=None if (args.about_project or "").startswith("urn:") else args.about_project,
            )
        except (ValueError, KeyError) as exc:
            print(f"记忆写入失败：{exc}", file=sys.stderr)
            return 1
        store.audit.append(args.source, "memory.add", entry["id"],
                           f"kind={entry['kind']} version={entry['version']} "
                           f"group={entry['source_group'] or '-'}")
        print(f"已记入团队记忆 [{entry['id']}] {entry['kind']} v{entry['version']}：{entry['content']}")
        for field in ("about_person", "about_project"):
            if entry[field]:
                print(f"  {field} -> {entry[field]}")
            elif entry[f"{field}_unresolved"]:
                print(f"  {field} 原文引用「{entry[field + '_ref']}」未解析到编号，已保留原文待补别名表")
        if entry["source_group"] is None:
            print("未标注来源群，视为内部通用（外部群不使用），各内部群的人都能问到，启用模型后也可能发给模型服务；若只给某个群用，请用 --group 标注")
        return 0
    if args.history:
        try:
            entries = store.memory.history(args.history)
        except KeyError as exc:
            print(f"记忆查询失败：{exc}", file=sys.stderr)
            return 1
        if policy is not None:
            entries, withheld = store.memory.split_for_group(entries, args.group, policy)
            if withheld:
                print(f"（另有 {withheld} 条记忆按隔离规则不能在该群使用，只报数量不露内容）")
    elif args.about_person or args.about_project:
        try:
            result = store.memory.recall(
                about_person=args.about_person, about_project=args.about_project,
                kind=args.kind, include_superseded=args.all,
                for_group=args.group, policy=policy,
            )
        except ValueError as exc:
            print(f"记忆查询失败：{exc}", file=sys.stderr)
            return 1
        entries = result["entries"]
        if result["withheld_count"]:
            print(f"（另有 {result['withheld_count']} 条记忆按隔离规则不能在该群使用，只报数量不露内容）")
    elif policy is not None:
        if args.all:
            print("--group 只列可用的有效记忆，不能与 --all 同用", file=sys.stderr)
            return 1
        entries = store.memory.list_for_group(args.group, policy, kind=args.kind)
    else:
        entries = store.memory.list(kind=args.kind, include_superseded=args.all)
    if not entries:
        print("（暂无团队记忆）")
    for entry in entries:
        print(f"[{entry['id']}] {entry['kind']} v{entry['version']} "
              f"({entry['status']}, 来源 {entry['source']}, 群 {entry.get('source_group') or '-'}) {entry['content']}")
    return 0


def _draft_counts(drafts: list[dict], unit: str) -> str:
    """按结果计数。直接回复的没有人逐条看过，不能算进批准。"""
    counts = Counter(
        d["decided_by"] if d.get("decided_by") in (AUTO_REPLY, EXEMPT, PRESET, RECALLED, CANCELLED) else d["status"] for d in drafts)
    return (f"{len(drafts)} {unit}批准 {counts['sendable'] + counts['sent']}、"
            f"拒绝 {counts['rejected']}、待审批 {counts['pending']}"
            + (f"、直接回复 {counts[AUTO_REPLY]}" if counts[AUTO_REPLY] else "")
            + (f"、免审发出 {counts[EXEMPT]}" if counts[EXEMPT] else "")
            + (f"、定时照发 {counts[PRESET]}" if counts[PRESET] else "")
            + (f"、提问撤回 {counts[RECALLED]}" if counts[RECALLED] else "")
            + (f"、定时取消 {counts[CANCELLED]}" if counts[CANCELLED] else ""))


def _practice_usage(store: Store, item: dict) -> str:
    """这一版被草稿参考的次数和审批结果，供判断这套做法好不好用。"""
    return "参考 " + _draft_counts(
        [d for d in store.drafts.list() if item["id"] in d.get("practice_ids", ())], "次（") + "）"


def cmd_practice(store: Store, args: argparse.Namespace) -> int:
    """群里教的做法：查看、停用、重发审批卡片。教和更新只能在群里（见 docs/FEISHU.md）。"""
    action = args.practice_action
    try:
        if action == "remove":
            item = store.practices.remove(args.name, args.by, args.group)
            print(f"做法「{item['name']}」已停用；记录仍保留，可以在群里重新教")
        elif action == "request-approval":
            names = _deliver(store, FeishuAdapter.from_env(),
                             store.approvals.create_practice(args.practice_id, args.by))
            print(f"审批卡片已私聊发给 {names}，24 小时内有效；须运行 serve-webhook 或 serve-ws 才能接收点击结果")
        elif action == "list":
            items = (store.practices.for_group(args.group, store.load_onboarding().profile)
                     if args.group else store.practices.list(PRACTICE_ACTIVE))
            pending = [] if args.group else store.practices.list(PRACTICE_PENDING)
            for item in items:
                print(f"「{item['name']}」第 {item['version']} 版 group={item['group_id']} "
                      f"什么时候用：{item['when']} {_practice_usage(store, item)}")
            for item in pending:
                print(f"[{item['id']}] 待审批「{item['name']}」group={item['group_id']} "
                      f"提出人={item['proposer'] or item['proposer_open_id']}")
            if not items and not pending:
                print("（没有做法）")
        else:
            items = [i for i in store.practices.list(PRACTICE_ACTIVE if action == "show" else None)
                     if i["name"] == args.name]
            if not items:
                raise KeyError(f"没有{'启用中的' if action == 'show' else ''}做法「{args.name}」")
            for item in items:
                print(f"[{item['id']}] {item['status']} 第 {item['version'] or '-'} 版 "
                      f"group={item['group_id']} {item['created_at']} "
                      f"提出人 {item['proposer'] or item['proposer_open_id']} "
                      f"裁决 {item['decided_by'] or '-'} {_practice_usage(store, item)}\n"
                      f"什么时候用：{item['when']}\n步骤：\n{item['steps']}")
    except (FeishuError, OSError, ValueError, KeyError) as exc:
        print(f"操作失败：{exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    return 0


def _submit_requirements(store: Store, actor: str) -> int:
    try:
        names = _deliver(
            store, FeishuAdapter.from_env(), store.approvals.create_requirements(actor))
    except (FeishuError, OSError, ValueError) as exc:
        print(f"确认卡片未发出，排除问题后运行 requirements request-approval：{exc}",
              file=sys.stderr)
        return 1
    print(f"确认卡片已私聊发给 {names}，批准后才生效；24 小时内有效，"
          "须运行 serve-webhook 或 serve-ws 才能接收点击结果")
    return 0


def cmd_requirements(store: Store, args: argparse.Namespace) -> int:
    """直属上级对做事方式的要求，见 docs/MODEL-DESIGN.md。"""
    action = args.requirements_action
    if action == "show":
        print(store.requirements.text() or "（没有工作要求）")
        if pending := store.requirements.pending():
            print(f"\n待直属上级确认的新版本：\n{pending['content'] or '（清空）'}")
        return 0
    if action == "history":
        versions = store.requirements.list()
        if not versions:
            print("（没有工作要求）")
        for item in versions:
            print(f"[{item['id']}] {item['status']} {item['created_at']} 发起 {item['created_by']} "
                  f"裁决 {item['decided_by'] or '-'}\n{item['content'] or '（清空）'}")
        return 0
    if action == "request-approval":
        return _submit_requirements(store, args.by)
    try:
        if action == "set" and not args.content.strip():
            raise ValueError("内容为空；要清空请用 requirements clear")
        content = args.content if action == "set" else ""
        with store.coworker.locked():  # 防止期间切换认证模式或换上级
            onboarding = store.load_onboarding()
            verified = onboarding.auth_mode == AUTH_FEISHU
            if verified:
                store.requirements.propose(content, args.by)
            elif args.by.strip() != onboarding.profile.supervisor:
                raise ValueError(f"工作要求只能由直属上级 {onboarding.profile.supervisor} 修改")
            else:
                store.requirements.set(content, args.by.strip())
    except ValueError as exc:
        print(f"修改工作要求失败：{exc}", file=sys.stderr)
        return 1
    if verified:
        return _submit_requirements(store, args.by)
    print("工作要求已更新，从下一次起草开始使用；有外部人员的群不使用" if content
          else "工作要求已清空")
    return 0


def cmd_export(store: Store, args: argparse.Namespace) -> int:
    """把积累的内容导出成一份 Markdown，见 docs/PORTABILITY.md。"""
    kinds = {name: kind for kind, name in BUNDLE_NAMES.items()}
    out = Path(args.out)
    try:
        if unknown := [name for name in _split(args.only) if name not in kinds]:
            raise ValueError(f"--only 不认识 {'、'.join(unknown)}；可以写：{'、'.join(kinds)}")
        profile = store.load_onboarding().profile
        result = collect(store, profile, [kinds[name] for name in _split(args.only)], _split(args.groups),
                         args.include_people)
        if result.items:
            # 先留痕再写文件；只新建，不覆盖已有的文件
            if out.exists():
                raise ValueError(f"{out} 已存在，请换个文件名")
            text = render(result.items)
            if len(text.encode("utf-8")) > MAX_FILE_BYTES:
                raise ValueError(f"内容超过 {MAX_FILE_BYTES // 1024} KB，导入不了；请用 --only 或 --groups 分几次导出")
            store.audit.append(args.by, "content.export", profile.name,
                               f"{bundle_summary(result.items)} withheld={len(result.withheld)} "
                               f"include_people={args.include_people} "
                               f"groups={','.join(result.groups.values()) or '-'}")
            with open(out, "x", encoding="utf-8", opener=private_opener) as fh:
                fh.write(text)
    except (ValueError, OSError) as exc:
        print(f"导出失败：{exc}", file=sys.stderr)
        return 1
    if result.items:
        print(f"已导出到 {out}：{bundle_summary(result.items)}")
        for label, group in result.groups.items():
            print(f"  文件里的「{label}」是 {group}（只在这里显示，文件里没有群号）")
    else:
        print("范围内没有能导出的内容，没有生成文件")
    if result.withheld:
        print(f"\n没有带的 {len(result.withheld)} 条，内容可用 memory list、practice show、schedule list、requirements show 查看：")
        for label, reason in result.withheld:
            print(f"  {label}：{reason}")
    if others := left_out(store, profile):
        print("\n这些不属于导出的范围：")
        for line in others:
            print(f"  {line}")
    print("\n群消息、私聊、草稿、旧版本、审计、人员名册、凭据和各种授权从不导出。")
    if result.items:
        print("程序只认得档案和名册等处出现过的人名，也认不出所有机密。把文件交给别人之前，请先自己看一遍。")
    return 0 if result.items else 1


def _read_import(path: str) -> tuple[list[dict], int]:
    with open(path, "rb") as fh:
        raw = fh.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError(f"文件超过 {MAX_FILE_BYTES // 1024} KB")
    try:
        text, hidden = clean(raw.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ValueError("文件不是 UTF-8 编码") from exc
    return parse(text), hidden


def _import_map(values: list[str] | None) -> dict[str, str]:
    groups = {}
    for value in values or []:
        label, _, group = (part.strip() for part in value.partition("="))
        if not label or not group:
            raise ValueError(f"--map 要写成 群1=群ID：{value}")
        if groups.setdefault(label, group) != group:
            raise ValueError(f"「{label}」指定了两个群")
    return groups


def _submit_imports(store: Store, batches: list[dict], actor: str) -> int:
    """飞书认证模式把每一批的卡片发给直属上级；local 模式由上级在命令行批准。"""
    if store.load_onboarding().auth_mode != AUTH_FEISHU:
        for batch in batches:
            print(f"[{batch['id']}] 第 {batch['part']} 批，{len(batch['rows'])} 条，等直属上级批准："
                  f"import approve {batch['id']} --by 上级姓名")
        return 0
    failed = 0
    for batch in batches:
        try:
            names = _deliver(store, FeishuAdapter.from_env(), store.approvals.create_import(batch["id"], actor))
            print(f"[{batch['id']}] 第 {batch['part']} 批，{len(batch['rows'])} 条，审批卡片已私聊发给 {names}，24 小时内有效")
        except (FeishuError, OSError, ValueError) as exc:
            failed += 1
            print(f"[{batch['id']}] 审批卡片未发出，排除问题后运行 import request-approval {batch['id']}：{exc}",
                  file=sys.stderr)
    return 1 if failed else 0


def cmd_import(store: Store, args: argparse.Namespace) -> int:
    """导入内容包，见 docs/PORTABILITY.md。批准前不写入。"""
    action = args.import_action
    try:
        if action in ("preview", "submit"):
            items, hidden = _read_import(args.file)
            onboarding = store.load_onboarding()
            rows = store.imports.plan(items, onboarding.profile, _import_map(args.map), args.replace)
            if hidden:
                print(f"注意：文件里有 {hidden} 个看不见的字符，已去掉")
            for number, row in enumerate(rows, 1):
                print(f"{number}. 【{IMPORT_STATUS_NAMES[row['status']]}】{item_text(row)}\n")
            counts = Counter(row["status"] for row in rows)
            print("合计：" + "；".join(f"{name} {counts[status]} 条" for status, name in IMPORT_STATUS_NAMES.items()
                                   if counts[status]))
            if action == "preview":
                print("只是列出来看，什么都没有写入。确认后用 import submit 送直属上级批准")
                return 0
            if not onboarding.is_active:
                raise ValueError(f"同事当前状态 {onboarding.status}，入职审批通过后才能导入")
            return _submit_imports(store, store.imports.submit(rows, Path(args.file).name, args.by), args.by)
        if action == "list":
            batches = store.imports.list()
            for batch in batches:
                print(f"[{batch['id']}] {batch['status']} {batch['created_at']} 「{batch['source']}」第 {batch['part']} 批 "
                      f"{bundle_summary([row['item'] for row in batch['rows']])} 裁决 {batch['decided_by'] or '-'}")
            if not batches:
                print("（没有导入过）")
            return 0
        batch = store.imports.get(args.batch_id)
        if action == "show":
            for number, row in enumerate(batch["rows"], 1):
                print(f"{number}. 【{IMPORT_STATUS_NAMES[row['status']]}】{item_text(row)}\n")
            return 0
        if action == "request-approval":
            return _submit_imports(store, [batch], args.by)
        if action == "cancel":
            done = store.imports.cancel(batch["id"], args.by).get("done", 0)
            print(f"[{batch['id']}] 已取消，" + (f"之前写入的 {done} 条保留，剩下的不写" if done else "没有写入"))
            return 0
        with store.coworker.locked():  # 防止期间切换认证模式或换上级
            onboarding = store.load_onboarding()
            if onboarding.auth_mode == AUTH_FEISHU:
                raise ValueError("飞书认证模式只接受直属上级点卡片批准")
            if args.by.strip() != onboarding.profile.supervisor:
                raise ValueError(f"只能由直属上级 {onboarding.profile.supervisor} 批准或拒绝")
            if action == "approve" and not onboarding.is_active:
                raise ValueError(f"同事当前状态 {onboarding.status}，入职审批通过后才能导入")
            store.imports.decide(batch["id"], action == "approve", args.by.strip(), onboarding.profile)
    except (ValueError, KeyError, OSError) as exc:
        print(f"导入失败：{exc.args[0] if isinstance(exc, KeyError) else exc}", file=sys.stderr)
        return 1
    if action == "reject":
        print(f"[{batch['id']}] 已拒绝，没有写入")
        return 0
    print(f"[{batch['id']}] 已写入 {len(batch['rows'])} 条，从下一次起草开始使用")
    if any(row["item"]["type"] == "schedule" for row in batch["rows"]):
        print("导入的定时任务是暂停的，用 schedule list 查看，schedule resume 恢复")
    return 0


def cmd_draft(store: Store, args: argparse.Namespace) -> int:
    if args.draft_action == "add":
        decision = store.authorize_reply(args.group)
        if not decision.allowed:
            print(f"起草被拒绝：{decision.reason}", file=sys.stderr)
            return 1
        try:
            external = args.group in store.load_onboarding().profile.external_groups
            draft = store.drafts.add(
                args.content, args.group, args.by, allow_mentions=args.allow_mentions,
                external=external,
            )
        except ValueError as exc:
            print(f"起草失败：{exc}", file=sys.stderr)
            return 1
        if draft["content"] != args.content.strip():
            print("注意：已去掉正文里的 @ 标签；确需 @ 人请加 --allow-mentions 重新录入")
        if external:
            print("注意：目标群有外部人员，请确认内容不含内部信息")
        print(f"草稿已入队 [{draft['id']}] pending，等待人工确认（批准后才可发送）")
        return 0
    if args.draft_action == "list":
        drafts = store.drafts.list(status=args.status)
        if not drafts:
            print("（暂无草稿）")
        for draft in drafts:
            print(f"[{draft['id']}] {draft['status']} group={draft['group_id']} "
                  f"by={draft['created_by']} "
                  f"{'（会 @ 人）' if draft.get('allow_mentions') else ''}"
                  f"{'（外部群）' if draft.get('external') else ''}"
                  f"{'（私聊）' if draft.get('private_to') else ''}"
                  f"{'（直接回复）' if draft.get('decided_by') == AUTO_REPLY else ''}"
                  f"{'（免审）' if draft.get('decided_by') == EXEMPT else ''}"
                  f"{'（定时照发）' if draft.get('decided_by') == PRESET else ''}"
                  f"{draft['content']}")
        return 0
    try:
        with store.coworker.locked():  # 防止裁决期间切换认证模式
            onboarding = store.load_onboarding()
            if onboarding.auth_mode == AUTH_FEISHU:
                raise ValueError("已启用飞书认证，请运行 feishu request-approval 由审批人在卡片上操作")
            name = onboarding.profile.name
            if args.draft_action == "approve":
                if args.by.strip() == name:
                    raise ValueError(f"AI 同事 {name} 不能批准草稿，须由人工批准")
                waiting = store.drafts.get(args.draft_id)
                marked = check_draft_content(onboarding.profile, waiting)
                if not marked.allowed:
                    raise ValueError(marked.reason)
                if (only := confirmers(onboarding.profile, waiting)) and args.by.strip() not in only:
                    raise ValueError(f"这条涉及要先确认的话题，须由 {'、'.join(only)} 批准")
                draft = store.drafts.approve(args.draft_id, args.by)
                print(f"草稿 [{draft['id']}] 已批准 -> sendable（用 feishu send-draft 发送）")
            else:
                draft = store.drafts.reject(args.draft_id, args.by)
                print(f"草稿 [{draft['id']}] 已拒绝")
    except (ValueError, KeyError) as exc:
        print(f"裁决失败：{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_model(store: Store, args: argparse.Namespace) -> int:
    try:
        usage = UsageLog.from_env(store.dir / "usage.jsonl")
        if args.model_action == "usage":
            if args.by:
                _print_usage_by(store, usage, args.by, args.days, args.group, args.n)
                return 0
            _print_usage(usage)
            print("自动起草（含定时任务）累计 " + _draft_counts(
                [d for d in store.drafts.list()
                 if (d.get("reply_to") or d.get("run_id")) and not d.get("todo")], "条："))
            return 0
        if args.model_action == "jobs":
            # 比提问先到的撤回只为去重而记，不是任务
            jobs = [j for j in JobQueue(store.dir / "jobs.json").list() if not j.get("unseen")]
            if not jobs:
                print("（没有自动起草任务）")
            calls = model_calls(usage.calls())
            drafts = {draft["id"]: draft for draft in store.drafts.list()}
            shown = []
            for job in jobs[-args.n:]:
                draft = drafts.get(job["draft_id"])
                shown.append(stages(job, calls.get(job["message_id"]), draft))
                print(f"{job['message_id']} {job['status']} group={job['group_id']} "
                      f"draft={job['draft_id'] or '-'} {job['reason']}")
                if text := describe_stages(shown[-1], draft):
                    print(f"  {text}")
            for line in summarize(shown):
                print(line)
            return 0
        return _try_model(store, args.group, args.content, args.actor, usage)
    except (ValueError, ModelError) as exc:
        print(f"未得到回复：{exc}", file=sys.stderr)
        return 1


def _usage_line(total: dict) -> str:
    """「3 次（失败 1）；输入 900、输出 120 token；约 0.0021 元」。"""
    failed = total["calls"] - total["succeeded"]
    line = (f"{total['calls']} 次" + (f"（失败或未完成 {failed}）" if failed else "")
            + f"；输入 {total['input_tokens']}、输出 {total['output_tokens']} token"
            + (f"（另有 {total['unknown_tokens']} 次未返回完整 token 数）" if total["unknown_tokens"] else ""))
    if total["cost"] is not None:
        cost = total["cost"]
        line += f"；约 {cost:.4f} 元" if cost < 1 else f"；约 {cost:.2f} 元"
        if total["uncosted"]:
            line += f"（{total['uncosted']} 次没有单价或 token 数，未折算）"
    return line


def _print_usage(usage: UsageLog) -> None:
    for name, period in (("今天", DAY), ("本月", MONTH)):
        total = usage.summarize(usage.calls(usage.period_start(period)))
        print(f"{name}调用 {_usage_line(total)}")
        if total["calls"]:
            print("  其中" + "、".join(
                f"{PURPOSE_NAMES.get(purpose, purpose)} {count} 次"
                for purpose, count in total["purposes"].most_common()))
    print("上限：")
    for limit, used in usage.used():
        print(f"  {f'群 {limit.group} ' if limit.group else ''}{limit.describe(used)}")
    print(f"  每个群每分钟最多 {usage.minute_limit} 次")
    print("上网搜索（和模型调用分开计）：" + "、".join(
        f"{'本月' if period == MONTH else '今天'} {used}/{limit} 次" for period, used, limit in usage.searches())
        + f"，每个群每分钟最多 {usage.search_minute} 次")
    print(f"用到 {usage.alert_percent}% 和到上限时私聊提醒直属上级"
          if usage.alert_percent else "用量提醒已关闭")
    if not usage.prices:
        print(f"没有填模型单价（{PRICES_ENV}），只显示 token")


def _print_usage_by(
    store: Store, usage: UsageLog, by: str, days: int, group: str | None, most: int,
) -> None:
    """最近几天的用量，按天、群、用途、模型或任务分组。除按天外，用 token 多的在前。"""
    since = datetime.fromtimestamp(usage.period_start(DAY)) - timedelta(days=days - 1)
    calls = [c for c in usage.calls(since.timestamp()) if group in (None, c.group)]
    print(f"{since:%Y-%m-%d} 至今{f'，群 {group}' if group else ''}：{_usage_line(usage.summarize(calls))}")
    key: Callable[[Call], str] = {
        "day": lambda c: f"{datetime.fromtimestamp(c.time):%Y-%m-%d}",
        "group": lambda c: c.group,
        "purpose": lambda c: PURPOSE_NAMES.get(c.purpose, c.purpose),
        "model": lambda c: c.model,
        "job": lambda c: c.job or c.id,  # 命令行试用、自动了解团队没有任务，每次调用单独算
    }[by]
    groups: dict[str, list[Call]] = {}
    for call in calls:
        groups.setdefault(key(call), []).append(call)
    if by == "day":
        rows = sorted(groups.items(), reverse=True)
    else:
        rows = sorted(groups.items(), key=lambda row: sum(c.tokens for c in row[1]), reverse=True)
    for name, items in rows[:most]:
        first = items[0]
        if by == "job":
            draft = store.drafts.find_reply(first.job) if first.job else None
            name = (f"{datetime.fromtimestamp(first.time):%m-%d %H:%M} "
                    f"{PURPOSE_NAMES.get(first.purpose, first.purpose)} group={first.group} "
                    f"job={first.job or '-'} draft={draft['id'] if draft else '-'}")
        print(f"  {name}：{_usage_line(usage.summarize(items))}")
    if len(rows) > most:
        print(f"  （另有 {len(rows) - most} 项没有列出，用 -n 调整）")


def _try_model(
    store: Store, group: str, content: str, actor: str, usage: UsageLog, scheduled: bool = False,
) -> int:
    """调用一次模型并打印结果，不建草稿、不发消息。"""
    profile = store.load_onboarding().profile
    if not profile.model_host:
        raise ValueError("档案未授权使用模型，见 docs/MODEL-DESIGN.md")
    client = ModelClient.from_env(profile.model_name, background=scheduled)
    result, asked_at = "error", time.time()
    try:
        reply = generate_reply(
            store.load_onboarding, group, content, client,
            Inbox(store.dir / "inbox.jsonl"), store.memory, usage, asked_at=asked_at,
            scheduled=scheduled, requirements=store.requirements, practices=store.practices,
            purpose=SCHEDULE if scheduled else TRY,
            learned=store.learned.for_model,
            documents=DocumentReader(FeishuAdapter.from_env, store.audit),
            progress=progress_notes(store.changes, store.todos, store.meetings, timer_store=store.timers),
        )
        result = (f"ok messages={reply.message_count} memories={reply.memory_count} "
                  f"learned={reply.learned_count} documents={len(reply.documents)}")
    finally:
        store.audit.append(actor, "schedule.try" if scheduled else "model.try", group,
                           f"model={client.host}/{client.model} result={result}")
    print(reply.completion.text)
    if reply.practice_note:
        print(f"\n参考做法：{reply.practice_note}")
    if reply.memory_groups:
        print(f"\n可参考这些互通的群的记忆：{'、'.join(reply.memory_groups)}")
    if reply.document_note:
        print(f"\n读取的资料：{reply.document_note}")
    print(f"\n（仅供试看，未建草稿、未发送。本次发给 {client.host} 的内容："
          f"{'任务要求' if scheduled else '问题'}、"
          f"{reply.message_count} 条近期群消息、{reply.memory_count} 条团队记忆"
          f"{f'、{reply.learned_count} 条自动整理的团队情况' if reply.learned_count else ''}"
          f"{'、直属上级的工作要求' if reply.used_requirements else ''}"
          f"{f'、{len(reply.documents)} 份资料' if reply.documents else ''}"
          f"{f'、{reply.practice_count} 套做法' if reply.practice_count else ''}；"
          f"{'触发' if scheduled else '提问'}时间按 {format_time(asked_at)} 告诉模型）")
    if not scheduled:
        print("（试看时不知道服务的启动选项，功能清单里没有写「记住」、做法和定时任务）")
    return 0


def cmd_learned(store: Store, args: argparse.Namespace) -> int:
    """自动从群里整理的团队情况：查看、删除。"""
    try:
        if args.learned_action == "forget":
            note = store.learned.forget(args.note_id, args.by)
            print(f"[{note['id']}] 已删除，不再使用：{note['content']}")
            return 0
        for group_id, state in store.learned.groups().items():
            if args.group in (None, group_id):
                read_at = state.get("read_at")
                print(f"群 {group_id} {state.get('name', '')} "
                      f"上次读取 {format_time(read_at) if read_at else '-'}")
        notes = store.learned.list(args.group, args.all)
        for note in notes:
            old = "" if note["status"] == LEARNED_ACTIVE else f"（{note['status']}）"
            print(f"[{note['id']}]{old} group={note['group_id']} {note['kind']}：{note['content']}"
                  f"（依据 {basis(note)}，{len(note['sources'])} 条消息）")
        if not notes:
            print("（还没有整理出内容）")
    except (ValueError, KeyError) as exc:
        print(f"操作失败：{exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    return 0


def cmd_notice(store: Store, args: argparse.Namespace) -> int:
    """开通功能的群通知：查看等着发的、补发、不再等权限、取消。真正发送由运行中的服务做。"""
    try:
        if args.notice_action == "list":
            for entry in (entries := store.notices.pending()):
                state = "正在发" if entry["first_try"] else "不再查权限，等着发" if entry["skip_check"] else "等着发"
                print(f"[{entry['id']}] {state} 群 {entry['group_id']}：{describe_notice(entry['items'])}")
            if not entries:
                print("（没有等着发的通知）")
            return 0
        if args.notice_action == "queue":
            onboarding = store.load_onboarding()
            if not onboarding.is_active:
                raise ValueError(f"同事当前状态 {onboarding.status}，入职审批通过后再试")
            if args.group not in onboarding.profile.group_allowlist:
                raise ValueError(f"群 {args.group} 不在白名单内")
            store.approvals.settle_notices()
            entry = store.notices.queue(onboarding.profile, args.group, args.feature or [], args.by)
        else:
            entry = getattr(store.notices, args.notice_action)(args.notice_id, args.by)
    except (ValueError, KeyError) as exc:
        print(f"操作失败：{exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    print(f"[{entry['id']}] 群 {entry['group_id']}：{describe_notice(entry['items'])}")
    print("已取消，不会发" if args.notice_action == "drop"
          else "服务（带 --auto-draft）运行时会自动发到群里" + (
              "" if entry["skip_check"] else "；要用的飞书权限还没开好的，等开好后再发"))
    return 0


def _limit_note(doc: Document) -> str:
    return (f"，只有 {'、'.join(doc.askers)} 能问" if doc.askers else "") + (
        f"，只给「{doc.own_column}」是提问人本人的行" if doc.own_column else "")


def cmd_document(store: Store, args: argparse.Namespace) -> int:
    """登记给各群使用的云文档和多维表格：查看、试读。登记和撤回用 handover。"""
    onboarding = store.load_onboarding()
    documents = onboarding.profile.documents
    if args.document_action == "list":
        for doc in documents:
            print(f"「{doc.name}」{doc.url} 用于群 {'、'.join(doc.groups)}{_limit_note(doc)}"
                  + (f"；可以在群 {'、'.join(doc.write_groups)} 里提出写入" if doc.write_groups else ""))
        if not documents:
            print("（没有登记资料，用 handover --add-document 登记）")
        return 0
    doc = next((d for d in documents if d.name == args.name), None)
    if doc is None:
        print(f"没有登记过资料「{args.name}」", file=sys.stderr)
        return 1
    decision = authorize_group_action(onboarding, doc.groups[0], READ_GROUP_SCOPE)
    if not decision.allowed:
        print(f"不能读取：{decision.reason}", file=sys.stderr)
        return 1
    reader = DocumentReader(FeishuAdapter.from_env, store.audit)
    reading = reader.read([doc], "-", args.actor)[0]
    if reading.error:
        print(f"没有读到：{reading.error}", file=sys.stderr)
        return 1
    if doc.own_column:  # 命令行没有提问人，只能确认表和人员列都读得到
        print(f"表格和人员列「{doc.own_column}」都读得到。内容要由本人在群里点名提问才给，这里不显示")
        return 0
    print(f"读到 {len(reading.text)} 字{f'（{reading.note}）' if reading.note else ''}，开头是：\n"
          f"{reading.text[:300]}")
    return 0


def cmd_change(store: Store, args: argparse.Namespace) -> int:
    """写资料的提议：查看、重发审批卡片。提出只能在群里，批准只能在卡片上。"""
    if args.change_action == "list":
        changes = store.changes.list(args.status)
        for c in changes[-args.n:]:
            print(f"[{c['id']}] {c['status']} group={c['group_id']} 「{c['document']}」{c['action']} "
                  f"提出人={c['requester'] or c['requester_open_id']} 裁决={c['decided_by'] or '-'} "
                  f"{c['created_at']} {c['reason']}".rstrip())
        if not changes:
            print("（没有写入提议）")
        return 0
    try:
        names = _deliver(store, FeishuAdapter.from_env(),
                         store.approvals.create_change(args.change_id, args.by))
    except (FeishuError, OSError, ValueError, KeyError) as exc:
        print(f"发起审批失败：{exc}", file=sys.stderr)
        return 1
    print(f"审批卡片已私聊发给 {names}，24 小时内有效；须运行 serve-webhook 或 serve-ws 才能接收点击结果")
    return 0


def cmd_todo(store: Store, args: argparse.Namespace) -> int:
    """飞书任务：查看、停止提醒、重发审批卡片。提出只能在群里，批准只能在卡片上。"""
    try:
        if args.todo_action == "list":
            todos = store.todos.list(None if args.all else TODO_OPEN, args.group)
            for t in todos[-args.n:]:
                print(f"[{t['id']}] {STATUS_NAMES[t['status']]} group={t['group_id']} {todo_line(t)} "
                      f"提醒 {len(t['reminded'])} 次 {t['reason']}".rstrip())
            if not todos:
                print("（没有任务）" if args.all else "（没有还没办完的任务，加 --all 看全部）")
            return 0
        todo = store.todos.by_number(args.number)
        if todo is None:
            raise ValueError(f"没有任务 {args.number}")
        if args.todo_action == "mute":
            store.todos.mute(todo["id"], "管理员停止提醒", args.by)
            print(f"任务 {args.number} 不再提醒；仍会核对有没有办完，飞书里的任务没有改动")
            return 0
        names = _deliver(store, FeishuAdapter.from_env(), store.approvals.create_todo(todo["id"], args.by))
    except (FeishuError, OSError, ValueError, KeyError) as exc:
        print(f"任务操作失败：{exc}", file=sys.stderr)
        return 1
    print(f"审批卡片已私聊发给 {names}，24 小时内有效；须运行 serve-webhook 或 serve-ws 才能接收点击结果")
    return 0


def cmd_meeting(store: Store, args: argparse.Namespace) -> int:
    """会议：查看、重发审批卡片。提出只能在群里，批准只能在卡片上。"""
    try:
        if args.meeting_action == "list":
            items = [m for m in store.meetings.list(None if args.all else MEETING_OPEN, args.group)
                     if args.all or parse_moment(m["end_now"]) > time.time()]
            for m in items[-args.n:]:
                start, end = (m["start_now"], m["end_now"]) if m["status"] == MEETING_OPEN else (m["start"], m["end"])
                print(f"[{m['id']}] {MEETING_STATUS_NAMES[m['status']]} group={m['group_id']} "
                      f"会议 {m['number']}「{m['title']}」{ACTION_NAMES[m['action']]} "
                      f"{span_text(start, end) if start else ''} {m['reason']}".rstrip())
            if not items:
                print("（没有会议）" if args.all else "（没有还没开的会议，加 --all 看全部）")
            return 0
        item = store.meetings.pending_of(args.number)
        if item is None:
            raise ValueError(f"会议 {args.number} 没有等批准的提议")
        names = _deliver(store, FeishuAdapter.from_env(), store.approvals.create_meeting(item["id"], args.by))
    except (FeishuError, OSError, ValueError, KeyError) as exc:
        print(f"会议操作失败：{exc}", file=sys.stderr)
        return 1
    print(f"审批卡片已私聊发给 {names}，24 小时内有效；须运行 serve-webhook 或 serve-ws 才能接收点击结果")
    return 0


def cmd_mail(store: Store, args: argparse.Namespace) -> int:
    """查看登记的邮箱，核对读不读得到。不显示邮件内容；查邮件只能由档案点名的人私聊提出。"""
    try:
        mailboxes = store.load_onboarding().profile.mailboxes
        if args.mail_action == "list":
            print(describe_mailboxes(mailboxes) or "（没有登记邮箱，用 handover --mailbox 登记）")
            return 0
        mailbox = next((m for m in mailboxes if m.name == args.name), None)
        if mailbox is None:
            raise ValueError(f"没有登记过邮箱「{args.name}」")
        adapter = FeishuAdapter.from_env()
        ids = adapter.mail_ids(mailbox.address, 5)
        print(f"能列出收件箱里的邮件（看了最近 {len(ids)} 封）")
        if ids:
            message = adapter.mail(mailbox.address, ids[0], "plain_text_full")
            for label, key in (("主题", "subject"), ("来信地址", "head_from"), ("正文", "body_plain_text")):
                print(f"  {label}：{'读得到' if message.get(key) else '没有读到，请检查对应的权限，或换一封信再试'}")
    except (FeishuError, OSError, ValueError) as exc:
        print(f"邮箱操作失败：{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_approval(store: Store, args: argparse.Namespace) -> int:
    """飞书审批：查看登记、核对表单、订阅事件。代拟只能在群里提，提交只能由申请人在卡片上确认。"""
    try:
        types = store.load_onboarding().profile.approval_types
        if args.approval_action == "list":
            for item in types:
                print(_describe_type(item))
                for number, check in enumerate(item.checks, 1):
                    print(f"  {number}. {check}")
            if not types:
                print("（没有登记飞书审批，用 handover --approval 登记）")
            return 0
        if args.approval_action == "history":
            for f in store.filings.list()[-args.n:]:
                print(f"代拟 [{f['id']}] {f['created_at']} 「{f['type']}」{FILING_STATUS_NAMES[f['status']]} "
                      f"{f['serial']} {f['reason']}".rstrip())
            for p in store.prechecks.list()[-args.n:]:
                print(f"预审 [{p['id']}] {p['created_at']} 「{p['type']}」{p['serial']} {summary(p['results'])} {p['status']}")
            return 0
        item = next((t for t in types if t.name == args.name), None)
        if item is None and args.approval_action == "show" and args.name.isascii():
            item = ApprovalType.create("未登记", args.name)  # 登记之前先看看表单和节点，只读
        if item is None:
            raise ValueError(f"没有登记过审批「{args.name}」")
        adapter = FeishuAdapter.from_env()
        if args.approval_action == "subscribe":
            adapter.subscribe_approval(item.code)
            store.audit.append(args.by, "approval.subscribe", item.name, f"code={item.code}")
            print(f"已订阅「{item.name}」；飞书后台还要添加事件「审批任务状态变更」")
            return 0
        definition = adapter.approval_definition(item.code)
        fields = parse_fields(definition.get("form"))
        print(f"飞书里的名称：{definition.get('approval_name')}")
        for f in fields:
            print(f"  {f.name}（{f.type}{'，必填' if f.required else ''}{'' if f.fillable else '，代拟时不会填'}）"
                  + (f" 选项：{'、'.join(f.options)}" if f.options else ""))
        print("审批节点：" + "、".join(str(n.get("name") or "（没有名称）") for n in definition.get("node_list") or []))
        print(f"不能代拟：{why}" if (why := cannot_file(definition, fields)) else "可以代拟")
    except (FeishuError, OSError, ValueError) as exc:
        print(f"审批操作失败：{exc}", file=sys.stderr)
        return 1
    return 0


def _print_schedule(task: dict) -> None:
    at = next_time(task, time.time())
    state = "已过，不会再运行" if at is None else f"下次 {format_time(at)}" if task["enabled"] else "已暂停"
    print(f"[{task['id']}] {task['name']} group={task['group_id']} {describe(task)} {state}")


def cmd_schedule(store: Store, args: argparse.Namespace) -> int:
    action = args.schedule_action
    try:
        if action == "list":
            tasks = store.schedules.list()
            if not tasks:
                print("（没有定时任务）")
            for task in tasks:
                _print_schedule(task)
                print("  群内巡检" if task.get("patrol") else f"  到点照发：{task['text']}" if task.get("text")
                      else f"  任务要求：{task['prompt']}")
        elif action == "add":
            profile = store.load_onboarding().profile
            if args.group not in profile.model_groups:
                raise ValueError(f"档案未授权把群 {args.group} 的消息发给模型，"
                                 "见 docs/MODEL-DESIGN.md")
            if args.patrol and args.group not in profile.patrol_groups:
                raise ValueError(f"档案未授权巡检群 {args.group}，见 docs/MODEL-DESIGN.md")
            task = store.schedules.add(args.name, args.group, args.time, args.days,
                                       args.prompt or "", args.actor, args.patrol)
            _print_schedule(task)
            if args.group in profile.external_groups:
                print("注意：该群有外部人员，任务要求里不要写内部信息")
            print("到点后只生成草稿，仍须审批人批准才会发到群里；"
                  "须用 feishu serve-webhook --schedule 或 serve-ws --schedule 运行服务")
        elif action == "try":
            task = store.schedules.get(args.schedule_id)
            if task.get("patrol"):
                return _try_patrol(store, task["group_id"], args.actor)
            if task.get("text"):
                print(f"到点照原文发，不调用模型：\n{task['text']}")
                return 0
            return _try_model(store, task["group_id"], task["prompt"], args.actor,
                              UsageLog.from_env(store.dir / "usage.jsonl"), scheduled=True)
        elif action == "request-approval":
            timer = store.timers.by_number(args.number)
            if timer is None:
                raise ValueError(f"没有定时 {args.number}")
            names = _deliver(store, FeishuAdapter.from_env(), store.approvals.create_timer(timer["id"], args.actor))
            print(f"{timer_name(timer)}审批卡片已私聊发给 {names}，24 小时内有效")
        elif action == "remove":
            task = store.schedules.remove(args.schedule_id, args.actor)
            print(f"[{task['id']}] {task['name']} 已删除")
        else:
            _print_schedule(store.schedules.set_enabled(
                args.schedule_id, action == "resume", args.actor))
    except (ValueError, KeyError, ModelError, FeishuError, OSError) as exc:
        print(f"定时任务操作失败：{exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    return 0


def _patrol(store: Store, client: ModelClient, inbox: Inbox, usage: UsageLog,
            group_id: str, now: float, job: str = "") -> PatrolResult:
    """巡检一次。AI 同事回复过的、以前起草过提醒的（不论批没批准）都不再提。

    请它写资料、建任务、约会议、设定时消息的，办没办成都私聊告诉提出人，群里看不到，也算回复过。
    """
    drafts = store.drafts.list()
    handled = {item["message_id"] for item in (
        *store.changes.list(), *store.todos.list(), *store.meetings.list(), *store.timers.list())}
    return run_patrol(
        store.coworker.load, group_id, client, inbox, usage,
        answered=handled | {d["reply_to"] for d in drafts if d["status"] == DRAFT_SENT and d.get("reply_to")},
        reminded={message_id for d in drafts for message_id in d.get("about", [])},
        now=now, job=job)


def cmd_patrol(store: Store, args: argparse.Namespace) -> int:
    return _try_patrol(store, args.group, args.actor)


def _try_patrol(store: Store, group_id: str, actor: str) -> int:
    """巡检一次并打印结果，不建草稿、不发消息。"""
    now, detail = time.time(), "result=error"
    try:
        profile = store.load_onboarding().profile
        if not profile.model_host:
            raise ValueError("档案未授权使用模型，见 docs/MODEL-DESIGN.md")
        client = ModelClient.from_env(profile.model_name, background=True)
        try:
            result = _patrol(
                store, client, Inbox(store.dir / "inbox.jsonl"),
                UsageLog.from_env(store.dir / "usage.jsonl"), group_id, now)
            detail = f"result=ok messages={result.message_count} findings={len(result.findings)}"
        finally:
            store.audit.append(actor, "patrol.try", group_id,
                               f"model={client.host}/{client.model} {detail}")
    except (ValueError, ModelError) as exc:
        print(f"巡检失败：{exc}", file=sys.stderr)
        return 1
    print(reminder(result.findings, now) if result.findings else "没有发现需要提醒的事。")
    if result.dropped:
        print("\n模型列出但没有采用的：")
        for text, reason in result.dropped:
            print(f"- {text}（{reason}）")
    print(f"\n（仅供试看，未建草稿、未发送。本次发给 {client.host} 的内容："
          f"{result.message_count} 条群消息；巡检时间按 {format_time(now)} 告诉模型）"
          if result.message_count else "\n（最近没有可能要提醒的消息，没有调用模型）")
    return 0


def _tasknet_client(store: Store) -> TasknetClient:
    config = DeploymentConfig.from_env()
    return TasknetClient(
        store.load_onboarding(), transport_from_config(config), config,
        store.drafts, store.audit, store.task_state,
    )


def cmd_tasknet(store: Store, args: argparse.Namespace) -> int:
    """任务网领单：配置走环境变量（见 docs/DEPLOYMENT-MODES.md）。

    未与真实任务网/AgentNet 联调；本地自测先起模拟服务端
    scripts/mock_tasknet_server.py，再把 COWORKER_TASK_GATEWAY_URL
    指向它。L2 任务进草稿门：draft approve 后用 submit-approved 交回执。
    """
    try:
        if args.tasknet_action == "status":
            config = DeploymentConfig.from_env(require_gateway=False)
            summary = config.summary()
            print(" ".join(f"{key}={value}" for key, value in summary.items()))
            onboarding = store.load_onboarding()
            print(f"同事 {onboarding.profile.name} 状态 {onboarding.status}"
                  f"（active 才能领单）")
            return 0
        client = _tasknet_client(store)
        if args.tasknet_action == "register":
            client.register()
            print(f"已注册能力卡片（{client.config.mode} 模式，"
                  f"{client.config.channel} 通道）")
        elif args.tasknet_action == "heartbeat":
            client.heartbeat()
            print("心跳正常")
        elif args.tasknet_action in ("run-once", "claim-once"):
            result = client.run_once()
            outcome = result["outcome"]
            if outcome == "idle":
                print("暂无可领任务")
            elif outcome == "pending_approval":
                print(f"已领 L2 任务 {result['task_id']}，草稿 [{result['draft_id']}] "
                      "待人工批准（draft approve 后 tasknet submit-approved 交回执）")
            elif outcome == "rejected_not_active":
                print("同事未 active，未领单（已记审计）", file=sys.stderr)
                return 1
            else:
                print(f"任务 {result['task_id']} 处理结果：{outcome}"
                      + (f"，草稿 [{result['draft_id']}]" if result["draft_id"] else ""))
        elif args.tasknet_action == "submit-approved":
            result = client.submit_approved(args.draft_id, args.by)
            print(f"任务 {result['task_id']} 回执已交：{result['outcome']}")
    except (TasknetError, ValueError, KeyError) as exc:
        print(f"领单失败：{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_audit(store: Store, args: argparse.Namespace) -> int:
    entries = store.audit.tail(args.n)
    if not entries:
        print("（审计日志为空）")
    for entry in entries:
        unverified = entry.get("auth", SELF_ASSERTED) == SELF_ASSERTED
        print(f"{entry['timestamp']} {entry['actor']}{'(未认证)' if unverified else ''} "
              f"{entry['action']} "
              f"target={entry['target']} {entry['detail']}")
    return 0


def cmd_people(store: Store, args: argparse.Namespace) -> int:
    try:
        if args.people_action == "invite":
            person, code = store.people.invite(args.name, args.actor)
            print(f"[{person['id']}] {person['name']} 的配对码（{INVITE_TTL_SECONDS // 60} 分钟内有效，"
                  f"只显示这一次）：{code}")
            print("请当面交给本人，由本人私聊发给机器人；机器人会回一个核对码，"
                  "向本人问到后运行 people confirm")
        elif args.people_action == "confirm":
            person = store.people.confirm(args.person_id, args.check, args.actor)
            print(f"[{person['id']}] {person['name']} 绑定已生效")
        elif args.people_action == "disable":
            person = store.people.disable(args.person_id, args.actor)
            print(f"[{person['id']}] {person['name']} 已停用")
        else:
            people = store.people.list()
            if not people:
                print("（名册为空）")
            for person in people:
                print(f"[{person['id']}] {person['name']} {person['status']} "
                      f"open_id={person['open_id'] or '-'} 绑定时间={person['bound_at'] or '-'}")
    except (ValueError, KeyError) as exc:
        print(f"名册操作失败：{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_feishu(store: Store, args: argparse.Namespace) -> int:
    if args.feishu_action == "send-draft":
        try:
            adapter = FeishuAdapter.from_env()
        except FeishuConfigError as exc:
            print(f"飞书未配置：{exc}", file=sys.stderr)
            return 1
        tasking = _tasking(
            store, adapter, Inbox(store.dir / "inbox.jsonl"),
            lambda person, text: _notify(adapter, person, text))
        try:
            draft = send_draft(
                store.drafts, args.draft_id, adapter,
                authorize=lambda d: _authorize_send(store, tasking, d, adapter, []),
                actor=args.by,
            )
        except (ValueError, KeyError) as exc:
            print(f"发送被草稿门拒绝：{exc}", file=sys.stderr)
            return 1
        except FeishuError as exc:
            print(f"飞书发送失败（草稿仍为 sendable，可重试）：{exc}", file=sys.stderr)
            return 1
        where = "私聊发给提问人" if draft.get("answer_to") or draft.get("private_to") else f"发送到飞书群 {draft['group_id']}"
        print(f"草稿 [{draft['id']}] 已{where} -> sent")
        return 0
    if args.feishu_action == "request-approval":
        return _request_approval(store, args)
    return _serve(store, args)


def _request_approval(store: Store, args: argparse.Namespace) -> int:
    try:
        adapter = FeishuAdapter.from_env()
        names = _deliver(store, adapter, store.approvals.create_draft(args.draft_id, args.by))
    except (FeishuError, OSError, ValueError, KeyError) as exc:
        print(f"发起审批失败：{exc}", file=sys.stderr)
        return 1
    print(f"审批卡片已私聊发给 {names}，24 小时内有效；须运行 serve-webhook 或 serve-ws 才能接收点击结果")
    return 0


def _check_recipient(store: Store, draft: dict, decision: Decision) -> Decision:
    """只能私聊发给提问人的，再查一次名册：起草后停用或换过绑定的不发。"""
    person = draft.get("answer_person")
    if decision.allowed and person:
        current = store.people.find_active(open_id=draft["answer_to"])
        if current is None or current["id"] != person["id"]:
            return Decision(False, "提问人已停用或换过绑定，请重新提问")
    return decision


def _private_chat(store: Store, adapter: FeishuAdapter, only: list[str]) -> PrivateChat:
    return PrivateChat(
        store.coworker, store.people, store.drafts, store.memory, store.learned,
        store.requirements, UsageLog.from_env(store.dir / "usage.jsonl"), adapter,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name), only,
        store.chat_starts)


def _authorize_send(
    store: Store, tasking: Tasking, draft: dict, adapter: FeishuAdapter, only: list[str],
) -> Decision:
    """发送前的授权检查；任务提醒另外核对任务还没办完，私聊的另外核对提问人还在用到的群里。"""
    onboarding = store.load_onboarding()
    if draft["decided_by"] == AUTO_REPLY and needs_confirmation(onboarding.profile, draft):
        return Decision(False, "放行之后登记或改过要先确认的话题，请重新提问")
    if draft.get("private_to"):
        if draft["decided_by"] == AUTO_REPLY:
            return Decision(False, "私聊回答没有发出的，请提问人重新问一次")
        private = _private_chat(store, adapter, only)  # 没开自动起草时，之前发出的卡片仍可能被批准
        private.recheck(draft)
        return private.authorize_reply(onboarding, draft)
    decision = _check_recipient(store, draft, authorize_draft(onboarding, draft))
    return tasking.check_reminder(draft) if decision.allowed and draft.get("todo") else decision


def _notify(adapter: FeishuAdapter, person: dict, text: str) -> bool:
    try:
        adapter.send_private_text(person["open_id"], text)
        return True
    except (FeishuError, OSError, ValueError) as exc:
        print(f"[approval] 通知未送达 {person['name']}：{exc}", file=sys.stderr)
        return False


def _save_chat_names(store: Store, adapter: FeishuAdapter) -> None:
    """存下群名供后台显示；查不到不影响登录，后台改为显示群 ID。"""
    try:
        store.chat_names.refresh(adapter.joined_chats(), store.coworker.load().profile.group_allowlist)
    except (FeishuError, OSError, ValueError) as exc:
        print(f"[web] 没有更新群名：{exc}", file=sys.stderr)


def cmd_web(store: Store, args: argparse.Namespace) -> int:
    """只读后台，见 docs/WEB-DESIGN.md。"""
    if args.web_action == "serve":
        from .web import serve

        return serve(store, args.host, args.port, args.public_url)
    store.load_onboarding()
    try:
        code = store.login_codes.issue(args.by)
    except (OSError, ValueError) as exc:
        print(f"没有生成登录码：{exc}", file=sys.stderr)
        return 1
    try:
        _save_chat_names(store, FeishuAdapter.from_env(long_connection=True))
    except FeishuConfigError:
        print("（没有设置飞书凭据，不更新群名）", file=sys.stderr)
    print(f"后台登录码：{code}\n5 分钟内有效，只能用一次；须在后台启动之后生成")
    return 0


def _tasking(
    store: Store, adapter: FeishuAdapter, inbox: Inbox, notify,
    bot_id: Callable[[], str] = str, only: list[str] | None = None, exempter: Exempter | None = None,
) -> Tasking:
    def deliver_reminder(draft_id: str) -> str:
        draft = store.drafts.get(draft_id)
        return _deliver(store, adapter, store.approvals.create_draft(draft_id, draft["created_by"]))

    def send_reminder(draft_id: str) -> None:
        def authorize(draft: dict) -> Decision:
            decision = exempter.authorize_send(draft)
            return _authorize_send(store, tasking, draft, adapter, only or []) if decision.allowed else decision

        send_draft(store.drafts, draft_id, adapter, authorize=authorize, actor=EXEMPT, via="auto")

    tasking = Tasking(
        store.todos, store.coworker, store.drafts, adapter, inbox,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"),
        lambda todo: _deliver(store, adapter, store.approvals.create_todo(
            todo["id"], todo["requester"] or todo["requester_open_id"])),
        deliver_reminder,
        lambda draft_id: store.approvals.requested(KIND_DRAFT, draft_id),
        lambda open_id, text: notify({"name": open_id, "open_id": open_id}, text),
        lambda text: _alert(store, notify, text), bot_id, only or [], exempter=exempter,
        send_reminder=send_reminder)
    return tasking


def _booking(
    store: Store, adapter: FeishuAdapter, inbox: Inbox, notify, bot_id: Callable[[], str] = str,
    exempter: Exempter | None = None,
) -> Booking:
    def is_supervisor(open_id: str) -> bool:
        try:
            return store.approvals.supervisor()["open_id"] == open_id
        except ValueError:
            return False

    return Booking(
        store.meetings, store.coworker, adapter, inbox,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"),
        lambda item: _deliver(store, adapter, store.approvals.create_meeting(
            item["id"], item["requester"] or item["requester_open_id"])),
        lambda open_id, text: notify({"name": open_id, "open_id": open_id}, text),
        lambda text: _alert(store, notify, text), is_supervisor, bot_id, exempter=exempter)


def _applying(
    store: Store, adapter: FeishuAdapter, inbox: Inbox, notify, bot_id: Callable[[], str] = str,
) -> Applying:
    return Applying(
        store.filings, store.coworker, adapter, inbox,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"),
        lambda item: _deliver(store, adapter, store.approvals.create_filing(
            item["id"], item["requester"] or item["requester_open_id"])),
        lambda open_id, text: notify({"name": open_id, "open_id": open_id}, text),
        lambda open_id: (store.people.find_active(open_id=open_id) or {}).get("name", ""), bot_id)


def _making(
    store: Store, adapter: FeishuAdapter, inbox: Inbox, notify, bot_id: Callable[[], str] = str,
) -> Making:
    return Making(
        store.works, store.drafts, store.coworker, adapter, inbox,
        # 一份 PPT 的内容比回答长得多，按较长的时限等
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name, background=True),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"),
        lambda item: _deliver(store, adapter, store.approvals.create_work(
            item["id"], item["requester"] or item["requester_open_id"])),
        lambda open_id, text: notify({"name": open_id, "open_id": open_id}, text),
        lambda text: _alert(store, notify, text), bot_id)


def _scheduling(
    store: Store, adapter: FeishuAdapter, inbox: Inbox, notify, bot_id: Callable[[], str] = str,
    exempter: Exempter | None = None,
) -> Scheduling:
    return Scheduling(
        store.timers, store.coworker, store.drafts, adapter, inbox,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"),
        lambda timer: _deliver(store, adapter, store.approvals.create_timer(
            timer["id"], timer["requester"] or timer["requester_open_id"])),
        lambda open_id, text: notify({"name": open_id, "open_id": open_id}, text), bot_id, exempter=exempter)


def _prechecking(store: Store, adapter: FeishuAdapter, notify) -> Prechecking:
    def send(open_id: str, title: str, lines: list[str], record: dict | None) -> None:
        if record is None:
            adapter.send_private_card(open_id, notice_card(title, lines))
            return
        ticket = store.approvals.create_precheck(record)
        try:
            adapter.send_private_card(open_id, notice_card(title, [
                *lines, "点下面的按钮，会把审批编号和各项结论登记到表格，不含审批内容；不点就不登记。"],
                ticket.request["id"], "把预审结果登记到表格"))
        except Exception:
            store.approvals.void(ticket.request["id"])
            raise

    return Prechecking(
        store.prechecks, store.coworker, adapter,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name, background=True),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"), send,
        lambda open_id, text: notify({"name": open_id, "open_id": open_id}, text))


def _mailing(store: Store, adapter: FeishuAdapter) -> Mailing:
    def notify(open_id: str, text: str, key: str) -> bool:
        try:
            adapter.send_private_text(open_id, text, key)
            return True
        except (FeishuError, OSError, ValueError) as exc:
            print(f"[mail] 私聊没有送达：{exc}", file=sys.stderr)
            return False

    return Mailing(
        store.coworker, store.people, adapter, store.audit,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"),
        lambda open_id, title, lines: adapter.send_private_card(open_id, notice_card(title, lines)), notify)


def _exempter(store: Store, adapter: FeishuAdapter, notify) -> Exempter:
    def is_internal(group_id: str) -> bool:
        return next((c.get("external") for c in adapter.joined_chats() if c.get("chat_id") == group_id), None) is False

    return Exempter(
        store.exemptions, store.coworker, store.todos, store.meetings, store.changes, store.drafts,
        store.timers, is_internal,
        lambda text: _alert(store, notify, text), store.exempt_notes.__setitem__,
        store.group_name)


def _alert(store: Store, notify, text: str) -> bool:
    """私聊通知直属上级，返回是否送达。"""
    try:
        return notify(store.approvals.supervisor(), text)
    except ValueError as exc:
        print(f"[auto] 无法通知直属上级：{exc}", file=sys.stderr)
        return False


def _auto_drafter(
    store: Store, adapter: FeishuAdapter, inbox: Inbox, notify,
    questions: bool, schedule: bool, only: list[str], private: PrivateChat | None = None,
    bot_id: Callable[[], str] = str, writing: Writing | None = None, tasking: Tasking | None = None,
    booking: Booking | None = None, applying: Applying | None = None,
    prechecking: Prechecking | None = None, mailing: Mailing | None = None, teach: bool = False,
    exempter: Exempter | None = None, making: Making | None = None,
    scheduling: Scheduling | None = None,
) -> AutoDrafter:
    """建自动起草线程。配置不全时抛错，不带病启动。"""
    profile = store.load_onboarding().profile
    if not (profile.model_groups or profile.mailboxes or any(t.checks for t in profile.approval_types)):
        raise ValueError("档案未授权把任何群的消息发给模型，见 docs/MODEL-DESIGN.md")
    if ModelClient.from_env(profile.model_name).host != profile.model_host:
        raise ValueError("配置的模型服务与档案授权的不一致")
    usage = UsageLog.from_env(store.dir / "usage.jsonl")

    def generate(job: dict) -> tuple[str, dict]:
        current = store.coworker.load().profile  # 档案可能已改，每次重新读取
        if not current.model_host:
            raise ValueError("档案未授权使用模型")
        if job.get("fixed"):
            task = store.schedules.get(job["schedule_id"])
            return task["text"], {}
        if job.get("search"):
            found = _search(store, job["group_id"], job["question"], ModelClient.from_env(current.model_name),
                            usage, job["message_id"], job["asked_at"])
            return found.text, {"search_note": found.note}
        if job.get("minutes"):
            written = answer_from_minutes(
                store.coworker.load, job["group_id"], job["question"], job.get("asker", ""),
                ModelClient.from_env(current.model_name, background=True),  # 记录很长，按较长的时限等
                MinutesReader(lambda: adapter), usage, store.audit, job["message_id"])
            return written.text, {"minutes_note": written.note}
        asker = job.get("asker", "")
        person = store.people.find_active(open_id=asker) if asker else None
        reply = generate_reply(
            store.coworker.load, job["group_id"], job["question"],
            ModelClient.from_env(current.model_name, background=is_scheduled(job)),
            inbox, store.memory, usage,
            message_id=job["message_id"], asked_at=job["asked_at"],
            scheduled=is_scheduled(job), requirements=store.requirements,
            practices=store.practices, bot_id=bot_id(), learned=store.learned.for_model,
            documents=DocumentReader(lambda: adapter, store.audit),
            files=FileReader(lambda: adapter, store.audit), files_from=job.get("files_from"),
            asker=asker, asker_person=person,
            thread_id=job.get("thread_id", ""), root_id=job.get("root_id", ""),
            service=Service(teach, store.schedules.list() if schedule else [], schedule and questions),
            progress=progress_notes(store.changes, store.todos, store.meetings, bot_id(), store.timers),
        )
        return reply.completion.text, {
            "practice_ids": reply.practice_ids, "practice_note": reply.practice_note,
            "documents": reply.documents, "document_note": reply.document_note,
            "memory_groups": reply.memory_groups,
            "file_note": reply.file_note,
            **({"answer_to": asker, "answer_person": person and {"id": person["id"], "name": person["name"]},
                "own_columns": reply.own_columns}
               if reply.private else {})}

    def patrol(job: dict) -> tuple[str, list[str]]:
        current = store.coworker.load().profile
        if not current.model_host:
            raise ValueError("档案未授权使用模型")
        now = time.time()
        findings = _patrol(store, ModelClient.from_env(current.model_name, background=True), inbox, usage,
                           job["group_id"], now, job["message_id"]).findings
        return (reminder(findings, now) if findings else "",
                [finding.message_id for finding in findings])

    def check(job: dict) -> None:
        if is_scheduled(job) and not any(
            task["enabled"] for task in store.schedules.list() if task["id"] == job["schedule_id"]
        ):
            raise ValueError("任务已暂停或删除")

    def send(draft_id: str) -> None:
        # 发送前再查一次授权，放行之后被停用或收回授权的不发
        def authorize(draft: dict) -> Decision:
            if draft["decided_by"] == EXEMPT:
                return exempter.authorize_send(draft)
            if draft["decided_by"] == PRESET:
                return scheduling.authorize_send(draft)
            check = private.authorize_auto if draft.get("private_to") else authorize_auto_reply
            return _check_recipient(store, draft, check(store.load_onboarding(), draft))

        send_draft(store.drafts, draft_id, adapter, authorize=authorize,
                   actor=store.drafts.get(draft_id)["decided_by"] or AUTO_REPLY, via="auto")

    def screen(job: dict, answer: str, details: dict) -> dict:
        asker = (store.people.find_active(person_id=job["private_to"]) if job.get("private_to")
                 else store.people.find_active(open_id=job.get("asker", "")) if job.get("asker") else None)
        return screen_topics(
            store.coworker.load, job["group_id"], job["question"], answer,
            [details.get(key, "") for key in ("document_note", "file_note", "search_note")],
            lambda: ModelClient.from_env(store.coworker.load().profile.model_name), usage, job["message_id"],
            {"open_id": asker["open_id"] if asker else job.get("asker", ""), "name": asker["name"] if asker else ""},
            bool(job.get("private_to")))

    queue = JobQueue(store.dir / "jobs.json")

    def collect() -> list[str]:
        active = store.coworker.load().is_active
        return store.schedules.collect(queue.add_scheduled, active, only)

    return AutoDrafter(
        queue, store.coworker, store.drafts, store.audit, generate,
        lambda draft_id, actor: _deliver(
            store, adapter, store.approvals.create_draft(draft_id, actor)),
        lambda text: _alert(store, notify, text), questions, collect if schedule else None, usage, only, check, patrol,
        send, private, writing,
        lambda proposal_id: any(
            store.approvals.requested(kind, proposal_id) for kind in (
                KIND_CHANGE, KIND_TODO, KIND_MEETING, KIND_FILING, KIND_WORK, KIND_TIMER)),
        tasking, booking, store.group_name,
        lambda job, text: adapter.send_text(
            job["group_id"], text, dedup_key=note_key(job["message_id"]), reply_to=job["message_id"]),
        lambda message_id: _withdraw_recalled(store, message_id), parallel_from_env(),
        applying, prechecking, mailing, exempter, making, screen, scheduling,
    )


def _search(
    store: Store, group_id: str, question: str, client: ModelClient, usage: UsageLog,
    message_id: str = "", asked_at: float | None = None,
) -> SearchReply:
    """上网搜一次并写出回答。名册、档案里的人名和登记资料的名称都不能出现在搜索词里。"""
    profile = store.coworker.load().profile
    private = [
        *(person["name"] for person in store.people.list()), profile.supervisor, profile.department_approver,
        *profile.draft_approvers, *profile.collaborators, *profile.private_chat_users,
        *(doc.name for doc in profile.documents), *(box.name for box in profile.mailboxes), *blocked_words(),
    ]
    return answer_from_web(store.coworker.load, group_id, question, client, SearchClient.from_env,
                           usage, store.audit, private, message_id, asked_at)


def cmd_search(store: Store, args: argparse.Namespace) -> int:
    """真的搜一次、调用一次模型并打印回答，不建草稿、不发消息。计入次数。"""
    profile = store.load_onboarding().profile
    try:
        found = _search(store, args.group, f"上网查：{args.content}", ModelClient.from_env(profile.model_name),
                        UsageLog.from_env(store.dir / "usage.jsonl"))
    except (ValueError, ModelError, SearchError) as exc:
        print(f"未得到回答：{exc}", file=sys.stderr)
        return 1
    print(found.text)
    print(f"\n（仅供试看，未建草稿、未发送。{found.note}）")
    return 0


def cmd_minutes(store: Store, args: argparse.Namespace) -> int:
    """核对权限和文字记录的格式。整理只能由妙记的所有者在群里提出。"""
    try:
        token, _ = parse_minutes_request(args.link)
        reader = MinutesReader(FeishuAdapter.from_env)
        info = reader.info(token)
        owner = store.people.find_active(open_id=info.get("owner_id") or "")
        print(f"妙记信息：读得到；所有者：{owner['name'] if owner else '不在名册里' if info.get('owner_id') else '没有读到'}")
        text = reader.transcript(token)
        lines = parse_transcript(text)
        print(f"文字记录：读得到，{len(text)} 字，{len(lines)} 段；"
              f"认出发言人和时间的有 {sum(bool(line.speaker) for line in lines)} 段")
        if not any(line.speaker for line in lines):
            print("没有认出发言人。开头几行是这样的（字已换成「字」和 x，不含内容，可以直接反馈）：")
            print("\n".join(f"  {row}" for row in shape(text)))
    except (FeishuError, OSError, ValueError) as exc:
        notice = getattr(exc, "notice", "")
        print(f"没有读到：{exc}" + (f"。{notice}" if notice and notice != str(exc) else ""), file=sys.stderr)
        return 1
    return 0


def _withdraw_recalled(store: Store, message_id: str) -> None:
    """消息被撤回：作废由它而来的、还没发出的草稿和还没批准的提议。已经批准的照办。"""
    if store.drafts.withdraw(message_id):
        print(f"[recall] {message_id} 已撤回，草稿作废")
    for proposals in (store.changes, store.todos, store.meetings, store.filings, store.works, store.timers):
        item = proposals.find_message(message_id)
        if item is None or item["status"] not in (PROPOSAL_PENDING, MEETING_CHOOSING):
            continue
        try:
            proposals.decide(item["id"], False, item["requester"] or item["requester_open_id"],
                             via="feishu_recall", auth=VERIFIED)
            print(f"[recall] {message_id} 已撤回，提议 [{item['id']}] 作废")
        except ValueError as exc:  # 刚好同时被裁决
            print(f"[recall] {message_id} 已撤回，但提议没有作废：{exc}", file=sys.stderr)


def _quote(proposal: dict) -> str:
    if "steps" in proposal:
        return f"你教的做法「{proposal['name']}」"
    content = proposal["content"]
    return f"你提出的「{strip_mentions(content[:30])}{'…' if len(content) > 30 else ''}」"


def _serve(store: Store, args: argparse.Namespace) -> int:
    """接收飞书事件：serve-webhook 用标准库 http.server，serve-ws 用长连接。

    webhook 须放在 HTTPS 反向代理之后（飞书回调要求公网 HTTPS），
    本进程只监听本机/内侧端口；长连接由本进程主动连出去，不需要入口。
    两种方式只有收发不同，处理流程相同。白名单群消息追加落盘 inbox.jsonl
    （按 message_id 去重），白名单外忽略。每次回调都按当前档案判定，
    未在职或已停用时不接收任何消息。详见 docs/FEISHU.md。
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    long_connection = args.feishu_action == "serve-ws"
    try:
        adapter = FeishuAdapter.from_env(
            require_verification_token=not long_connection, long_connection=long_connection)
    except FeishuConfigError as exc:
        print(f"飞书未配置：{exc}", file=sys.stderr)
        return 1
    only = _split(args.groups)
    onboarding = store.load_onboarding()
    outside = [g for g in only if g not in onboarding.profile.group_allowlist]
    if outside:
        print(f"--groups 只能缩小档案白名单，以下群不在白名单内：{outside}", file=sys.stderr)
        return 1
    inbox = Inbox(store.dir / "inbox.jsonl")

    def remember(message, taught: list) -> bool:
        """「@机器人 记住……」：记下提议或做法，审批卡片等响应飞书之后再发。"""
        text = name_mentions(question_for(message, bot_id), message)
        person = store.people.find_active(open_id=message.sender_id)
        proposer, kind = person["name"] if person else "", KIND_MEMORY
        try:
            if practice := parse_practice(text):
                kind = KIND_PRACTICE
                proposal = store.practices.add(
                    message, *practice, store.coworker.load().profile, proposer)
            elif request := parse_remember(text):
                proposal = store.proposals.add(message, *request, proposer)
            else:
                return False
        except ValueError as exc:
            taught.append((message.sender_id, None, f"没有记下：{exc}" + ("" if "\n" in str(exc) else "。")))
            return True
        # 重复推送不再发卡片，除非上次在创建审批请求之前就中断了
        if (proposal["status"] == PROPOSAL_PENDING
                and not store.approvals.requested(kind, proposal["id"])):
            taught.append((message.sender_id, proposal, ""))
        return True

    def request_memory_approval(taught: list) -> None:
        for open_id, proposal, text in taught:
            if proposal is not None:
                quoted = _quote(proposal)
                is_practice = "steps" in proposal
                create = (store.approvals.create_practice if is_practice
                          else store.approvals.create_memory)
                try:
                    names = _deliver(store, adapter, create(
                        proposal["id"], proposal["proposer"] or open_id))
                    print(f"[teach] 提议 [{proposal['id']}] 审批卡片已发给 {names}")
                    profile = store.coworker.load().profile
                    if proposal["group_id"] in profile.external_groups:
                        names = "负责人"  # 提出人可能是外部人员，不告诉上级姓名
                    text = f"{quoted}已提交给 {names} 审批，批准后才会{'启用' if is_practice else '记住'}。"
                except (FeishuError, OSError, ValueError, KeyError) as exc:
                    print(f"[teach] 提议 [{proposal['id']}] 审批卡片未发出，排除问题后运行 "
                          f"{'practice' if is_practice else 'memory'} request-approval：{exc}",
                          file=sys.stderr)
                    text = f"{quoted}暂时没能送审，请联系管理员。"
            notify({"name": open_id, "open_id": open_id}, text)

    def ask_to_write(message, taught: list, is_new: bool, queued: list) -> bool:
        """「@机器人 更新「需求表」：……」：排队整理。

        没授权写的，说得明确就私聊告诉提出人要先授权，不读资料也不调用模型；不明确的当普通提问。
        """
        text = name_mentions(question_for(message, bot_id), message)
        name = parse_request(text)
        documents = for_group(store.coworker.load().profile.documents, message.chat_id)
        if name is None or not documents:
            return False
        if name not in [doc.name for doc in writable(documents, message.chat_id)]:
            if not is_explicit(text):
                return False
            if is_new:  # 重复推送不再说一遍
                print(f"[write] {message.message_id} 要写的资料没有授权，不处理")
                taught.append((message.sender_id, None, refusal(name)))
            return True
        person = store.people.find_active(open_id=message.sender_id)
        if drafter.queue.add(message, text, write_to=name,
                             requester_name=person["name"] if person else ""):
            queued.append(message)
            drafter.wake()
        return True

    def about_todo(message, told: list, queued: list) -> bool:
        """「@机器人 建任务：……」排队整理；「任务 3 办完了」这类当场处理，响应飞书后私聊告知。

        群没有授权建任务的，当普通提问。
        """
        if message.chat_id not in store.coworker.load().profile.task_groups:
            return False
        text = name_mentions(question_for(message, bot_id), message)
        person = store.people.find_active(open_id=message.sender_id)
        if command := parse_todo_command(text):
            try:
                supervisor = person is not None and store.approvals.supervisor()["id"] == person["id"]
            except ValueError:
                supervisor = False
            told.append((message.sender_id, None, tasking.command(
                *command, message.chat_id, message.sender_id, supervisor,
                via="feishu_message", auth=VERIFIED, actor_id=person["id"] if person else "")))
            return True
        if not parse_create(text):
            return False
        if drafter.queue.add(message, text, todo=True, requester_name=person["name"] if person else ""):
            queued.append(message)
            drafter.wake()
        return True

    def about_meeting(message, queued: list) -> bool:
        """「@机器人 约会议：……」「会议 3 取消」这类：排队处理，结果私聊告知。群没有授权的，当普通提问。"""
        if message.chat_id not in store.coworker.load().profile.meeting_groups:
            return False
        text = name_mentions(question_for(message, bot_id), message)
        if parse_meeting_request(text) is None:
            return False
        person = store.people.find_active(open_id=message.sender_id)
        if drafter.queue.add(message, text, meeting=True, requester_name=person["name"] if person else ""):
            queued.append(message)
            drafter.wake()
        return True

    def about_search(message, queued: list) -> bool:
        """「@机器人 上网查：……」：排队搜索，照常建草稿。群没有授权的，当普通提问，不会上网。"""
        text = question_for(message, bot_id)
        if (message.chat_id not in store.coworker.load().profile.search_groups
                or parse_search_request(text) is None):
            return False
        if drafter.queue.add(message, text, search=True):
            queued.append(message)
            drafter.wake()
        return True

    def about_minutes(message, queued: list) -> bool:
        """「@机器人 妙记链接 ……」，或回复带链接的消息说「整理一下」：排队读妙记，照常建草稿。群没有授权的，当普通提问，不会去读。"""
        text = question_for(message, bot_id)
        if not text or message.chat_id not in store.coworker.load().profile.minutes_groups:
            return False
        if not has_minutes_link(text):  # 链接发在前一条、再回复它来提的
            replied = next((r["text"] for r in inbox.recent(message.chat_id, 1, REPLY_LOOKBACK_SECONDS, wanted=lambda r:
                            r.get("message_id") == message.reply_to)), "") if message.reply_to else ""
            links = minutes_links_for(text, replied)
            if not links:
                return False
            text = f"{text} {links}"
        if drafter.queue.add(message, text, minutes=True):
            queued.append(message)
            drafter.wake()
        return True

    def about_making(message, queued: list) -> bool:
        """「@机器人 做 PPT：……」「做信息图：……」：排队处理，结果私聊告知。群没有授权的，当普通提问。"""
        text = name_mentions(question_for(message, bot_id), message)
        if (message.chat_id not in store.coworker.load().profile.make_groups
                or parse_making_request(text) is None):
            return False
        person = store.people.find_active(open_id=message.sender_id)
        if drafter.queue.add(message, text, work=True, requester_name=person["name"] if person else ""):
            queued.append(message)
            drafter.wake()
        return True

    def about_timer(message, told: list, queued: list) -> bool:
        """「@机器人 明天早上 9 点提醒大家……」排队整理；「取消定时 3」「定时列表」当场处理，响应飞书后私聊告知。

        没开 --schedule，或群不能设的，当普通提问。
        """
        if not args.schedule or not authorize_scheduling(store.coworker.load(), message.chat_id).allowed:
            return False
        text = name_mentions(question_for(message, bot_id), message)
        person = store.people.find_active(open_id=message.sender_id)
        if command := parse_timer_command(text):
            try:
                supervisor = person is not None and store.approvals.supervisor()["id"] == person["id"]
            except ValueError:
                supervisor = False
            told.append((message.sender_id, None, scheduling.command(
                *command, message.chat_id, message.sender_id, supervisor,
                via="feishu_message", auth=VERIFIED, actor_id=person["id"] if person else "")))
            return True
        if not parse_timer_request(text):
            return False
        if drafter.queue.add(message, text, timer=True, requester_name=person["name"] if person else ""):
            queued.append(message)
            drafter.wake()
        return True

    def about_approval(message, queued: list) -> bool:
        """「@机器人 我的审批」「提交审批「请假」：……」这类：排队处理，结果私聊告知。群没有授权的，当普通提问。"""
        types = types_for(store.coworker.load().profile.approval_types, message.chat_id)
        text = name_mentions(question_for(message, bot_id), message)
        if not types or parse_filing_request(text, [t.name for t in types]) is None:
            return False
        person = store.people.find_active(open_id=message.sender_id)
        if drafter.queue.add(message, text, filing=True, requester_name=person["name"] if person else ""):
            queued.append(message)
            drafter.wake()
        return True

    def acknowledge(message) -> None:
        """给排上队的提问加一个表情：马上处理，还是前面有人。加不上不影响回答。"""
        nonlocal reaction_error
        if message.chat_type == "group" and not can_respond(store.coworker.load(), message.chat_id):
            return
        waits = drafter.queue.must_wait(message.message_id, drafter.parallel)
        try:
            adapter.react(message.message_id, QUEUED_EMOJI if waits else WORKING_EMOJI)
            reaction_error = ""
        except (FeishuError, OSError, ValueError) as exc:
            if str(exc) != reaction_error:  # 没开权限时每条都会失败，同样的错只打印一次
                print(f"[auto] 没能给提问加表情：{exc}", file=sys.stderr)
            reaction_error = str(exc)

    def sink(message, taught: list, queued: list) -> None:
        if is_new := inbox.append(message):
            # 不打印正文：服务输出会进系统日志，不受数据目录权限保护
            print(f"[inbox] {message.chat_id} {message.message_id} {message.message_type}")
        if args.teach and remember(message, taught):
            return
        # 不看上面是否重复：落盘后、排队前中断时，靠平台重推补上任务
        if args.auto_draft and (question := question_for(message, bot_id)):
            if (not mail_in_group(message, taught, is_new) and not about_todo(message, taught, queued) and not about_meeting(message, queued)
                    and not about_search(message, queued) and not about_approval(message, queued)
                    and not ask_to_write(message, taught, is_new, queued) and not about_making(message, queued)
                    and not about_minutes(message, queued) and not about_timer(message, taught, queued)
                    and drafter.queue.add(message, question, files_from=files_from(message))):
                queued.append(message)
                drafter.wake()

    def files_from(message) -> list[str]:
        """这次提问要读哪些消息里的文件和图片：所回复的那条，以及带图的富文本提问本身。"""
        if message.chat_id not in store.coworker.load().profile.file_groups:
            return []
        own = [message.message_id] if message.message_type == "post" else []
        return [*([message.reply_to] if message.reply_to else []), *own]

    def is_command(message) -> bool:
        """群里对它下的指令：记住、教做法、写资料、建任务和任务指令、会议和审批的各种要求、做 PPT 和图片、设定时消息。这些另有审批或记录，自动了解团队时不整理。"""
        text = question_for(message, bot_id)
        if args.teach and parse_remember(text) is not None:  # 教做法也以「记住」开头
            return True
        profile = store.coworker.load().profile
        if message.chat_id in profile.task_groups and (parse_create(text) or parse_todo_command(text)):
            return True
        if message.chat_id in profile.meeting_groups and parse_meeting_request(text):
            return True
        if message.chat_id in profile.search_groups and parse_search_request(text):
            return True
        if message.chat_id in profile.make_groups and parse_making_request(text):
            return True
        if (args.schedule and authorize_scheduling(store.coworker.load(), message.chat_id).allowed
                and (parse_timer_command(text) or parse_timer_request(text))):
            return True
        types = types_for(profile.approval_types, message.chat_id)
        if types and parse_filing_request(text, [t.name for t in types]):
            return True
        return parse_request(text) is not None and bool(for_group(profile.documents, message.chat_id))

    def requirements_command(message, asked: list) -> bool:
        """直属上级私聊查看或修改工作要求；改动先记为待确认，响应飞书之后再发卡片。

        不认识的人不回应；名册里的其他人只告知不能改，不透露内容。
        """
        command = parse_command(message.text)
        person = store.people.find_active(open_id=message.sender_id)
        if command is None or person is None:
            return False
        try:
            allowed = store.approvals.supervisor()["id"] == person["id"]
        except ValueError:
            allowed = False
        action, content = command
        if not allowed:
            asked.append((person, "工作要求只能由直属上级查看和修改。"))
        elif action == SHOW:
            asked.append((person, "现在的工作要求：\n" + (store.requirements.text() or "（无）")
                          + "\n\n要修改请发「工作要求：」加上新的全文，会整份替换；"
                          "要清空请发「清空工作要求」。"))
        elif action != CLEAR and not content:
            asked.append((person, "没有写内容。要清空请发「清空工作要求」。"))
        else:
            try:
                version = store.requirements.propose(
                    content, person["name"], message.message_id,
                    via="feishu_message", auth=VERIFIED, actor_id=person["id"],
                )
            except ValueError as exc:
                asked.append((person, f"没有修改：{exc}。"))
                return True
            # 重复推送不再发卡片，除非上次在创建确认请求之前就中断了
            if (version["status"] == REQUIREMENTS_PENDING
                    and not store.approvals.requested(KIND_REQUIREMENTS, version["id"])):
                asked.append((person, ""))
        return True

    def exempt_command(message, asked: list) -> bool:
        """直属上级私聊「免审」「关闭免审」「恢复免审」：当场生效，响应飞书之后再答复。其他人当普通私聊。"""
        command = parse_exempt_command(message.text)
        person = store.people.find_active(open_id=message.sender_id)
        if command is None or person is None:
            return False
        try:
            if store.approvals.supervisor()["id"] != person["id"]:
                return False
        except ValueError:
            return False
        asked.append((person, exempter.command(
            *command, person["name"], via="feishu_message", auth=VERIFIED, actor_id=person["id"])))
        return True

    def login_command(message, logins: list) -> bool:
        """直属上级私聊「后台登录」：生成登录码，响应飞书之后再发。其他人不回应。"""
        if not is_login_command(message.text):
            return False
        person = store.people.find_active(open_id=message.sender_id)
        allowed = supervisor_for_login(store.coworker, store.approvals)
        if person is None or allowed is None or allowed["id"] != person["id"]:
            return False
        code = store.login_codes.issue(
            person["name"], person["id"], message.message_id, via="feishu_message", auth=VERIFIED)
        if code:  # 重复推送不再发
            logins.append((person, code))
        return True

    def send_login_codes(logins: list) -> None:
        for person, code in logins:
            notify(person, f"后台登录码：{code}\n5 分钟内有效，只能用一次。请在后台登录页粘贴，不要转发给别人。")
        if logins:  # 先发码，查群名可能较慢
            _save_chat_names(store, adapter)

    def ask_privately(message, asked: list, queued: list) -> bool:
        """档案点名的人私聊提问，排队回答。其他人不回应，也不留记录。"""
        question = private_question(message) if private is not None else ""
        person = private.asker(message.sender_id) if question else None
        if person is None:
            return False
        rest = parse_new_chat(question)
        if rest is not None:  # 「新对话」当场生效；后面接着写了问题的照常回答
            if store.chat_starts.add(message):
                print(f"[private] {message.message_id} 开始新对话")
                asked.append((person, NEW_CHAT_NOTE))
            if not rest:
                return True
            question = rest
        if drafter.queue.add(message, question, person["id"]):
            print(f"[private] 收到私聊提问 {message.message_id}")
            queued.append(message)
            drafter.wake()
        return True

    def ask_mail(message, queued: list) -> bool:
        """档案点名的人私聊查邮件、拟回信，排队办理。其他人当普通私聊。"""
        if drafter is None or not args.auto_draft or only or mailing.asker(message.sender_id) is None:
            return False
        text = private_question(message)
        if parse_mail_request(text) is None:
            return False
        if drafter.queue.add(message, text, mail=True):
            print(f"[mail] 收到邮件要求 {message.message_id}")
            queued.append(message)
            drafter.wake()
        return True

    def mail_in_group(message, told: list, is_new: bool) -> bool:
        """在群里 @ 它查邮件：邮件不带到群里，私聊请本人改在私聊里说。"""
        if parse_mail_request(question_for(message, bot_id)) is None or mailing.asker(message.sender_id) is None:
            return False
        if is_new:
            told.append((message.sender_id, None, "邮件只在私聊里办，不带到群里。请在这里直接回我刚才那句话。"))
        return True

    def answer_requirements(asked: list) -> None:
        for person, text in asked:
            if not text:
                try:
                    _deliver(store, adapter, store.approvals.create_requirements(person["name"]))
                    continue
                except (FeishuError, OSError, ValueError) as exc:
                    print(f"[requirements] 确认卡片未发出，排除问题后运行 "
                          f"requirements request-approval：{exc}", file=sys.stderr)
                    text = "工作要求还没有修改：确认卡片没能发出，请联系管理员。"
            notify(person, text)

    def on_ignored(message) -> None:
        print(f"[ignored] {message.chat_id}（不在白名单或同事未在职，未落盘）")

    def send_check_codes(pending) -> None:
        """回核对码。固定的系统文案，不含 AI 内容，因此不走草稿门。"""
        for open_id, check in pending:
            try:
                adapter.send_private_text(
                    open_id, f"已收到绑定请求。请把核对码 {check} 当面告诉管理员，确认后生效。"
                )
            except (FeishuError, OSError, ValueError) as exc:
                print(f"[people] 核对码发送失败，请重新 invite：{exc}", file=sys.stderr)

    def notify(person, text: str) -> bool:
        return _notify(adapter, person, text)

    drafter, learner, announcer, private, bot_id, schedules = None, None, None, None, "", []
    reaction_error = ""
    exempter = _exempter(store, adapter, notify)
    # 总是建好：没开自动起草时，之前发出的卡片仍可能被批准
    writing = Writing(
        store.changes, store.coworker, DocumentWriter(adapter), inbox,
        lambda: ModelClient.from_env(store.coworker.load().profile.model_name),
        lambda: UsageLog.from_env(store.dir / "usage.jsonl"),
        lambda change: _deliver(store, adapter, store.approvals.create_change(
            change["id"], change["requester"] or change["requester_open_id"])),
        lambda open_id, text: notify({"name": open_id, "open_id": open_id}, text),
        lambda: bot_id, exempter)
    tasking = _tasking(store, adapter, inbox, notify, lambda: bot_id, only, exempter)
    booking = _booking(store, adapter, inbox, notify, lambda: bot_id, exempter)
    applying = _applying(store, adapter, inbox, notify, lambda: bot_id)
    prechecking = _prechecking(store, adapter, notify)
    making = _making(store, adapter, inbox, notify, lambda: bot_id)
    scheduling = _scheduling(store, adapter, inbox, notify, lambda: bot_id, exempter)
    mailing = _mailing(store, adapter)
    if args.teach:
        try:
            bot_id = adapter.bot_open_id()
        except (FeishuError, OSError) as exc:
            print(f"无法启用群内记忆：{exc}", file=sys.stderr)
            return 1
    if args.auto_draft or args.schedule:
        try:
            if args.auto_draft:
                private = _private_chat(store, adapter, only)
            drafter = _auto_drafter(
                store, adapter, inbox, notify, args.auto_draft, args.schedule, only, private,
                lambda: bot_id, writing, tasking, booking, applying, prechecking, mailing, args.teach, exempter,
                making, scheduling)
            schedules = store.schedules.list()  # 文件损坏时在这里就拒绝启动
            if args.auto_draft:
                bot_id = bot_id or adapter.bot_open_id()
                store.learned.groups()  # 文件损坏时在这里就拒绝启动
                # 一直运行，每次按当前档案判定，授权后不用重启
                learner = Learner(
                    store.learned, store.coworker, store.audit, adapter,
                    lambda: ModelClient.from_env(store.coworker.load().profile.model_name, background=True),
                    UsageLog.from_env(store.dir / "usage.jsonl"),
                    lambda text: _alert(store, notify, text), bot_id, only, drafter.busy,
                    skip=is_command)
                store.notices.pending()  # 文件损坏时在这里就拒绝启动
                announcer = Announcer(
                    store.notices, store.coworker, adapter,
                    lambda: ModelClient.from_env(store.coworker.load().profile.model_name).images,
                    lambda text: _alert(store, notify, text), only)
        except (ValueError, ModelError, FeishuError, OSError) as exc:
            feature = "自动起草" if args.auto_draft else "定时任务"
            print(f"无法启用{feature}：{exc}", file=sys.stderr)
            return 1

    def send_approved(outcome) -> None:
        """卡片批准后发送；失败则草稿保持 sendable 并私聊通知审批人。"""
        draft_id, person = outcome.request["target"], outcome.person
        stopped = ""

        def authorize(draft: dict) -> Decision:
            nonlocal stopped
            decision = _authorize_send(store, tasking, draft, adapter, only)
            if draft.get("todo") and not decision.allowed:
                stopped = f"{draft['todo']['note']}的提醒没有发送：{decision.reason}。"
            return decision

        try:
            send_draft(
                store.drafts, draft_id, adapter,
                authorize=authorize, actor=person["name"], via="feishu_card", auth=VERIFIED,
                actor_id=person["id"], request_id=outcome.request["id"],
            )
            print(f"[approval] 草稿 [{draft_id}] 已批准并发送")
        except (FeishuError, OSError, ValueError, KeyError) as exc:
            print(f"[approval] 草稿 [{draft_id}] 已批准但发送失败：{exc}", file=sys.stderr)
            draft = {} if isinstance(exc, KeyError) else store.drafts.get(draft_id)
            to_asker = not draft or draft.get("answer_to") or draft.get("private_to")
            notify(person, stopped or f"草稿 {draft_id} 已批准，但发送时出错。请先{'问提问人' if to_asker else '到群里确认'}是否已收到，"
                           "没收到再让管理员运行 feishu send-draft 重试。")

    def request_department(outcome) -> None:
        """上级批准后，把卡片发给部门审批人。"""
        try:
            names = _deliver(
                store, adapter, store.approvals.create_onboarding(outcome.person["name"])
            )
            print(f"[approval] 上级已批准入职，部门审批卡片已发给 {names}")
        except (FeishuError, OSError, ValueError) as exc:
            print(f"[approval] 部门审批卡片未发出：{exc}", file=sys.stderr)
            notify(outcome.person, "你的批准已生效，但部门审批卡片没有发出。"
                                   "请让管理员运行 onboard request-approval 重发。")

    def report_taught(outcome) -> None:
        """把审批结果私聊告诉提出人；上级自己提的不用再说。"""
        is_practice = outcome.request["kind"] == KIND_PRACTICE
        proposal = (store.practices if is_practice else store.proposals).get(
            outcome.request["target"])
        open_id = proposal["proposer_open_id"]
        print(f"[teach] 提议 [{proposal['id']}] {proposal['status']}")
        if open_id != outcome.person["open_id"]:
            if is_practice:
                result = "已获批准，已启用。" if outcome.approved else "没有获批，不会启用。"
            else:
                result = "已获批准，已记入团队记忆。" if outcome.approved else "没有获批，不会记住。"
            notify({"name": open_id, "open_id": open_id}, _quote(proposal) + result)

    def after_decision(outcome) -> None:
        kind = outcome.request["kind"]
        if kind in (KIND_MEMORY, KIND_PRACTICE):
            report_taught(outcome)
            return
        if kind == KIND_CHANGE:
            change_id, open_id = outcome.request["target"], outcome.person["open_id"]
            if outcome.approved:
                writing.finish_approved(change_id, open_id)
            else:
                writing.report_rejected(change_id, open_id)
            return
        if kind == KIND_TODO:
            todo_id, open_id = outcome.request["target"], outcome.person["open_id"]
            if outcome.approved:
                tasking.finish_approved(todo_id, open_id)
            else:
                tasking.report_rejected(todo_id, open_id)
            return
        if kind == KIND_MEETING:
            item_id, open_id = outcome.request["target"], outcome.person["open_id"]
            if outcome.approved:
                booking.finish_approved(item_id, open_id)
            else:
                booking.report_rejected(item_id, open_id)
            return
        if kind == KIND_TIMER:
            scheduling.report_decided(outcome.request["target"], outcome.person["open_id"])
            return
        if kind == KIND_WORK:
            item_id, open_id = outcome.request["target"], outcome.person["open_id"]
            if outcome.approved:
                making.finish_approved(item_id, open_id)
            else:
                making.report_rejected(item_id, open_id)
            return
        if kind == KIND_FILING:
            if outcome.approved:
                applying.finish_approved(outcome.request["target"])
            else:
                print(f"[filing] 审批单 [{outcome.request['target']}] 申请人没有提交")
            return
        if kind == KIND_PRECHECK:
            prechecking.save(outcome.request["target"])
            return
        if kind == KIND_IMPORT:
            print(f"[import] 导入 [{outcome.request['target']}] {'已写入' if outcome.approved else '未获批准'}")
            return
        if kind == KIND_REQUIREMENTS:
            print(f"[requirements] 新的工作要求{'已生效' if outcome.approved else '未获批准'}")
            return
        if not outcome.approved:
            print(f"[approval] {kind} 被 {outcome.person['name']} 拒绝")
        elif kind == KIND_DRAFT:
            send_approved(outcome)
        elif kind == KIND_SUPERVISOR:
            request_department(outcome)
        else:
            print("[approval] 入职审批全部通过，同事已在职")

    def process(payload) -> tuple:
        """处理一个已通过来源校验的事件，返回（状态, 响应体, 响应之后要做的事）。"""
        pending, taught, asked, queued, recalled, logins = [], [], [], [], [], []

        def on_recall(message_id: str, chat_id: str) -> None:
            if drafter is not None:  # 先做上记号，正在起草的才不会漏掉
                drafter.queue.recall(message_id, chat_id)
            recalled.append(message_id)

        def on_private(message) -> bool:
            if requirements_command(message, asked) or exempt_command(message, asked) or login_command(message, logins):
                return True
            check = store.people.bind(message.text, message.sender_id)
            if check is None:
                return ask_mail(message, queued) or ask_privately(message, asked, queued)
            pending.append((message.sender_id, check))
            print("[people] 收到一个绑定请求，待核对（people list）")
            return True

        decided = []

        def on_card(action) -> dict:
            outcome = store.approvals.decide(
                str(action.value.get("request_id", "")),
                str(action.value.get("decision", "")),
                action.open_id, action.event_id,
            )
            if not outcome.decided:
                return toast_response(outcome.message)
            decided.append(outcome)
            if outcome.request["kind"] == KIND_PRECHECK:  # 意见只在这张卡片上，不能换掉
                return done_response("正在登记，结果会私聊告诉你")
            note = {
                (KIND_DRAFT, True): "发送失败时会另行通知。",
                (KIND_DRAFT, False): "这条草稿不会发送。",
                (KIND_MEMORY, True): "已记入团队记忆。",
                (KIND_MEMORY, False): "不会记入团队记忆。",
                (KIND_PRACTICE, True): "这套做法已启用。",
                (KIND_PRACTICE, False): "这套做法不会启用，原有的版本不受影响。",
                (KIND_CHANGE, True): "正在写入，结果会私聊告诉你。",
                (KIND_CHANGE, False): "不会写入。",
                (KIND_TODO, True): "正在建任务，结果会私聊告诉你。",
                (KIND_TODO, False): "不会建任务。",
                (KIND_MEETING, True): "正在办，结果会私聊告诉你。",
                (KIND_MEETING, False): "不会办。",
                (KIND_TIMER, True): "已设上。",
                (KIND_TIMER, False): "不会设。",
                (KIND_WORK, True): "正在发到群里，发送失败时会另行通知。",
                (KIND_WORK, False): "不会发到群里，内容也不再保留。",
                (KIND_FILING, True): "正在提交，结果会私聊告诉你。",
                (KIND_FILING, False): "没有提交，内容也不再保留。",
                (KIND_IMPORT, True): "已写入，从下一次起草开始使用。",
                (KIND_IMPORT, False): "都不会导入。",
                (KIND_REQUIREMENTS, True): "已生效，从下一次起草开始使用。",
                (KIND_REQUIREMENTS, False): "没有修改，仍按原来的工作要求。",
                (KIND_SUPERVISOR, True): "接下来由部门审批人审批。",
                (KIND_DEPARTMENT, True): "入职审批全部通过。",
            }.get((outcome.request["kind"], outcome.approved), "同事退回 draft，修改后可重新提交。")
            return decision_response(
                f"{outcome.message}（{outcome.person['name']}）",
                [*outcome.lines, note], outcome.approved,
            )

        def on_approval(task) -> None:
            """审批单到了某人手里：登记过清单的排队预审。没开自动起草的不处理。"""
            if drafter is None or not args.auto_draft or only or not prechecking.wants(task):
                return
            if drafter.queue.add_precheck(task):
                print(f"[precheck] 审批任务 {task.task_id} 已排队预审")
                drafter.wake()

        status, body = process_webhook(
            payload, adapter, store.readable_groups(only),
            lambda message: sink(message, taught, queued), on_ignored,
            on_private, on_card, on_recall, on_approval,
        )

        def after() -> None:
            for message in queued:
                acknowledge(message)
            for message_id in recalled:
                _withdraw_recalled(store, message_id)
            send_check_codes(pending)
            request_memory_approval(taught)
            answer_requirements(asked)
            send_login_codes(logins)
            for outcome in decided:
                after_decision(outcome)

        return status, body, after

    class Handler(BaseHTTPRequestHandler):
        timeout = WEBHOOK_IDLE_SECONDS

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 1024 * 1024:
                self._reply(413, {"error": "bad content length"})
                return
            try:
                payload = adapter.decode_callback(self.rfile.read(length), self.headers)
            except FeishuVerificationError as exc:
                # 原因只写本地日志；对外统一 403，不透露是哪一步没过
                print(f"[rejected] {exc}", file=sys.stderr)
                self._reply(403, {"error": "verification failed"})
                return
            except (ValueError, RecursionError):  # 后者是嵌套过深的 JSON
                self._reply(400, {"error": "invalid json"})
                return
            status, body, after = process(payload)
            try:
                self._reply(status, body)  # 飞书要求 3 秒内响应，先响应再发消息
            finally:  # 裁决已落盘，对方提前断开也要照常发送
                after()

        def _reply(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):  # 不打访问日志，避免刷屏
            pass

    groups = len(store.readable_groups(only))
    if long_connection:
        try:
            server = LongConnection(
                os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"], process)
        except LongConnectionError as exc:
            print(f"无法使用长连接：{exc}", file=sys.stderr)
            return 1
        print(f"正在用长连接连接飞书（可接收群 {groups} 个；不需要公网入口）")
        if uses_proxy():
            print("注意：本机配置了 HTTPS 代理，但飞书 SDK 建立长连接时不走代理；"
                  "连不上时请让防火墙放行直连，见 docs/FEISHU.md")
    else:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
        print(f"飞书 webhook 监听 http://{args.host}:{args.port} "
              f"（可接收群 {groups} 个；公网须经 HTTPS 反代暴露）")
        if adapter.encrypted:
            print("加密回调已启用：校验签名，拒绝明文请求")
        else:
            print("注意：回调未加密，只靠 Verification Token 校验来源；"
                  "正式使用前请配置 FEISHU_ENCRYPT_KEY，见 docs/FEISHU.md")
    if onboarding.auth_mode == AUTH_LOCAL:
        print("注意：认证模式 local，操作人身份自报、未认证；正式使用请先 auth set feishu")
    if not onboarding.is_active:
        print(f"注意：同事当前状态 {onboarding.status}，入职审批通过前不接收群消息")
    if args.teach:
        print("群内记忆已启用：群成员 @ 机器人说「记住……」，直属上级批准后写入团队记忆")
    if store.requirements.text():
        print("起草时使用直属上级的工作要求（requirements show 查看；有外部人员的群不使用）")
    if args.teach or drafter is not None:
        try:
            store.approvals.supervisor()
        except ValueError as exc:
            print(f"注意：现在联系不上直属上级，送审和提醒可能发不出去：{exc}")
    profile = onboarding.profile
    if args.auto_draft:
        print(f"自动起草已启用：群 {'、'.join(profile.model_groups)} 里 @ 机器人的问题"
              f"会发给 {profile.model_host}（{profile.model_name}）")
        print(f"直接回复的群：{'、'.join(profile.auto_reply_groups) or '（无）'}；"
              "其余群的回复逐条送审，批准后才发出")
        if profile.private_chat_users:
            print(f"可以私聊提问的人：{'、'.join(profile.private_chat_users)}"
                  "（直接回复，只用提问人也在的内部群的内容）")
    if args.auto_draft and profile.confirm_topics:
        print(f"要先确认的话题：{describe_topics(profile.confirm_topics)}（直接回复和私聊提问里涉及的先送确认人；靠模型判断，会漏）")
    if args.auto_draft and profile.auto_learn:
        print("自动了解团队已启用：每小时读取所在的内部群（learned list 查看整理出的内容）")
    if args.auto_draft and profile.documents:
        print(f"回答提问时可以读取 {len(profile.documents)} 份登记的资料（document list 查看）")
    if args.auto_draft and (names := [d.name for d in profile.documents if d.write_groups]):
        print(f"可以提出写入的资料：{'、'.join(names)}（每次由直属上级批准后才写）")
    if args.auto_draft and profile.task_groups:
        print(f"可以提出建任务的群：{'、'.join(profile.task_groups)}（免审的除外，每个任务、每条提醒都要批准）")
    if args.auto_draft and profile.meeting_groups:
        print(f"可以查忙闲、提出约会议的群：{'、'.join(profile.meeting_groups)}（免审的除外，约会议、改期、取消都要批准）")
    if args.auto_draft and profile.search_groups:
        print(f"可以上网搜索的群：{'、'.join(profile.search_groups)}（「上网查：」后面的原文发给 {profile.search_host}）")
        if not os.environ.get(SEARCH_KEY_ENV):
            print(f"注意：没有设环境变量 {SEARCH_KEY_ENV}，上网搜索用不了")
    if args.auto_draft and profile.minutes_groups:
        print(f"可以整理会议纪要的群：{'、'.join(profile.minutes_groups)}（只读所有者发来的妙记，回复都要批准）")
    if args.auto_draft and profile.make_groups:
        lacks = image_missing()
        print(f"可以做 PPT 和信息图的群：{'、'.join(profile.make_groups)}（每一份由直属上级看过批准后才发到群里）"
              + (f"；现在画不了信息图，须{lacks}" if lacks else ""))
    if profile.exemptions:
        paused = [g for g in store.exemptions.paused() if g in profile.exemptions]  # 文件损坏时在这里就停下
        print(f"免逐条审批的群：{_describe_exemptions(profile)}"
              + (f"；直属上级已暂停：{'、'.join(paused)}" if paused else ""))
    if args.auto_draft and (usable := [t for t in profile.approval_types if t.groups]):
        print(f"可以查进度、代拟的飞书审批：{'；'.join(map(_describe_type, usable))}（申请人本人确认后才提交）")
    if args.auto_draft and (checked := [t.name for t in profile.approval_types if t.checks]):
        print(f"会预审的飞书审批：{'、'.join(checked)}（内容发给 {profile.model_host}，意见只私聊给审批人）"
              + ("；注意：用了 --groups 缩小范围，这次不预审" if only else ""))
    if args.auto_draft and profile.mailboxes:
        print(f"可以读的邮箱：{describe_mailboxes(profile.mailboxes)}（只在私聊里办，只读不发信）"
              + ("；注意：用了 --groups 缩小范围，这次不处理" if only else ""))
    if args.auto_draft and profile.file_groups:
        sees = ModelClient.from_env(profile.model_name).images
        print(f"可以读文件和图片的群：{'、'.join(profile.file_groups)}（只读提问所指的；"
              f"PDF {'能读' if pdf_available() else '不能读，须安装 requirements-files.txt'}；"
              f"图片{'能看' if sees else f'不看，模型支持的话设 {IMAGES_ENV}=on'}）")
    if profile.memory_circles:
        print(f"互通团队记忆的群：{_describe_circles(profile)}（其余群的记忆只在来源群使用）")
    if profile.external_groups:
        print(f"有外部人员的群：{'、'.join(profile.external_groups)}（只使用该群自己的记忆）")
    if args.schedule:
        print(f"定时任务已启用：到点时把所在群的近期消息发给 {profile.model_host}"
              f"（{profile.model_name}）起草，批准后才发到群里（免审的群除外）")
        if args.auto_draft:
            print("群成员可以 @ 它设定时消息（敏感群和外部群除外），每条由直属上级批准后才设上（开了定时消息免审的群，符合条件的直接设上）")
        for task in schedules:
            _print_schedule(task)
            if only and task["group_id"] not in only:
                print("  注意：该群不在 --groups 里，这个任务不会运行")
        if not schedules:
            print("（还没有定时任务，用 schedule add 添加，不用重启）")
    writing.recover(lambda text: _alert(store, notify, text))
    tasking.recover()
    booking.recover()
    applying.recover()
    making.recover()
    store.prechecks.recover()
    if drafter is not None:
        print(f"告诉模型的时间按本机时区：现在是 {format_time(time.time())}，"
              "不对请设置环境变量 TZ 后重启")
        drafter.start()
    if learner is not None:
        learner.start()
    if announcer is not None:
        announcer.start()
    if args.auto_draft:
        tasking.start()  # 一直运行，每次按当前档案判定，授权后不用重启
    try:
        server.run() if long_connection else server.serve_forever()
    except KeyboardInterrupt:
        pass
    except LongConnectionError as exc:
        print(f"[ws] {exc}", file=sys.stderr)
        return 1
    finally:
        if args.auto_draft:
            tasking.stop()
        if announcer is not None:
            announcer.stop()
        if learner is not None:
            learner.stop()
        if drafter is not None:
            drafter.stop()
    return 0


def _positive(text: str) -> int:
    if not (text.isascii() and text.isdigit() and 1 <= int(text) <= 3660):
        raise argparse.ArgumentTypeError("须是 1 到 3660 的整数")
    return int(text)


def _add_exempt(parser: argparse.ArgumentParser, extra: str = "") -> None:
    parser.add_argument("--exempt", action="append", nargs=2, metavar=("群ID", "种类"),
                        help="这个群的这些操作不再逐条审批，种类用逗号分隔，可以写："
                             + "、".join(EXEMPT_NAMES[kind] for kind in EXEMPT_KINDS)
                             + "，或「全部」；功能本身须另外授权，不能是敏感群或外部群；有每日上限，见 docs/MODEL-DESIGN.md；"
                               "可写多次" + extra)


def _add_topics(parser: argparse.ArgumentParser, extra: str = "") -> None:
    parser.add_argument("--confirm-topic", action="append", nargs=3, metavar=("名称", "包括什么", "确认人"),
                        help="登记一个要先确认的话题：名称、包括什么、确认人姓名（启用飞书认证时须已绑定）。直接回复的群和私聊提问里，"
                             "涉及它的回答先私聊发给确认人，批准才发；靠模型判断，会漏，不是权限隔离；可写多次" + extra)
    parser.add_argument("--topic-keywords", action="append", nargs=2, metavar=("名称", "关键词"),
                        help="问题或回答里出现这些词就要确认，不靠模型，适合项目代号；逗号分隔，每个至少两个字，"
                             "整份替换，填空字符串则清空；可写多次")


def _add_limits(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--document-askers", action="append", nargs=2, metavar=("名称", "姓名"),
                        help="这份资料只有这些人能问，姓名用逗号分隔，须已绑定飞书账号；整份替换，"
                             "填空字符串则取消限定；答案私聊发给提问人；可写多次")
    parser.add_argument("--document-own-rows", action="append", nargs=2, metavar=("名称", "人员列"),
                        help="多维表格只给提问人本人的行：写明表里的人员列，如「负责人」；"
                             "填空字符串则取消；可写多次")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="open-ai-coworker", description="开源 AI 同事")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="数据目录（默认 ./.coworker）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="建 AI 同事档案")
    p_init.add_argument("--name", required=True)
    p_init.add_argument("--department", required=True)
    p_init.add_argument("--supervisor", required=True, help="直属上级")
    p_init.add_argument("--collaborators", default="", help="可协作同事，逗号分隔")
    p_init.add_argument("--scopes", default="read:group,draft:reply", help="能力范围，逗号分隔")
    p_init.add_argument("--groups", default="", help="群白名单 ID，逗号分隔")
    p_init.add_argument("--sensitive-groups", default="", help="敏感群 ID，逗号分隔（须在白名单内）")
    p_init.add_argument("--external-groups", default="",
                        help="有外部人员的群 ID，逗号分隔（须在白名单内）；只使用该群自己的记忆")
    p_init.add_argument("--department-approver", default="", help="部门审批人")
    p_init.add_argument("--draft-approvers", default="",
                        help="除直属上级外可批准草稿的人，逗号分隔（仅卡片审批）")
    p_init.add_argument("--allow-same-approver", action="store_true",
                        help="允许直属上级与部门审批人是同一人（记审计）")
    p_init.add_argument("--model-host", default="", help="允许调用的模型服务主机名")
    p_init.add_argument("--model-name", default="", help="允许调用的模型名")
    p_init.add_argument("--model-groups", default="",
                        help="允许把消息发给模型的群 ID，逗号分隔（须在白名单内）")
    p_init.add_argument("--allow-sensitive-model", action="store_true",
                        help="允许 --model-groups 包含敏感群")
    p_init.add_argument("--patrol-groups", default="",
                        help="允许巡检的群 ID，逗号分隔（须在 --model-groups 内，不能是外部群）")
    p_init.add_argument("--auto-reply-groups", default="",
                        help="被 @ 提问时直接回复、不逐条审批的群 ID，逗号分隔"
                             "（须在 --model-groups 内，不能是敏感群或外部群）")
    p_init.add_argument("--auto-learn", action="store_true",
                        help="自动读取所在的内部群来了解团队，包括以后被拉进的新群")
    p_init.add_argument("--private-chat", default="",
                        help="可以私聊提问的人的姓名，逗号分隔；直接回复，不逐条审批")
    p_init.add_argument("--document", action="append", nargs=3, metavar=("名称", "链接", "群ID"),
                        help="登记一份可以读的云文档或多维表格，群 ID 可用逗号分隔"
                             "（须在 --model-groups 内，不能是外部群）；可写多次")
    p_init.add_argument("--allow-write", action="append", nargs=2, metavar=("名称", "群ID"),
                        help="允许在这些群里提出写这份资料，每次仍由直属上级批准"
                             "（须已用 --document 登记，不能是敏感群）；可写多次")
    _add_limits(p_init)
    _add_exempt(p_init)
    _add_topics(p_init)
    p_init.add_argument("--task-groups", default="",
                        help="可以提出建飞书任务的群 ID，逗号分隔；每个任务、每条提醒仍逐条批准"
                             "（须在 --model-groups 内，不能是敏感群或外部群）")
    p_init.add_argument("--meeting-groups", default="",
                        help="可以查群成员忙闲、提出约会议的群 ID，逗号分隔；约会议、改期、取消仍逐条批准"
                             "（须在 --model-groups 内，不能是敏感群；有外部人员的群可以，但外部人员不能提出）")
    p_init.add_argument("--approval", action="append", nargs=3, metavar=("名称", "编码", "群ID"),
                        help="登记一种可以查进度、代拟的飞书审批，群 ID 可用逗号分隔；只做预审的群 ID 写空字符串"
                             "（群须在 --model-groups 内，不能是敏感群或外部群）；可写多次")
    p_init.add_argument("--precheck", action="append", nargs=2, metavar=("名称", "清单文件"),
                        help="这种审批到了审批人手里时，按清单预审并私聊给审批人；文件里一行一项，最多 10 项；"
                             "审批单内容和附件会发给模型；可写多次")
    p_init.add_argument("--precheck-nodes", action="append", nargs=2, metavar=("名称", "节点"),
                        help="只预审这些审批节点，逗号分隔；不写则每个节点都预审")
    p_init.add_argument("--precheck-table", action="append", nargs=2, metavar=("名称", "表格链接"),
                        help="审批人点按钮后，把预审结论登记到这张多维表格")
    p_init.add_argument("--mailbox", action="append", nargs=3, metavar=("名称", "邮箱地址", "姓名"),
                        help="登记一个可以读的邮箱：名称、邮箱地址、能私聊问它的人的姓名（逗号分隔）；建议用公共邮箱；"
                             "邮件内容会发给模型；只读，不能发信；可写多次")
    p_init.add_argument("--file-groups", default="",
                        help="被 @ 提问时可以读文件和图片并发给模型的群 ID，逗号分隔"
                             "（须在 --model-groups 内，不能是外部群）")
    p_init.add_argument("--make-groups", default="",
                        help="可以请它做 PPT 和信息图的群 ID，逗号分隔；每一份由直属上级看过批准后才发到群里"
                             "（须在 --model-groups 内，不能是敏感群或外部群）")
    p_init.add_argument("--search-groups", default="",
                        help="可以说「上网查：……」请它上网搜索的群 ID，逗号分隔；搜索词会发给外部搜索服务博查"
                             "（须在 --model-groups 内，不能是敏感群或外部群）")
    p_init.add_argument("--minutes-groups", default="",
                        help="妙记的所有者可以附上链接、请它整理结论和待办的群 ID，逗号分隔；文字记录会发给模型"
                             "（须在 --model-groups 内，不能是敏感群或外部群）")
    p_init.add_argument("--share-memory", action="append", metavar="群ID,群ID",
                        help="互通团队记忆的一组群 ID，逗号分隔，至少两个；同组的群里都能用到彼此的记忆，不同组之间不传递"
                             "（须在 --model-groups 内，不能是敏感群或外部群）；可写多次")
    p_init.add_argument("--actor", default="admin", help="操作人")
    p_init.add_argument("--force", action="store_true", help="覆盖已有档案")
    p_init.set_defaults(func=cmd_init)

    p_onboard = sub.add_parser("onboard", help="入职审批")
    p_onboard.add_argument(
        "onboard_action",
        choices=["submit", "approve-supervisor", "approve-department", "suspend", "reinstate",
                 "request-approval"],
        help="request-approval 重发当前环节的审批卡片（飞书认证模式）",
    )
    p_onboard.add_argument("--actor", required=True, help="操作人（上级审批须为直属上级本人）")
    p_onboard.set_defaults(func=cmd_onboard)

    p_handover = sub.add_parser(
        "handover", help="交接：换直属上级、部门、审批人，或改直接回复的群、自动了解团队、可私聊提问的人、可以读的资料、可以建任务、读文件、约会议、上网搜索和整理会议纪要的群、互通记忆的群、可以用的飞书审批、可以读的邮箱、免逐条审批的群、要先确认的话题，其余保留，并重新提交入职审批")
    p_handover.add_argument("--supervisor", default=None, help="新的直属上级")
    p_handover.add_argument("--department", default=None, help="新的部门")
    p_handover.add_argument("--department-approver", default=None,
                            help="部门审批人；原来写明过的，换部门时必填")
    p_handover.add_argument("--draft-approvers", default=None,
                            help="除直属上级外可批准草稿的人，逗号分隔；不填则沿用，但去掉原上级")
    p_handover.add_argument("--allow-same-approver", action="store_true",
                            help="允许直属上级与部门审批人是同一人；以前放开过也须重新写明")
    p_handover.add_argument("--auto-reply-groups", default=None,
                            help="被 @ 提问时直接回复、不逐条审批的群 ID，逗号分隔，整份替换；"
                                 "填空字符串则全部改回逐条审批")
    p_handover.add_argument("--auto-learn", choices=["on", "off"], default=None,
                            help="是否自动读取所在的内部群来了解团队，包括以后被拉进的新群")
    p_handover.add_argument("--private-chat", default=None,
                            help="可以私聊提问的人的姓名，逗号分隔，整份替换；填空字符串则全部收回；"
                                 "不填则沿用，但换上级时去掉原上级")
    p_handover.add_argument("--add-document", action="append", nargs=3,
                            metavar=("名称", "链接", "群ID"),
                            help="登记一份可以读的云文档或多维表格，群 ID 可用逗号分隔；"
                                 "同名的会替换，并收回写的授权，但保留谁能问和人员列的限定；可写多次")
    p_handover.add_argument("--remove-document", action="append", metavar="名称",
                            help="撤回一份资料，立即不再读取；可写多次")
    p_handover.add_argument("--allow-write", action="append", nargs=2, metavar=("名称", "群ID"),
                            help="允许在这些群里提出写这份资料，每次仍由直属上级批准；"
                                 "群须已登记可以读，不能是敏感群；整份替换；可写多次")
    p_handover.add_argument("--remove-write", action="append", metavar="名称",
                            help="收回写的授权，仍可以读；可写多次")
    _add_limits(p_handover)
    _add_exempt(p_handover, "，整份替换；种类填空字符串则收回这个群的")
    _add_topics(p_handover, "；同名的整条替换，关键词要重新写明")
    p_handover.add_argument("--remove-topic", action="append", metavar="名称",
                            help="撤回一个要先确认的话题，以后涉及它的直接回复；可写多次")
    p_handover.add_argument("--task-groups", default=None,
                            help="可以提出建飞书任务的群 ID，逗号分隔，整份替换；每个任务、每条提醒"
                                 "仍逐条批准；填空字符串则全部收回，也不再跟进已建的任务")
    p_handover.add_argument("--meeting-groups", default=None,
                            help="可以查群成员忙闲、提出约会议的群 ID，逗号分隔，整份替换；约会议、改期、"
                                 "取消仍逐条批准；填空字符串则全部收回")
    p_handover.add_argument("--approval", action="append", nargs=3, metavar=("名称", "编码", "群ID"),
                            help="登记一种可以查进度、代拟的飞书审批，群 ID 可用逗号分隔；只做预审的群 ID 写空字符串"
                                 "（群须在 --model-groups 内，不能是敏感群或外部群）；同名的整条替换，预审要重新写明；可写多次")
    p_handover.add_argument("--precheck", action="append", nargs=2, metavar=("名称", "清单文件"),
                            help="这种审批到了审批人手里时，按清单预审并私聊给审批人；文件里一行一项，最多 10 项；"
                                 "审批单内容和附件会发给模型；可写多次")
    p_handover.add_argument("--precheck-nodes", action="append", nargs=2, metavar=("名称", "节点"),
                            help="只预审这些审批节点，逗号分隔；不写则每个节点都预审")
    p_handover.add_argument("--precheck-table", action="append", nargs=2, metavar=("名称", "表格链接"),
                            help="审批人点按钮后，把预审结论登记到这张多维表格")
    p_handover.add_argument("--remove-approval", action="append", metavar="名称",
                            help="撤回一种审批，不再查、代拟和预审；可写多次")
    p_handover.add_argument("--remove-precheck", action="append", metavar="名称",
                            help="不再预审这种审批，查进度和代拟不变；可写多次")
    p_handover.add_argument("--mailbox", action="append", nargs=3, metavar=("名称", "邮箱地址", "姓名"),
                            help="登记一个可以读的邮箱：名称、邮箱地址、能私聊问它的人的姓名（逗号分隔）；建议用公共邮箱；"
                                 "邮件内容会发给模型；同名的整条替换；只读，不能发信；可写多次")
    p_handover.add_argument("--remove-mailbox", action="append", metavar="名称",
                            help="撤回一个邮箱，立即不再读取；可写多次")
    p_handover.add_argument("--file-groups", default=None,
                            help="被 @ 提问时可以读文件和图片并发给模型的群 ID，逗号分隔，整份替换；"
                                 "填空字符串则全部收回")
    p_handover.add_argument("--make-groups", default=None,
                            help="可以请它做 PPT 和信息图的群 ID，逗号分隔，整份替换；每一份由直属上级看过批准后才发到群里；"
                                 "填空字符串则全部收回")
    p_handover.add_argument("--search-groups", default=None,
                            help="可以说「上网查：……」请它上网搜索的群 ID，逗号分隔，整份替换；搜索词会发给外部搜索服务博查；"
                                 "填空字符串则全部收回")
    p_handover.add_argument("--minutes-groups", default=None,
                            help="妙记的所有者可以附上链接、请它整理结论和待办的群 ID，逗号分隔，整份替换；"
                                 "文字记录会发给模型；填空字符串则全部收回")
    p_handover.add_argument("--share-memory", action="append", metavar="群ID,群ID",
                            help="互通团队记忆的一组群 ID，逗号分隔，至少两个；同组的群里都能用到彼此的记忆，不同组之间不传递"
                                 "（须在 --model-groups 内，不能是敏感群或外部群）；可写多次，"
                                 "整份替换；填空字符串则全部收回")
    p_handover.add_argument("--resend", action="store_true",
                            help="入职审批通过后，给还没处理的草稿、记忆和工作要求补发审批卡片")
    p_handover.add_argument("--actor", default="admin", help="操作人（记审计）")
    p_handover.set_defaults(func=cmd_handover)

    p_search = sub.add_parser("search", help="上网搜索")
    search_sub = p_search.add_subparsers(dest="search_action", required=True)
    p_search_try = search_sub.add_parser("try", help="真的搜一次并试看回答，不建草稿、不发消息；计入次数")
    p_search_try.add_argument("--group", required=True, help="按哪个群的授权来搜")
    p_search_try.add_argument("--content", required=True, help="要查的内容，会发给外部搜索服务")
    p_search_try.set_defaults(func=cmd_search)

    p_minutes = sub.add_parser("minutes", help="飞书妙记")
    minutes_sub = p_minutes.add_subparsers(dest="minutes_action", required=True)
    p_minutes_check = minutes_sub.add_parser(
        "check", help="核对应用读不读得到一份妙记，不显示标题和内容，不调用模型")
    p_minutes_check.add_argument("link", help="妙记的网页链接")
    p_minutes_check.set_defaults(func=cmd_minutes)

    p_memory = sub.add_parser("memory", help="团队记忆")
    mem_sub = p_memory.add_subparsers(dest="memory_action", required=True)
    p_mem_add = mem_sub.add_parser("add")
    p_mem_add.add_argument("--kind", choices=list(KINDS), required=True)
    p_mem_add.add_argument("--content", required=True)
    p_mem_add.add_argument("--source", required=True, help="谁纠正/来源")
    p_mem_add.add_argument("--supersedes", default=None, help="被替代的旧条目 ID")
    p_mem_add.add_argument("--group", default=None,
                           help="来源群 ID，只在该群和档案写明与它互通的群使用；不填视为内部通用，各内部群都能用，外部群不使用")
    p_mem_add.add_argument("--about-person", default=None,
                           help="关联的人：稳定编号 urn:onto:<ns>:Person:<id>，或原文写法（全名/缩写/邮箱，经数据目录下的 aliases.json 解析，没有该文件时用 ontology/aliases.json，解析不了保留原文并标记未解析）")
    p_mem_add.add_argument("--about-project", default=None,
                           help="关联的项目：稳定编号 urn:onto:<ns>:Project:<id>，或原文写法（同 --about-person）")
    p_mem_list = mem_sub.add_parser("list")
    p_mem_list.add_argument("--kind", choices=list(KINDS), default=None)
    p_mem_list.add_argument("--all", action="store_true", help="含已被替代条目")
    p_mem_list.add_argument("--group", default=None, help="只列可在该群使用的记忆")
    p_mem_list.add_argument("--about-person", default=None, help="只列关联到该人的记忆（稳定编号）")
    p_mem_list.add_argument("--about-project", default=None, help="只列关联到该项目的记忆（稳定编号）")
    p_mem_list.add_argument("--history", default=None, help="看某条记忆的纠正链（条目 ID 或 urn:onto:coworker:MemoryEntry:<id>）")
    p_mem_withdraw = mem_sub.add_parser(
        "withdraw", help="撤回一条，不再使用（保留记录）；从同一条群消息自动整理出的内容一并删除")
    p_mem_withdraw.add_argument("entry_id")
    p_mem_withdraw.add_argument("--by", default="admin", help="操作人（记审计）")
    p_proposals = mem_sub.add_parser("proposals", help="群里提出的记忆及审批状态")
    p_proposals.add_argument("--status", choices=["pending", "approved", "rejected"], default=None)
    p_mem_request = mem_sub.add_parser(
        "request-approval", help="把待审提议以卡片私聊发给直属上级（重复运行即重发）")
    p_mem_request.add_argument("proposal_id")
    p_mem_request.add_argument("--by", default="coworker", help="发起人（记审计）")
    p_memory.set_defaults(func=cmd_memory)

    p_practice = sub.add_parser("practice", help="做法：群里教的、分步骤的写法（见 docs/FEISHU.md）")
    practice_sub = p_practice.add_subparsers(dest="practice_action", required=True)
    p_prac_list = practice_sub.add_parser("list", help="启用中和待审批的做法")
    p_prac_list.add_argument("--group", default=None, help="只列该群能用的")
    for verb, text in (("show", "看步骤"), ("history", "全部版本，含停用的"), ("remove", "停用")):
        p = practice_sub.add_parser(verb, help=text)
        p.add_argument("name", help="做法名称")
        if verb == "remove":
            p.add_argument("--group", default=None, help="来源群；多个群有同名做法时必填")
            p.add_argument("--by", default="admin", help="操作人（记审计）")
    p_prac_request = practice_sub.add_parser(
        "request-approval", help="把待审批的做法以卡片私聊发给直属上级（重复运行即重发）")
    p_prac_request.add_argument("practice_id")
    p_prac_request.add_argument("--by", default="coworker", help="发起人（记审计）")
    p_practice.set_defaults(func=cmd_practice)

    p_req = sub.add_parser("requirements", help="工作要求：直属上级规定的做事方式，起草时按它来")
    req_sub = p_req.add_subparsers(dest="requirements_action", required=True)
    req_sub.add_parser("show", help="现行内容和待确认的新版本")
    req_sub.add_parser("history", help="全部版本")
    p_req_set = req_sub.add_parser(
        "set", help="整份替换；飞书认证模式下发卡片给直属上级，批准后生效")
    p_req_set.add_argument("--content", required=True)
    p_req_clear = req_sub.add_parser("clear", help="清空，生效方式同 set")
    for p in (p_req_set, p_req_clear):
        p.add_argument("--by", required=True, help="操作人（local 模式须为直属上级）")
    p_req_request = req_sub.add_parser(
        "request-approval", help="把待确认的版本以卡片私聊发给直属上级（重复运行即重发）")
    p_req_request.add_argument("--by", default="coworker", help="发起人（记审计）")
    p_req.set_defaults(func=cmd_requirements)

    p_export = sub.add_parser(
        "export", help="把工作要求、团队记忆、做法和定时任务导出成一份 Markdown（见 docs/PORTABILITY.md）")
    p_export.add_argument("--out", required=True, help="写到哪个文件，不能已经存在")
    p_export.add_argument("--only", default="", help="只要哪几类，如 团队记忆,做法；不填就是全部")
    p_export.add_argument("--groups", default="",
                          help="只要哪几个群的，填群 ID，「通用」指工作要求和没有来源群的记忆；不填就是全部。"
                               "敏感群和有外部人员的群不能导出")
    p_export.add_argument("--include-people", action="store_true", help="提到了人或联系方式的也带上，默认不带")
    p_export.add_argument("--by", default="admin", help="操作人（记审计）")
    p_export.set_defaults(func=cmd_export)

    p_import = sub.add_parser("import", help="导入内容包，直属上级批准后才写入（见 docs/PORTABILITY.md）")
    import_sub = p_import.add_subparsers(dest="import_action", required=True)
    for verb, text in (("preview", "和现有内容比对，列出清单，不写入"), ("submit", "列出清单并送直属上级批准")):
        p = import_sub.add_parser(verb, help=text)
        p.add_argument("file", help="内容包，空白模板见 docs/import-template.md")
        p.add_argument("--map", action="append", metavar="群1=群ID", help="文件里的代号对应哪个群；可写多次")
        p.add_argument("--replace", action="store_true", help="同名但不一样的做法、已有的工作要求也替换；默认跳过")
        if verb == "submit":
            p.add_argument("--by", default="admin", help="操作人（记审计）")
    import_sub.add_parser("list", help="提交过的导入和状态")
    import_sub.add_parser("show", help="看一批的全文").add_argument("batch_id")
    for verb, text in (
        ("request-approval", "重发审批卡片"), ("approve", "批准（local 模式）"), ("reject", "拒绝（local 模式）"),
        ("cancel", "取消还没批准或写到一半的一批"),
    ):
        p = import_sub.add_parser(verb, help=text)
        p.add_argument("batch_id")
        if verb in ("approve", "reject"):
            p.add_argument("--by", required=True, help="直属上级姓名")
        else:
            p.add_argument("--by", default="admin", help="操作人（记审计）")
    p_import.set_defaults(func=cmd_import)

    p_draft = sub.add_parser("draft", help="回复草稿队列（人工确认后才 sendable）")
    draft_sub = p_draft.add_subparsers(dest="draft_action", required=True)
    p_draft_add = draft_sub.add_parser("add")
    p_draft_add.add_argument("--group", required=True)
    p_draft_add.add_argument("--content", required=True)
    p_draft_add.add_argument("--by", required=True, help="起草人（通常是 AI 同事名）")
    p_draft_add.add_argument("--allow-mentions", action="store_true",
                             help="保留正文里的 <at> 标签，发出后会真的 @ 人")
    p_draft_list = draft_sub.add_parser("list")
    p_draft_list.add_argument("--status", choices=["pending", "sendable", "rejected", "sent"], default=None)
    for verb in ("approve", "reject"):
        p = draft_sub.add_parser(verb)
        p.add_argument("draft_id")
        p.add_argument("--by", required=True, help="裁决人（不能是起草人或 AI 同事自己）")
    p_draft.set_defaults(func=cmd_draft)

    p_model = sub.add_parser("model", help="模型试用与用量（配置见 docs/MODEL-DESIGN.md）")
    model_sub = p_model.add_subparsers(dest="model_action", required=True)
    p_try = model_sub.add_parser(
        "try", help="试看回复：会真的调用模型并计入用量，但不建草稿、不发消息")
    p_try.add_argument("--group", required=True)
    p_try.add_argument("--content", required=True, help="要回复的问题")
    p_try.add_argument("--actor", default="admin", help="操作人（记审计）")
    p_usage = model_sub.add_parser("usage", help="今天和本月的用量、上限；加 --by 看明细")
    p_usage.add_argument("--by", choices=["day", "group", "purpose", "model", "job"], default=None,
                         help="按天、群、用途、模型或单个任务分组")
    p_usage.add_argument("--days", type=_positive, default=7, help="最近几天（含今天），默认 7；配合 --by")
    p_usage.add_argument("--group", default=None, help="只看一个群；配合 --by")
    p_usage.add_argument("-n", type=_positive, default=20, help="最多列几项，默认 20；配合 --by")
    p_jobs = model_sub.add_parser("jobs", help="最近的自动起草任务及失败、跳过原因")
    p_jobs.add_argument("-n", type=int, default=20)
    p_model.set_defaults(func=cmd_model)

    p_notice = sub.add_parser("notice", help="开通功能后在群里的通知（见 docs/MODEL-DESIGN.md）")
    notice_sub = p_notice.add_subparsers(dest="notice_action", required=True)
    notice_sub.add_parser("list", help="还没发的通知")
    p_queue = notice_sub.add_parser("queue", help="补发一条：在这个群里通知现在已开通的功能")
    p_queue.add_argument("group", help="群 ID")
    p_queue.add_argument("--feature", action="append", choices=FEATURES, help="只通知这项功能；可写多次")
    p_release = notice_sub.add_parser("release", help="已确认功能能用，不再等飞书权限的查询结果，直接发")
    p_drop = notice_sub.add_parser("drop", help="取消一条，不发")
    for parser_ in (p_release, p_drop):
        parser_.add_argument("notice_id")
    for parser_ in (p_queue, p_release, p_drop):
        parser_.add_argument("--by", default="admin", help="操作人（记审计）")
    p_notice.set_defaults(func=cmd_notice)

    p_learned = sub.add_parser("learned", help="自动从群里整理的团队情况（见 docs/MODEL-DESIGN.md）")
    learned_sub = p_learned.add_subparsers(dest="learned_action", required=True)
    p_learned_list = learned_sub.add_parser("list", help="各群的读取时间和整理出的内容")
    p_learned_list.add_argument("--group", default=None)
    p_learned_list.add_argument("--all", action="store_true", help="含已更新、已删除和过期的")
    p_forget = learned_sub.add_parser("forget", help="删除一条，不再使用")
    p_forget.add_argument("note_id")
    p_forget.add_argument("--by", default="admin", help="操作人（记审计）")
    p_learned.set_defaults(func=cmd_learned)

    p_document = sub.add_parser(
        "document", help="登记给各群使用的云文档和多维表格（见 docs/MODEL-DESIGN.md）")
    document_sub = p_document.add_subparsers(dest="document_action", required=True)
    document_sub.add_parser("list", help="登记了哪些、各供哪些群使用")
    p_doc_try = document_sub.add_parser(
        "try", help="试读一份，确认飞书权限已开通；不调用模型、不发消息")
    p_doc_try.add_argument("name", help="资料名称")
    p_doc_try.add_argument("--actor", default="admin", help="操作人（记审计）")
    p_document.set_defaults(func=cmd_document)

    p_change = sub.add_parser("change", help="写资料的提议（见 docs/MODEL-DESIGN.md）")
    change_sub = p_change.add_subparsers(dest="change_action", required=True)
    p_change_list = change_sub.add_parser("list", help="最近的提议、状态和没写成的原因")
    p_change_list.add_argument("--status", default=None)
    p_change_list.add_argument("-n", type=int, default=20)
    p_change_request = change_sub.add_parser(
        "request-approval", help="把待审批的写入以卡片私聊发给直属上级（重复运行即重发）")
    p_change_request.add_argument("change_id")
    p_change_request.add_argument("--by", default="coworker", help="发起人（记审计）")
    p_change.set_defaults(func=cmd_change)

    p_todo = sub.add_parser("todo", help="飞书任务的提议和跟进（见 docs/MODEL-DESIGN.md）")
    todo_sub = p_todo.add_subparsers(dest="todo_action", required=True)
    p_todo_list = todo_sub.add_parser("list", help="还没办完的任务")
    p_todo_list.add_argument("--all", action="store_true", help="含待审批、办完、没建成的")
    p_todo_list.add_argument("--group", default=None)
    p_todo_list.add_argument("-n", type=int, default=50)
    for verb, text in (("mute", "停止提醒；仍会核对有没有办完"),
                       ("request-approval", "把待审批的任务以卡片私聊发给直属上级（重复运行即重发）")):
        p = todo_sub.add_parser(verb, help=text)
        p.add_argument("number", type=int, help="任务号")
        p.add_argument("--by", default="admin", help="操作人（记审计）")
    p_todo.set_defaults(func=cmd_todo)

    p_meeting = sub.add_parser("meeting", help="会议的提议和状态（见 docs/MODEL-DESIGN.md）")
    meeting_sub = p_meeting.add_subparsers(dest="meeting_action", required=True)
    p_meeting_list = meeting_sub.add_parser("list", help="约好了、还没开的会议")
    p_meeting_list.add_argument("--all", action="store_true", help="含待审批、开完、没约成的，以及改期和取消")
    p_meeting_list.add_argument("--group", default=None)
    p_meeting_list.add_argument("-n", type=int, default=50)
    p_meeting_request = meeting_sub.add_parser(
        "request-approval", help="把待审批的会议提议以卡片私聊发给直属上级（重复运行即重发）")
    p_meeting_request.add_argument("number", type=int, help="会议号")
    p_meeting_request.add_argument("--by", default="admin", help="操作人（记审计）")
    p_meeting.set_defaults(func=cmd_meeting)

    p_mail = sub.add_parser("mail", help="登记的邮箱（见 docs/MODEL-DESIGN.md）")
    mail_sub = p_mail.add_subparsers(dest="mail_action", required=True)
    mail_sub.add_parser("list", help="登记了哪些邮箱，谁能问")
    p_mail_check = mail_sub.add_parser("check", help="核对读不读得到这个邮箱，不显示邮件内容")
    p_mail_check.add_argument("name", help="登记的名称")
    p_mail.set_defaults(func=cmd_mail)

    p_approval = sub.add_parser("approval", help="飞书审批的登记、代拟和预审（见 docs/MODEL-DESIGN.md）")
    approval_sub = p_approval.add_subparsers(dest="approval_action", required=True)
    approval_sub.add_parser("list", help="登记了哪些审批，预审清单是什么")
    p_approval_history = approval_sub.add_parser("history", help="最近代拟和预审的结果，不含审批内容")
    p_approval_history.add_argument("-n", type=_positive, default=20)
    p_approval_show = approval_sub.add_parser("show", help="读一种审批的表单和节点，看能不能代拟")
    p_approval_show.add_argument("name", help="登记的名称，还没登记的写审批编码")
    p_approval_subscribe = approval_sub.add_parser(
        "subscribe", help="订阅一种审批的进展，预审要靠它触发；每种审批一次")
    p_approval_subscribe.add_argument("name", help="登记的名称")
    p_approval_subscribe.add_argument("--by", default="admin", help="操作人（记审计）")
    p_approval.set_defaults(func=cmd_approval)

    p_schedule = sub.add_parser(
        "schedule", help="定时任务：到点自动起草，仍须人工批准（见 docs/MODEL-DESIGN.md）")
    schedule_sub = p_schedule.add_subparsers(dest="schedule_action", required=True)
    p_sched_add = schedule_sub.add_parser("add", help="新增任务；时间按服务器本地时区")
    p_sched_add.add_argument("--name", required=True, help="任务名称，如 晨报")
    p_sched_add.add_argument("--group", required=True, help="发到哪个群（须已授权模型外发）")
    p_sched_add.add_argument("--time", required=True, help="24 小时制，如 09:00")
    p_sched_add.add_argument("--days", default="1-7",
                             help="星期几，如 1-5 或 1,3,5；1 是周一、7 是周日，默认每天")
    kind = p_sched_add.add_mutually_exclusive_group(required=True)
    kind.add_argument("--prompt", help="任务要求，会原样发给模型")
    kind.add_argument("--patrol", action="store_true",
                      help="群内巡检，没有发现就不起草（该群须在档案里授权巡检）")
    schedule_sub.add_parser("list", help="全部任务和下次触发时间")
    for verb, text in (
        ("try", "现在试写一次：会真的调用模型并计入用量，但不建草稿、不发消息"),
        ("pause", "暂停"), ("resume", "恢复；暂停期间错过的不补跑"), ("remove", "删除"),
    ):
        p = schedule_sub.add_parser(verb, help=text)
        p.add_argument("schedule_id")
        p.add_argument("--actor", default="admin", help="操作人（记审计）")
    p_sched_request = schedule_sub.add_parser(
        "request-approval", help="把群里提出、待审批的定时消息以卡片私聊发给直属上级（重复运行即重发）")
    p_sched_request.add_argument("number", type=int, help="定时编号")
    for p in (p_sched_add, p_sched_request):
        p.add_argument("--actor", default="admin", help="操作人（记审计）")
    p_schedule.set_defaults(func=cmd_schedule)

    p_patrol = sub.add_parser(
        "patrol", help="群内巡检：找没人回答的问题和到期未办的承诺（见 docs/MODEL-DESIGN.md）")
    patrol_sub = p_patrol.add_subparsers(dest="patrol_action", required=True)
    p_patrol_try = patrol_sub.add_parser(
        "try", help="现在试跑一次：会真的调用模型并计入用量，但不建草稿、不发消息")
    p_patrol_try.add_argument("--group", required=True, help="群 ID（须在档案里授权巡检）")
    p_patrol_try.add_argument("--actor", default="admin", help="操作人（记审计）")
    p_patrol.set_defaults(func=cmd_patrol)

    p_audit = sub.add_parser("audit", help="审计日志")
    audit_sub = p_audit.add_subparsers(dest="audit_action", required=True)
    p_tail = audit_sub.add_parser("tail")
    p_tail.add_argument("-n", type=int, default=20)
    p_audit.set_defaults(func=cmd_audit)

    p_auth = sub.add_parser("auth", help="审批身份认证模式")
    auth_sub = p_auth.add_subparsers(dest="auth_action", required=True)
    auth_sub.add_parser("status")
    p_auth_set = auth_sub.add_parser("set", help="切换模式；以前的批准全部作废")
    p_auth_set.add_argument("mode", choices=[AUTH_LOCAL, AUTH_FEISHU])
    p_auth_set.add_argument("--actor", default="admin", help="操作人")
    p_auth.set_defaults(func=cmd_auth)

    p_people = sub.add_parser("people", help="人员名册：姓名绑定飞书账号")
    people_sub = p_people.add_subparsers(dest="people_action", required=True)
    p_invite = people_sub.add_parser("invite", help="新增人员或重发配对码")
    p_invite.add_argument("--name", required=True)
    people_sub.add_parser("list")
    p_confirm = people_sub.add_parser("confirm", help="用本人报来的核对码确认绑定")
    p_confirm.add_argument("person_id")
    p_confirm.add_argument("--check", required=True, help="机器人私聊发给本人的 6 位核对码")
    p_disable = people_sub.add_parser("disable", help="停用人员（离职/换账号）")
    p_disable.add_argument("person_id")
    for p in (p_invite, p_confirm, p_disable):
        p.add_argument("--actor", default="admin", help="操作人")
    p_people.set_defaults(func=cmd_people)

    p_feishu = sub.add_parser("feishu", help="飞书通道（凭据走环境变量，见 docs/FEISHU.md）")
    feishu_sub = p_feishu.add_subparsers(dest="feishu_action", required=True)
    p_send = feishu_sub.add_parser("send-draft", help="发送一条已批准（sendable）草稿到飞书群")
    p_send.add_argument("draft_id")
    p_send.add_argument("--by", default="coworker", help="发送操作人（记审计）")
    p_request = feishu_sub.add_parser(
        "request-approval", help="把待审草稿以卡片私聊发给审批人（重复运行即重发）")
    p_request.add_argument("draft_id")
    p_request.add_argument("--by", default="coworker", help="发起人（记审计）")
    p_serve = feishu_sub.add_parser("serve-webhook", help="接收飞书事件回调（公网须 HTTPS 反代）")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_ws = feishu_sub.add_parser(
        "serve-ws", help="用长连接接收飞书事件：主动连出去，不需要公网入口（须装 requirements-ws.txt）")
    for p in (p_serve, p_ws):
        p.add_argument("--groups", default="",
                             help="群白名单 ID，逗号分隔；只能缩小档案 group_allowlist，缺省用全部")
        p.add_argument("--auto-draft", action="store_true",
                             help="群里 @ 机器人时自动起草并送审（须先在档案里授权模型外发）")
        p.add_argument("--schedule", action="store_true",
                             help="运行定时任务：到点自动起草并送审（授权要求同 --auto-draft）")
        p.add_argument("--teach", action="store_true",
                             help="群里 @ 机器人说「记住……」时，送直属上级审批后写入团队记忆")
    p_feishu.set_defaults(func=cmd_feishu)

    p_tasknet = sub.add_parser(
        "tasknet", help="任务网领单（配置走环境变量，见 docs/DEPLOYMENT-MODES.md）")
    tasknet_sub = p_tasknet.add_subparsers(dest="tasknet_action", required=True)
    tasknet_sub.add_parser("status", help="查看部署模式配置（不含凭据）")
    tasknet_sub.add_parser("register", help="向任务网注册能力卡片")
    tasknet_sub.add_parser("heartbeat", help="向任务网发一次心跳")
    tasknet_sub.add_parser("run-once", help="领一张单并处理（L2 进草稿门）")
    tasknet_sub.add_parser("claim-once", help="run-once 的别名")
    p_submit = tasknet_sub.add_parser(
        "submit-approved", help="L2 草稿人工裁决后交回执")
    p_submit.add_argument("draft_id")
    p_submit.add_argument("--by", required=True, help="操作人（记审计）")
    p_tasknet.set_defaults(func=cmd_tasknet)

    p_web = sub.add_parser("web", help="只读后台：看待处理、活动记录、用量和权限")
    web_sub = p_web.add_subparsers(dest="web_action", required=True)
    p_web_serve = web_sub.add_parser("serve", help="启动后台（只监听本机，内网访问须经 HTTPS 反代）")
    p_web_serve.add_argument("--host", default="127.0.0.1", help="监听地址，只能是本机地址")
    p_web_serve.add_argument("--port", type=int, default=8090)
    p_web_serve.add_argument("--public-url", default="", help="经反代访问时的网址，如 https://coworker.example.com")
    p_web_code = web_sub.add_parser("login-code", help="管理员生成一次性登录码，5 分钟有效")
    p_web_code.add_argument("--by", required=True, help="操作人（记审计）")
    p_web.set_defaults(func=cmd_web)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "web_action", "") != "serve":  # 后台不改数据目录，连权限也不动
        for problem in tighten(args.data_dir, STATE_FILES):
            print(f"注意：{problem}", file=sys.stderr)
    store = Store(args.data_dir)
    return args.func(store, args)


if __name__ == "__main__":
    raise SystemExit(main())
