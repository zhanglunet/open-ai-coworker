"""AI 同事状态文件 coworker.json 的读写、认证模式切换与交接。

全局加锁顺序：approvals → coworker → 发送锁 → drafts，不得反向；
群里提出的记忆为 approvals → coworker → proposals → memory；
工作要求为 approvals → coworker → requirements；
写资料的提议为 approvals → coworker → changes，执行时为 写入锁 → coworker 或 changes；
任务的提议为 approvals → coworker → todos，执行时为 建任务锁 → coworker 或 todos；
提醒为 coworker → drafts，发送前核对为 发送锁 → todos。
会议的提议为 approvals → coworker → meetings，执行时为 办会议锁 → coworker 或 meetings。
代拟的审批单为 approvals → coworker → filings，提交时为 提交锁 → coworker 或 filings；
登记预审结果为 approvals → coworker → prechecks。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .approval_types import ApprovalEdits
from .audit import AuditLog
from .documents import Document, grant_write, restrict
from .drafts import DraftQueue
from .mailboxes import Mailbox, edit_mailboxes
from .onboarding import AUTH_FEISHU, AUTH_LOCAL, DRAFT, SUSPENDED, Onboarding
from .people import PeopleStore
from .profile import CoworkerProfile
from .requirements import RequirementStore
from .search_service import HOST as SEARCH_HOST
from .storage import file_lock, write_json
from .topics import Topic, edit_topics


def pin_approvers(profile: CoworkerProfile, people: PeopleStore) -> None:
    """把档案里各审批人、可私聊提问的人、资料限定能问的人、能问邮箱的人和话题的确认人固定为名册人员 ID（写入 profile.approver_ids）。

    固定之后按 ID 认人：审批人换账号须重新固定并重新走入职审批，
    不能靠停用后用同名绑定新账号来悄悄换人。
    """
    if not profile.department_approver:
        raise ValueError("档案缺少部门审批人，先用 init --force --department-approver 补上")
    names = [profile.supervisor, profile.department_approver, *profile.draft_approvers]
    if profile.name in names:
        raise ValueError(f"AI 同事 {profile.name} 不能担任审批人")
    found = {name: people.find_active(name=name) for name in [
        *names, *profile.private_chat_users, *(name for doc in profile.documents for name in doc.askers),
        *(name for mailbox in profile.mailboxes for name in mailbox.readers),
        *(topic.confirmer for topic in profile.confirm_topics)]}
    missing = [name for name, person in found.items() if person is None]
    if missing:
        raise ValueError(f"以下审批人、可私聊提问的人、资料限定能问的人、能问邮箱的人或话题的确认人尚未绑定飞书账号：{missing}，先运行 people invite")
    profile.approver_ids = {name: person["id"] for name, person in found.items()}


def _exempt(profile: CoworkerProfile) -> str:
    return ";".join(f"{group}:{','.join(kinds)}" for group, kinds in profile.exemptions.items()) or "-"


def _topics(profile: CoworkerProfile) -> str:
    return ",".join(f"{topic.name}:{topic.confirmer}" for topic in profile.confirm_topics) or "-"


def _circles(profile: CoworkerProfile) -> str:
    return ";".join(",".join(circle) for circle in profile.memory_circles) or "-"


@dataclass(frozen=True)
class Handover:
    """一次交接的结果。revoked 是退回待审批的草稿数。"""

    before: CoworkerProfile
    onboarding: Onboarding
    revoked: int


def _handover_profile(
    old: CoworkerProfile, supervisor: str | None, department: str | None,
    department_approver: str | None, draft_approvers: list[str] | None,
    allow_same_approver: bool, auto_reply_groups: list[str] | None = None,
    auto_learn: bool | None = None, private_chat_users: list[str] | None = None,
    add_documents: list[Document] | None = None, remove_documents: list[str] | None = None,
    write_grants: list[tuple[str, list[str]]] | None = None, task_groups: list[str] | None = None,
    file_groups: list[str] | None = None, meeting_groups: list[str] | None = None,
    approvals: ApprovalEdits | None = None,
    asker_limits: list[tuple[str, list[str]]] | None = None, own_rows: list[tuple[str, str]] | None = None,
    memory_circles: list[list[str]] | None = None,
    add_mailboxes: list[Mailbox] | None = None, remove_mailboxes: list[str] | None = None,
    exemptions: dict[str, list[str]] | None = None, search_groups: list[str] | None = None,
    make_groups: list[str] | None = None,
    minutes_groups: list[str] | None = None,
    add_topics: list[Topic] | None = None, remove_topics: list[str] | None = None,
    topic_keywords: list[tuple[str, list[str]]] | None = None,
) -> CoworkerProfile:
    """换人换部门后的档案；None 表示不变，其余字段原样保留。"""
    data = old.to_dict()
    for key, value in (("supervisor", supervisor), ("department", department),
                       ("department_approver", department_approver)):
        if value is not None:
            data[key] = value.strip()
    if data["department"] != old.department and old.department_approver and not department_approver:
        raise ValueError(
            f"换部门须写明部门审批人（现在是 {old.department_approver}），请加 --department-approver")
    if old.department_approver and not data["department_approver"]:
        raise ValueError("部门审批人不能清空")
    if draft_approvers is None:
        # 原上级不因为也在名单里而留下批准权；新上级本来就能批
        gone = {data["supervisor"]}
        if data["supervisor"] != old.supervisor:
            gone.add(old.supervisor)
        draft_approvers = [name for name in old.draft_approvers if name not in gone]
    # 上次放开的是原来那一对审批人，不沿用
    data.update(draft_approvers=draft_approvers, allow_same_approver=allow_same_approver)
    if auto_reply_groups is not None:
        data["auto_reply_groups"] = auto_reply_groups
    if auto_learn is not None:
        data["auto_learn"] = auto_learn
    if private_chat_users is not None:
        data["private_chat_users"] = private_chat_users
    elif data["supervisor"] != old.supervisor:  # 原上级不留下私聊提问的权限
        data["private_chat_users"] = [n for n in old.private_chat_users if n != old.supervisor]
    names = [doc.name for doc in old.documents]
    if missing := [name for name in remove_documents or [] if name not in names]:
        raise ValueError(f"没有登记过这些资料：{missing}")
    documents = {doc.name: doc for doc in old.documents if doc.name not in (remove_documents or [])}
    # 同名的替换。原来的限定留着，要取消须明写：换个链接不该悄悄变成人人能问
    for doc in add_documents or []:
        if (before := documents.get(doc.name)) is not None and before.restricted:
            doc = restrict([doc], doc.name, before.askers, before.own_column)[0]
        documents[doc.name] = doc
    current = list(documents.values())
    # 限定和写不能并存：先收回写、再改限定、最后授权写，一次交接就能从一种换成另一种
    for name, groups in write_grants or []:
        if not groups:
            current = grant_write(current, name, groups)
    for name, askers in asker_limits or []:
        current = restrict(current, name, askers=askers)
    for name, column in own_rows or []:
        current = restrict(current, name, own_column=column)
    for name, groups in write_grants or []:
        if groups:
            current = grant_write(current, name, groups)
    data["documents"] = [doc.to_dict() for doc in current]
    if task_groups is not None:
        data["task_groups"] = task_groups
    if file_groups is not None:
        data["file_groups"] = file_groups
    if meeting_groups is not None:
        data["meeting_groups"] = meeting_groups
    if memory_circles is not None:
        data["memory_circles"] = memory_circles
    if exemptions is not None:
        data["exemptions"] = exemptions
    if search_groups is not None:
        data["search_groups"] = search_groups
        data["search_host"] = SEARCH_HOST if search_groups else ""
    if minutes_groups is not None:
        data["minutes_groups"] = minutes_groups
    if make_groups is not None:
        data["make_groups"] = make_groups
    if approvals is not None:
        data["approval_types"] = [t.to_dict() for t in approvals.apply(old.approval_types)]
    if add_mailboxes or remove_mailboxes:
        data["mailboxes"] = [
            m.to_dict() for m in edit_mailboxes(old.mailboxes, remove_mailboxes or [], add_mailboxes or [])]
    # 原上级不留下确认权，改由新上级确认；这次另外写明的以写明的为准
    kept = [Topic.create(t.name, t.about, data["supervisor"], t.keywords)
            if t.confirmer == old.supervisor else t for t in old.confirm_topics]
    data["confirm_topics"] = [
        t.to_dict() for t in edit_topics(kept, remove_topics or [], add_topics or [], topic_keywords or [])]
    new = CoworkerProfile.from_dict(data)
    if new.name in (new.supervisor, new.department_approver, *new.draft_approvers):
        raise ValueError(f"AI 同事 {new.name} 不能担任审批人")
    fields = ("supervisor", "department", "department_approver", "draft_approvers",
              "auto_reply_groups", "auto_learn", "private_chat_users", "documents", "task_groups",
              "file_groups", "meeting_groups", "approval_types", "mailboxes", "memory_circles", "exemptions",
              "search_host", "search_groups", "make_groups", "minutes_groups", "confirm_topics")
    if all(getattr(new, f) == getattr(old, f) for f in fields):
        raise ValueError("和现在的档案一样，没有要交接的")
    return new


class CoworkerStore:
    def __init__(self, path: str | Path, audit: AuditLog):
        self.path = Path(path)
        self.audit = audit

    def exists(self) -> bool:
        return self.path.exists()

    def locked(self):
        """读-改-写须在此锁内完成。"""
        return file_lock(self.path)

    def load(self) -> Onboarding:
        if not self.exists():
            raise ValueError("尚未初始化：先运行 init 建档案")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return Onboarding(
            CoworkerProfile.from_dict(data["profile"]),
            audit=self.audit,
            status=data.get("status", DRAFT),
            auth_mode=data.get("auth_mode", AUTH_LOCAL),
            round_id=data.get("round_id", ""),
        )

    def save(self, onboarding: Onboarding) -> None:
        write_json(self.path, {
            "profile": onboarding.profile.to_dict(),
            "status": onboarding.status,
            "auth_mode": onboarding.auth_mode,
            "round_id": onboarding.round_id,
        })

    def set_auth_mode(
        self, mode: str, actor: str, people: PeopleStore, drafts: DraftQueue,
        requirements: RequirementStore,
    ) -> Onboarding:
        """切换认证模式。以前的批准不能沿用：同事退回 draft，
        已批准未发送的草稿退回待审批，启用 feishu 时自报身份设定的工作要求
        退回待确认。对 feishu 重复执行即重新固定审批人。"""
        if mode not in (AUTH_LOCAL, AUTH_FEISHU):
            raise ValueError(f"未知的认证模式: {mode}")
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with self.locked():
            current = self.load()
            if mode == current.auth_mode == AUTH_LOCAL:
                raise ValueError("已是 local 模式")
            if mode == AUTH_FEISHU:
                pin_approvers(current.profile, people)
            else:
                current.profile.approver_ids = {}
            drafts.revoke_approvals(actor)
            if mode == AUTH_FEISHU:
                requirements.revoke_unverified(actor)
            onboarding = Onboarding(current.profile, audit=self.audit, auth_mode=mode)
            self.save(onboarding)
        self.audit.append(
            actor, "auth.set", onboarding.profile.name,
            f"{current.auth_mode} -> {mode} status={current.status} -> {onboarding.status}",
        )
        return onboarding

    def handover(
        self, actor: str, people: PeopleStore, drafts: DraftQueue, *,
        supervisor: str | None = None, department: str | None = None,
        department_approver: str | None = None, draft_approvers: list[str] | None = None,
        allow_same_approver: bool = False, auto_reply_groups: list[str] | None = None,
        auto_learn: bool | None = None, private_chat_users: list[str] | None = None,
        add_documents: list[Document] | None = None, remove_documents: list[str] | None = None,
        write_grants: list[tuple[str, list[str]]] | None = None, task_groups: list[str] | None = None,
        file_groups: list[str] | None = None, meeting_groups: list[str] | None = None,
        approvals: ApprovalEdits | None = None,
        asker_limits: list[tuple[str, list[str]]] | None = None,
        own_rows: list[tuple[str, str]] | None = None,
        memory_circles: list[list[str]] | None = None,
        add_mailboxes: list[Mailbox] | None = None, remove_mailboxes: list[str] | None = None,
        exemptions: dict[str, list[str]] | None = None, search_groups: list[str] | None = None,
        make_groups: list[str] | None = None,
        minutes_groups: list[str] | None = None,
        add_topics: list[Topic] | None = None, remove_topics: list[str] | None = None,
        topic_keywords: list[tuple[str, list[str]]] | None = None,
    ) -> Handover:
        """换上级、部门、审批人，或改直接回复的群、自动了解团队、可私聊提问的人、可以读和写的资料、可以建任务的群、可以读文件、约会议、上网搜索、做 PPT 和整理会议纪要的群、互通记忆的群、可以用的飞书审批、可以读的邮箱、免逐条审批的群、要先确认的话题，并重新提交入职审批；群、授权、记忆等都保留。

        请从 Approvals.handover 调用，它同时作废此前发出的卡片。

        已批准未发送的草稿退回待审批。停用中的同事只改档案，不会因此恢复。
        飞书认证模式下新审批人须已绑定，否则什么都不改。
        """
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with self.locked():
            current = self.load()
            old = current.profile
            new = _handover_profile(
                old, supervisor, department, department_approver, draft_approvers,
                allow_same_approver, auto_reply_groups, auto_learn, private_chat_users,
                add_documents, remove_documents, write_grants, task_groups, file_groups, meeting_groups,
                approvals, asker_limits, own_rows, memory_circles, add_mailboxes, remove_mailboxes, exemptions,
                search_groups, make_groups, minutes_groups, add_topics, remove_topics, topic_keywords)
            if current.auth_mode == AUTH_FEISHU:
                pin_approvers(new, people)
            revoked = drafts.revoke_approvals(actor)
            suspended = current.status == SUSPENDED
            onboarding = Onboarding(
                new, audit=self.audit, status=SUSPENDED if suspended else DRAFT,
                auth_mode=current.auth_mode)
            self.save(onboarding)
            self.audit.append(
                actor, "coworker.handover", new.name,
                f"supervisor={old.supervisor} -> {new.supervisor} "
                f"department={old.department} -> {new.department} "
                f"department_approver={old.department_approver or '-'} -> "
                f"{new.department_approver or '-'} "
                f"draft_approvers={','.join(old.draft_approvers) or '-'} -> "
                f"{','.join(new.draft_approvers) or '-'} "
                f"allow_same_approver={new.allow_same_approver} "
                f"auto_reply_groups={','.join(old.auto_reply_groups) or '-'} -> "
                f"{','.join(new.auto_reply_groups) or '-'} "
                f"auto_learn={old.auto_learn} -> {new.auto_learn} "
                f"private_chat_users={','.join(old.private_chat_users) or '-'} -> "
                f"{','.join(new.private_chat_users) or '-'} "
                f"documents={','.join(d.name for d in old.documents) or '-'} -> "
                f"{','.join(d.name for d in new.documents) or '-'} "
                f"writable={','.join(d.name for d in new.documents if d.write_groups) or '-'} "
                f"restricted={','.join(d.name for d in new.documents if d.restricted) or '-'} "
                f"task_groups={','.join(old.task_groups) or '-'} -> {','.join(new.task_groups) or '-'} "
                f"file_groups={','.join(old.file_groups) or '-'} -> {','.join(new.file_groups) or '-'} "
                f"meeting_groups={','.join(old.meeting_groups) or '-'} -> {','.join(new.meeting_groups) or '-'} "
                f"search_groups={','.join(old.search_groups) or '-'} -> {','.join(new.search_groups) or '-'} "
                f"minutes_groups={','.join(old.minutes_groups) or '-'} -> {','.join(new.minutes_groups) or '-'} "
                f"make_groups={','.join(old.make_groups) or '-'} -> {','.join(new.make_groups) or '-'} "
                f"approval_types={','.join(t.name for t in old.approval_types) or '-'} -> "
                f"{','.join(t.name for t in new.approval_types) or '-'} "
                f"memory_circles={_circles(old)} -> {_circles(new)} "
                f"mailboxes={','.join(m.name for m in old.mailboxes) or '-'} -> "
                f"{','.join(m.name for m in new.mailboxes) or '-'} "
                f"exemptions={_exempt(old)} -> {_exempt(new)} "
                f"confirm_topics={_topics(old)} -> {_topics(new)} "
                f"status={current.status} revoked_drafts={revoked}",
            )
            if not suspended:
                onboarding.submit(actor)
                self.save(onboarding)
        return Handover(old, onboarding, revoked)
