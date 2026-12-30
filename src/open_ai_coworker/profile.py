"""AI 同事档案：组织身份（姓名/部门/直属上级）与权限边界声明。"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field

from .approval_types import ApprovalType, check_types
from .documents import Document, check_documents
from .exemption_rules import KINDS, MEETING, NAMES, REMINDER, TODO, WRITE
from .mailboxes import Mailbox, check_mailboxes
from .topics import Topic, check_topics


def _clean_list(values, field_name: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{field_name} 必须是列表")
    cleaned: list[str] = []
    for v in values:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{field_name} 中的每一项都必须是非空字符串")
        v = v.strip()
        if v not in cleaned:
            cleaned.append(v)
    return cleaned


def _clean_circles(values) -> list[list[str]]:
    """互通记忆的几组群；重复写的同一组只留一份，不论顺序。"""
    if not isinstance(values, (list, tuple)):
        raise ValueError("memory_circles 必须是列表")
    circles: list[list[str]] = []
    for value in values:
        circle = _clean_list(value, "memory_circles")
        if len(circle) < 2:
            raise ValueError("互通记忆的每一组至少写两个不同的群")
        if all(set(circle) != set(other) for other in circles):
            circles.append(circle)
    return circles


def _clean_exemptions(values) -> dict[str, list[str]]:
    """群 -> 免审的种类，按固定顺序；没有种类的群不留。"""
    if not isinstance(values, dict):
        raise ValueError("exemptions 必须是对象")
    cleaned = {}
    for group, kinds in values.items():
        kinds = _clean_list(kinds, "exemptions")
        if unknown := [kind for kind in kinds if kind not in KINDS]:
            raise ValueError(f"不能免审的种类: {unknown}")
        if kinds:
            cleaned[group] = [kind for kind in KINDS if kind in kinds]
    return cleaned


def _clean_host(value: str) -> str:
    """模型服务主机名：只要主机名或 IP，不带协议、端口和路径。"""
    host = value.strip().lower()
    if not host or re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", host):
        return host
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        raise ValueError("model_host 只填主机名，不带协议、端口和路径") from None


@dataclass
class CoworkerProfile:
    """一个 AI 同事的组织档案。

    scopes: 能力范围声明，如 ["read:group", "draft:reply"]。
    group_allowlist: 允许进入/读取的工作群 ID 白名单。
    sensitive_groups: 敏感群 ID；其记忆不跨群使用（见 permissions）。
    external_groups: 有外部人员的群 ID；只使用该群自己的记忆（见 permissions）。
    department_approver: 部门审批人；默认不能与直属上级是同一人，
        须 allow_same_approver 显式放开。
    draft_approvers: 除直属上级外可批准草稿的人。
    approver_ids: 审批人、可私聊提问的人和资料限定能问的人：姓名 -> 名册人员 ID，启用飞书认证时固定。
    model_host / model_name: 允许调用的模型服务主机名和模型名。
    model_groups: 允许把消息发给该模型的群；白名单只表示可以读。
        含敏感群时须 allow_sensitive_model 显式放开。
    patrol_groups: 允许巡检的群，须已在 model_groups 里。巡检发给模型的消息
        比起草多，所以单独授权；有外部人员的群不能巡检。
    auto_reply_groups: 被 @ 提问时直接回复、不逐条审批的群，须已在
        model_groups 里；敏感群和有外部人员的群不能加入。
    auto_learn: 自动读取所在的内部群来了解团队（见 learning）。被拉进的新内部群会
        自动加入 group_allowlist 和 model_groups，不加入 auto_reply_groups。
    private_chat_users: 可以私聊提问的人的姓名，直接回复、不逐条审批（见 private_chat）。
        启用飞书认证时与审批人一起固定人员 ID。
    documents: 可以读的云文档和多维表格，各自写明供哪些群使用（见 documents）。
        群须已在 model_groups 里，不能是有外部人员的群。其中可以写的另外写明群，
        不能是敏感群；每次写入仍须直属上级逐条批准。还可以限定谁能问、只给本人的行。
    task_groups: 可以提出建飞书任务的群，须已在 model_groups 里，不能是敏感群或
        有外部人员的群；每个任务、每条提醒仍须逐条批准（见 tasking）。
    meeting_groups: 可以查群成员忙闲、提出约会议的群，须已在 model_groups 里，不能是敏感群或
        有外部人员的群；约会议、改期、取消仍须逐条批准（见 booking）。
    file_groups: 被 @ 提问时可以读群里的文件和图片并发给模型的群，须已在 model_groups 里，
        不能是有外部人员的群（见 file_reader）。
    search_host / search_groups: 允许调用的搜索服务主机名，和可以请它上网搜索的群（见 search_service）。群须已在
        model_groups 里，不能是敏感群或有外部人员的群。
    minutes_groups: 可以请它读妙记、整理结论和待办的群（见 minutes）。群须已在 model_groups 里，不能是敏感群或
        有外部人员的群；只有妙记的所有者能提，写成的回复一律逐条批准。
    make_groups: 可以提出做 PPT 和信息图的群，须已在 model_groups 里，不能是敏感群或有外部人员的群；
        每一份仍须直属上级看过文件再批准，才发到群里（见 making）。
    approval_types: 可以用的飞书审批（见 approval_types）。各自写明可以在哪些群里查进度和代拟，群的限制与
        task_groups 一样；写了预审清单的，审批单到了审批人手里就把内容发给模型预审，意见只私聊给审批人。
    memory_circles: 互通团队记忆的几组群，每组至少两个。同一组里的群可以互相使用记忆，不同组之间不传递；
        没写进来的群，记忆仍只在来源群使用。群须已在 model_groups 里，不能是敏感群或有外部人员的群。
    mailboxes: 可以读的邮箱，各写明谁能问（见 mailboxes）。只在私聊里办，结果只给提出的人；只读，不能发信。
        启用飞书认证时与审批人一起固定人员 ID。
    exemptions: 免逐条审批的群和种类（见 exemption_rules）。各种操作须已另外授权给该群；敏感群和有外部人员的群
        不能开。有每日上限，直属上级可以随时暂停（见 exemptions）。
    confirm_topics: 要先确认的话题，各写明包括什么、由谁确认（见 topics）。直接回复的群和私聊提问里，涉及的回答先送
        确认人，批准才发。靠关键词和模型判断，会漏，不是权限隔离。启用飞书认证时与审批人一起固定人员 ID。
    """

    name: str
    department: str
    supervisor: str
    collaborators: list[str] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)
    group_allowlist: list[str] = field(default_factory=list)
    sensitive_groups: list[str] = field(default_factory=list)
    external_groups: list[str] = field(default_factory=list)
    department_approver: str = ""
    draft_approvers: list[str] = field(default_factory=list)
    allow_same_approver: bool = False
    approver_ids: dict[str, str] = field(default_factory=dict)
    model_host: str = ""
    model_name: str = ""
    model_groups: list[str] = field(default_factory=list)
    allow_sensitive_model: bool = False
    patrol_groups: list[str] = field(default_factory=list)
    auto_reply_groups: list[str] = field(default_factory=list)
    auto_learn: bool = False
    private_chat_users: list[str] = field(default_factory=list)
    documents: list[Document] = field(default_factory=list)
    task_groups: list[str] = field(default_factory=list)
    file_groups: list[str] = field(default_factory=list)
    meeting_groups: list[str] = field(default_factory=list)
    approval_types: list[ApprovalType] = field(default_factory=list)
    memory_circles: list[list[str]] = field(default_factory=list)
    mailboxes: list[Mailbox] = field(default_factory=list)
    exemptions: dict[str, list[str]] = field(default_factory=dict)
    search_host: str = ""
    search_groups: list[str] = field(default_factory=list)
    minutes_groups: list[str] = field(default_factory=list)
    make_groups: list[str] = field(default_factory=list)
    confirm_topics: list[Topic] = field(default_factory=list)

    def __post_init__(self) -> None:
        for fname in ("name", "department", "supervisor"):
            value = getattr(self, fname)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{fname} 不能为空")
            setattr(self, fname, value.strip())
        self.collaborators = _clean_list(self.collaborators, "collaborators")
        self.scopes = _clean_list(self.scopes, "scopes")
        self.group_allowlist = _clean_list(self.group_allowlist, "group_allowlist")
        self.sensitive_groups = _clean_list(self.sensitive_groups, "sensitive_groups")
        unknown = [g for g in self.sensitive_groups if g not in self.group_allowlist]
        if unknown:
            raise ValueError(f"敏感群必须先在白名单内: {unknown}")
        self.external_groups = _clean_list(self.external_groups, "external_groups")
        unknown = [g for g in self.external_groups if g not in self.group_allowlist]
        if unknown:
            raise ValueError(f"外部群必须先在白名单内: {unknown}")
        self.department_approver = self.department_approver.strip()
        self.draft_approvers = _clean_list(self.draft_approvers, "draft_approvers")
        if self.department_approver == self.supervisor and not self.allow_same_approver:
            raise ValueError("部门审批人不能与直属上级是同一人；确需如此请显式放开")
        self._check_model()

    def _check_model(self) -> None:
        self.model_host = _clean_host(self.model_host)
        self.model_name = self.model_name.strip()
        self.model_groups = _clean_list(self.model_groups, "model_groups")
        if bool(self.model_host) != bool(self.model_name):
            raise ValueError("模型主机名和模型名须同时填写")
        if self.model_groups and not self.model_host:
            raise ValueError("指定可外发的群时，须写明模型主机名和模型名")
        unknown = [g for g in self.model_groups if g not in self.group_allowlist]
        if unknown:
            raise ValueError(f"可外发的群必须先在白名单内: {unknown}")
        if self.sensitive_model_groups and not self.allow_sensitive_model:
            raise ValueError(
                f"敏感群默认不能外发给模型: {self.sensitive_model_groups}；确需如此请显式放开"
            )
        self.patrol_groups = _clean_list(self.patrol_groups, "patrol_groups")
        unknown = [g for g in self.patrol_groups if g not in self.model_groups]
        if unknown:
            raise ValueError(f"巡检的群须先允许发给模型: {unknown}")
        external = [g for g in self.patrol_groups if g in self.external_groups]
        if external:
            raise ValueError(f"有外部人员的群不能巡检: {external}")
        self.auto_reply_groups = _clean_list(self.auto_reply_groups, "auto_reply_groups")
        unknown = [g for g in self.auto_reply_groups if g not in self.model_groups]
        if unknown:
            raise ValueError(f"直接回复的群须先允许发给模型: {unknown}")
        guarded = [g for g in self.auto_reply_groups
                   if g in self.sensitive_groups or g in self.external_groups]
        if guarded:
            raise ValueError(f"敏感群和有外部人员的群须逐条审批，不能直接回复: {guarded}")

        if self.auto_learn and not self.model_host:
            raise ValueError("自动了解团队须写明模型主机名和模型名")
        self.private_chat_users = _clean_list(self.private_chat_users, "private_chat_users")
        if self.private_chat_users and not self.model_host:
            raise ValueError("私聊问答须写明模型主机名和模型名")
        self.task_groups = _clean_list(self.task_groups, "task_groups")
        if unknown := [g for g in self.task_groups if g not in self.model_groups]:
            raise ValueError(f"建任务的群须先允许发给模型: {unknown}")
        # 飞书任务可以转给群外的人看，等于带出了群里的事
        if guarded := [g for g in self.task_groups
                       if g in self.sensitive_groups or g in self.external_groups]:
            raise ValueError(f"敏感群和有外部人员的群不能建任务: {guarded}")
        self.meeting_groups = _clean_list(self.meeting_groups, "meeting_groups")
        if unknown := [g for g in self.meeting_groups if g not in self.model_groups]:
            raise ValueError(f"约会议的群须先允许发给模型: {unknown}")
        # 日程会离开群。有外部人员的群可以，但外部人员自己不能提，见 booking
        if sensitive := [g for g in self.meeting_groups if g in self.sensitive_groups]:
            raise ValueError(f"敏感群不能约会议: {sensitive}")
        self.file_groups = _clean_list(self.file_groups, "file_groups")
        if unknown := [g for g in self.file_groups if g not in self.model_groups]:
            raise ValueError(f"读文件的群须先允许发给模型: {unknown}")
        if external := [g for g in self.file_groups if g in self.external_groups]:
            raise ValueError(f"有外部人员的群不能读文件: {external}")
        self.search_host = _clean_host(self.search_host)
        self.search_groups = _clean_list(self.search_groups, "search_groups")
        if bool(self.search_groups) != bool(self.search_host):
            raise ValueError("可以上网搜索的群和搜索服务主机名须同时填写")
        if unknown := [g for g in self.search_groups if g not in self.model_groups]:
            raise ValueError(f"上网搜索的群须先允许发给模型: {unknown}")
        # 搜索词会离开公司
        if guarded := [g for g in self.search_groups
                       if g in self.sensitive_groups or g in self.external_groups]:
            raise ValueError(f"敏感群和有外部人员的群不能上网搜索: {guarded}")
        self.minutes_groups = _clean_list(self.minutes_groups, "minutes_groups")
        if unknown := [g for g in self.minutes_groups if g not in self.model_groups]:
            raise ValueError(f"整理会议纪要的群须先允许发给模型: {unknown}")
        if guarded := [g for g in self.minutes_groups
                       if g in self.sensitive_groups or g in self.external_groups]:
            raise ValueError(f"敏感群和有外部人员的群不能整理会议纪要: {guarded}")
        self.make_groups = _clean_list(self.make_groups, "make_groups")
        if unknown := [g for g in self.make_groups if g not in self.model_groups]:
            raise ValueError(f"做 PPT 和图片的群须先允许发给模型: {unknown}")
        # 文件很容易转给群外的人
        if guarded := [g for g in self.make_groups
                       if g in self.sensitive_groups or g in self.external_groups]:
            raise ValueError(f"敏感群和有外部人员的群不能做 PPT 和图片: {guarded}")
        self.memory_circles = _clean_circles(self.memory_circles)
        shared = [g for circle in self.memory_circles for g in circle]
        if unknown := [g for g in shared if g not in self.model_groups]:
            raise ValueError(f"互通记忆的群须先允许发给模型: {unknown}")
        if guarded := [g for g in shared if g in self.sensitive_groups or g in self.external_groups]:
            raise ValueError(f"敏感群和有外部人员的群不能互通记忆: {guarded}")
        check_types(self.approval_types)
        for item in self.approval_types:
            if not self.model_host:
                raise ValueError("使用飞书审批须写明模型主机名和模型名")
            if unknown := [g for g in item.groups if g not in self.model_groups]:
                raise ValueError(f"审批「{item.name}」的群须先允许发给模型: {unknown}")
            if guarded := [g for g in item.groups
                           if g in self.sensitive_groups or g in self.external_groups]:
                raise ValueError(f"敏感群和有外部人员的群不能使用审批「{item.name}」: {guarded}")
        check_mailboxes(self.mailboxes)
        if self.mailboxes and not self.model_host:
            raise ValueError("读邮箱须写明模型主机名和模型名")
        check_documents(self.documents)
        for doc in self.documents:
            if unknown := [g for g in doc.groups if g not in self.model_groups]:
                raise ValueError(f"资料「{doc.name}」的群须先允许发给模型: {unknown}")
            if external := [g for g in doc.groups if g in self.external_groups]:
                raise ValueError(f"有外部人员的群不能使用资料「{doc.name}」: {external}")
            # 写进资料的内容，能看资料的人都会看到，等于带出了敏感群
            if sensitive := [g for g in doc.write_groups if g in self.sensitive_groups]:
                raise ValueError(f"敏感群不能写资料「{doc.name}」: {sensitive}")
        self._check_exemptions()
        check_topics(self.confirm_topics)
        if self.confirm_topics and not self.model_host:
            raise ValueError("登记要先确认的话题须写明模型主机名和模型名")
        if own := [t.name for t in self.confirm_topics if t.confirmer == self.name]:
            raise ValueError(f"AI 同事 {self.name} 不能担任话题的确认人: {own}")

    def _check_exemptions(self) -> None:
        self.exemptions = _clean_exemptions(self.exemptions)
        writable = [g for doc in self.documents for g in doc.write_groups]
        for group, kinds in self.exemptions.items():
            if group in self.sensitive_groups or group in self.external_groups:
                raise ValueError(f"敏感群和有外部人员的群不能免逐条审批: {group}")
            if group not in self.model_groups:
                raise ValueError(f"免逐条审批的群须先允许发给模型: {group}")
            for kind, granted in ((TODO, self.task_groups), (REMINDER, self.task_groups),
                                  (MEETING, self.meeting_groups), (WRITE, writable)):
                if kind in kinds and group not in granted:
                    raise ValueError(f"群 {group} 没有授权相应的功能，不能给「{NAMES[kind]}」免审；"
                                     "收回功能时要一并收回免审")

    @property
    def sensitive_model_groups(self) -> list[str]:
        return [g for g in self.model_groups if g in self.sensitive_groups]

    def memory_peers(self, group_id: str) -> list[str]:
        """和这个群互通记忆的其他群。"""
        return list(dict.fromkeys(
            g for circle in self.memory_circles if group_id in circle for g in circle if g != group_id))

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "department": self.department,
            "supervisor": self.supervisor,
            "collaborators": list(self.collaborators),
            "scopes": list(self.scopes),
            "group_allowlist": list(self.group_allowlist),
            "sensitive_groups": list(self.sensitive_groups),
            "external_groups": list(self.external_groups),
            "department_approver": self.department_approver,
            "draft_approvers": list(self.draft_approvers),
            "allow_same_approver": self.allow_same_approver,
            "approver_ids": dict(self.approver_ids),
            "model_host": self.model_host,
            "model_name": self.model_name,
            "model_groups": list(self.model_groups),
            "allow_sensitive_model": self.allow_sensitive_model,
            "patrol_groups": list(self.patrol_groups),
            "auto_reply_groups": list(self.auto_reply_groups),
            "auto_learn": self.auto_learn,
            "private_chat_users": list(self.private_chat_users),
            "documents": [doc.to_dict() for doc in self.documents],
            # 没授权时不写，升级前发出的入职卡片不作废
            **({"task_groups": list(self.task_groups)} if self.task_groups else {}),
            **({"file_groups": list(self.file_groups)} if self.file_groups else {}),
            **({"meeting_groups": list(self.meeting_groups)} if self.meeting_groups else {}),
            **({"approval_types": [t.to_dict() for t in self.approval_types]} if self.approval_types else {}),
            **({"memory_circles": [list(c) for c in self.memory_circles]} if self.memory_circles else {}),
            **({"mailboxes": [m.to_dict() for m in self.mailboxes]} if self.mailboxes else {}),
            **({"exemptions": {g: list(k) for g, k in self.exemptions.items()}} if self.exemptions else {}),
            **({"search_host": self.search_host, "search_groups": list(self.search_groups)}
               if self.search_groups else {}),
            **({"minutes_groups": list(self.minutes_groups)} if self.minutes_groups else {}),
            **({"make_groups": list(self.make_groups)} if self.make_groups else {}),
            **({"confirm_topics": [t.to_dict() for t in self.confirm_topics]} if self.confirm_topics else {}),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CoworkerProfile":
        if not isinstance(data, dict):
            raise ValueError("档案数据必须是对象")
        return cls(
            name=data.get("name", ""),
            department=data.get("department", ""),
            supervisor=data.get("supervisor", ""),
            collaborators=data.get("collaborators", []),
            scopes=data.get("scopes", []),
            group_allowlist=data.get("group_allowlist", []),
            sensitive_groups=data.get("sensitive_groups", []),
            external_groups=data.get("external_groups", []),
            department_approver=data.get("department_approver", ""),
            draft_approvers=data.get("draft_approvers", []),
            allow_same_approver=data.get("allow_same_approver", False),
            approver_ids=data.get("approver_ids", {}),
            model_host=data.get("model_host", ""),
            model_name=data.get("model_name", ""),
            model_groups=data.get("model_groups", []),
            allow_sensitive_model=data.get("allow_sensitive_model", False),
            patrol_groups=data.get("patrol_groups", []),
            auto_reply_groups=data.get("auto_reply_groups", []),
            auto_learn=data.get("auto_learn", False),
            private_chat_users=data.get("private_chat_users", []),
            documents=[Document.create(d["name"], d["url"], d["groups"], d.get("write_groups", ()),
                                       d.get("askers", ()), d.get("own_column", ""))
                       for d in data.get("documents", [])],
            task_groups=data.get("task_groups", []),
            file_groups=data.get("file_groups", []),
            meeting_groups=data.get("meeting_groups", []),
            approval_types=[ApprovalType.from_dict(item) for item in data.get("approval_types", [])],
            memory_circles=data.get("memory_circles", []),
            mailboxes=[Mailbox.from_dict(item) for item in data.get("mailboxes", [])],
            exemptions=data.get("exemptions", {}),
            search_host=data.get("search_host", ""),
            search_groups=data.get("search_groups", []),
            minutes_groups=data.get("minutes_groups", []),
            make_groups=data.get("make_groups", []),
            confirm_topics=[Topic.from_dict(item) for item in data.get("confirm_topics", [])],
        )
