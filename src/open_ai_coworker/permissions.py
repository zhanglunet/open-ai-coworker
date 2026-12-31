"""权限判定：群白名单、敏感群与外部群隔离、写操作审批、scope 检查。

默认策略：不在白名单的群不可读；群里的记忆只在来源群使用，
档案写明互通的群（memory_circles）除外；
外部群只使用该群自己的记忆，连未标注来源群的通用记忆也不用；
写操作默认需要人工审批，除非档案 scopes 含 "write:auto"。
被 @ 提问的回复另按群授权（auto_reply_groups），获授权的群不逐条审批；
私聊提问按人授权（private_chat_users），内容按提问人所在的群限定。
任务、会议、写资料和定时消息另按群、按种类免审（exemptions），见 authorize_exemption。
不逐条审批的回答，涉及档案登记的话题（confirm_topics）时仍要先经确认人批准，见 topics。
"""
from __future__ import annotations

from dataclasses import dataclass

from .approval_types import by_code, types_for
from .documents import Document, for_group, writable
from .exemption_rules import MEETING, NAMES, SCHEDULE, TIMER, WRITE
from .mailboxes import Mailbox
from .onboarding import AUTH_FEISHU, Onboarding
from .profile import CoworkerProfile
from .topics import needs_confirmation

WRITE_AUTO_SCOPE = "write:auto"
READ_GROUP_SCOPE = "read:group"
DRAFT_REPLY_SCOPE = "draft:reply"

# 巡检每次最多发给模型多少消息。审批卡片上写明，所以改大须让各实例重新审批
PATROL_LOOKBACK_DAYS = 4  # 周一也能看到上周五
PATROL_MAX_MESSAGES = 100
LEARN_LOOKBACK_DAYS = 30  # 第一次读一个群时往前读多久，同样写在审批卡片上


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    requires_approval: bool = False


class PermissionPolicy:
    def __init__(self, profile: CoworkerProfile):
        self.profile = profile

    def has_scope(self, scope: str) -> bool:
        return scope in self.profile.scopes

    def can_read_group(self, group_id: str) -> Decision:
        if group_id in self.profile.group_allowlist:
            return Decision(True, "群在白名单内")
        return Decision(False, f"群 {group_id} 不在白名单内")

    def is_sensitive_group(self, group_id: str) -> bool:
        return group_id in self.profile.sensitive_groups

    def is_external_group(self, group_id: str) -> bool:
        return group_id in self.profile.external_groups

    def can_use_memory_across_groups(
        self, source_group: str | None, target_group: str
    ) -> Decision:
        """source_group 沉淀的记忆能否在 target_group 使用；None 表示未标注来源群。

        提问人不一定在来源群里，所以记忆默认不出来源群；档案写明互通的群之间可以。
        要各群都能用的，录入时不标来源群。敏感群和外部群即使写进互通也不行。
        """
        decision = self.can_share_across_groups(source_group, target_group)
        if decision.allowed and source_group not in (None, target_group):
            if source_group in self.profile.memory_peers(target_group) and not self.is_external_group(source_group):
                return Decision(True, "档案写明这两个群互通记忆")
            return Decision(False, f"群 {source_group} 的记忆只在该群使用")
        return decision

    def can_share_across_groups(self, source_group: str | None, target_group: str) -> Decision:
        """普通内部群之间能否共用。上级批准过的做法按这条，记忆更严，见上。"""
        if source_group == target_group:
            return Decision(True, "同群使用")
        if self.is_external_group(target_group):
            return Decision(False, f"外部群 {target_group} 只使用该群自己的记忆")
        if source_group is None:
            return Decision(True, "未标注来源群，视为内部通用")
        if source_group not in self.profile.group_allowlist:
            # 移出白名单的群无从判断是否敏感，一律不外用
            return Decision(False, f"来源群 {source_group} 已不在白名单内，其记忆不外用")
        if self.is_sensitive_group(source_group):
            return Decision(False, f"敏感群 {source_group} 的记忆不跨群使用")
        if self.is_sensitive_group(target_group):
            return Decision(False, f"不向敏感群 {target_group} 注入其他群的记忆")
        return Decision(True, "普通群之间可以共用")

    def check_write(self, action: str, scope: str | None = None) -> Decision:
        """写操作判定。scope 给定时先查能力范围；默认需要人工审批。"""
        if scope is not None and not self.has_scope(scope):
            return Decision(False, f"档案 scopes 未声明 {scope}")
        if self.has_scope(WRITE_AUTO_SCOPE):
            return Decision(True, "档案声明 write:auto，免审批", requires_approval=False)
        return Decision(
            True,
            f"写操作 {action} 允许起草，发送/执行前需人工审批",
            requires_approval=True,
        )


def authorize_group_action(onboarding: Onboarding, group_id: str, scope: str) -> Decision:
    """群内动作（收消息/起草/发送）的统一闸门：在职 + scope + 群白名单。

    按调用时的档案判定：停用或移出白名单后，已批准的草稿也发不出去。
    """
    if not onboarding.is_active:
        return Decision(
            False, f"{onboarding.profile.name} 当前状态 {onboarding.status}，入职审批通过后才能工作"
        )
    policy = PermissionPolicy(onboarding.profile)
    if not policy.has_scope(scope):
        return Decision(False, f"档案 scopes 未声明 {scope}")
    return policy.can_read_group(group_id)


def check_external_mark(profile: CoworkerProfile, draft: dict) -> Decision:
    """群标为外部群之前起草的内容可能用到了内部记忆，标记之后不能再批准或发送。"""
    group_id = draft["group_id"]
    if group_id in profile.external_groups and not draft.get("external"):
        return Decision(False, f"草稿生成时群 {group_id} 还没有标为外部群，可能含内部信息，请重新起草")
    return Decision(True, "外部群标记一致")


def may_ask(profile: CoworkerProfile, document: Document, person: dict | None) -> bool:
    """此人能不能问这份资料。person 是名册里已生效的人员，查不到则为 None。"""
    if not document.askers:
        return True
    if person is None or person["name"] not in document.askers:
        return False
    # 启用飞书认证时固定了人员 ID，换过绑定的要重新走入职审批
    return not profile.approver_ids or profile.approver_ids.get(person["name"]) == person["id"]


def check_draft_documents(profile: CoworkerProfile, draft: dict) -> Decision:
    """起草时读过的资料，现在仍须登记给该群、提问人仍须能问；否则用到它的草稿不能再批准或发送。"""
    current = {doc.url: doc for doc in for_group(profile.documents, draft["group_id"])}
    for url in draft.get("documents", ()):
        if url not in current:
            return Decision(False, "起草时用到的资料已不再供该群使用，请重新起草")
        if not current[url].restricted:
            continue
        if not draft.get("answer_to"):
            return Decision(False, "起草时用到的资料现在限定了谁能问，不能发在群里，请重新提问")
        if not may_ask(profile, current[url], draft.get("answer_person")):
            return Decision(False, "提问人现在不能问起草时用到的资料")
        column = current[url].own_column
        if column and draft.get("own_columns", {}).get(url) != column:
            return Decision(False, "起草之后才限定只给本人的行，或换了人员列，请重新提问")
    return Decision(True, "资料授权有效")


def check_draft_files(profile: CoworkerProfile, draft: dict) -> Decision:
    """收回读文件的授权后，用到群文件的草稿不能再批准或发送。"""
    if draft.get("file_note") and draft["group_id"] not in profile.file_groups:
        return Decision(False, "起草时用到了群文件，现在已不能读该群的文件，请重新起草")
    return Decision(True, "读文件的授权有效")


def check_draft_search(profile: CoworkerProfile, draft: dict) -> Decision:
    """收回上网搜索的授权后，据此写的草稿不能再批准或发送。"""
    if draft.get("search_note") and draft["group_id"] not in profile.search_groups:
        return Decision(False, "起草时上网搜索过，现在已不能在该群上网搜索，请重新起草")
    return Decision(True, "上网搜索的授权有效")


def check_draft_minutes(profile: CoworkerProfile, draft: dict) -> Decision:
    """收回整理会议纪要的授权后，据此写的草稿不能再批准或发送。"""
    if draft.get("minutes_note") and draft["group_id"] not in profile.minutes_groups:
        return Decision(False, "起草时读过妙记，现在已不能在该群使用妙记，请重新起草")
    return Decision(True, "读妙记的授权有效")


def check_draft_memories(profile: CoworkerProfile, draft: dict) -> Decision:
    """收回互通后，用到别的群记忆的草稿不能再批准或发送。"""
    policy = PermissionPolicy(profile)
    if all(policy.can_use_memory_across_groups(group, draft["group_id"]).allowed
           for group in draft.get("memory_groups", ())):
        return Decision(True, "记忆的来源仍可使用")
    return Decision(False, "起草时用到了别的群的记忆，现在已不互通，请重新起草")


def check_draft_content(profile: CoworkerProfile, draft: dict) -> Decision:
    """草稿内容的来源，现在是否仍可以在该群使用。"""
    for check in (check_external_mark, check_draft_documents, check_draft_files, check_draft_search,
                  check_draft_minutes, check_draft_memories):
        decision = check(profile, draft)
        if not decision.allowed:
            return decision
    return Decision(True, "内容来源仍可使用")


def authorize_write(onboarding: Onboarding, group_id: str, url: str) -> Decision:
    """能否为该群提出、批准或执行对这份资料的写入。只看档案；每次写入另须逐条批准。

    scopes 里的 write:auto 和 auto_reply_groups 都不能免去逐条批准，只有 exemptions 可以。
    """
    for scope in (READ_GROUP_SCOPE, DRAFT_REPLY_SCOPE):
        decision = authorize_group_action(onboarding, group_id, scope)
        if not decision.allowed:
            return decision
    profile = onboarding.profile
    if group_id in profile.sensitive_groups or group_id in profile.external_groups:
        return Decision(False, "敏感群和有外部人员的群不能写资料")
    if url not in [doc.url for doc in writable(profile.documents, group_id)]:
        return Decision(False, "档案没有授权在该群写这份资料")
    return Decision(True, "档案已授权提出写入", requires_approval=True)


def authorize_todo(onboarding: Onboarding, group_id: str) -> Decision:
    """能否为该群提出、批准、建立或跟进飞书任务。只看档案；每个任务、每条提醒另须逐条批准。

    scopes 里的 write:auto 和 auto_reply_groups 都不能免去逐条批准，只有 exemptions 可以。
    """
    return _authorize_request(onboarding, group_id, onboarding.profile.task_groups, "建任务")


def authorize_meeting(onboarding: Onboarding, group_id: str) -> Decision:
    """能否为该群查忙闲，提出、批准或执行约会议、改期和取消。只看档案；写日历另须逐条批准。

    scopes 里的 write:auto 和 auto_reply_groups 都不能免去逐条批准，只有 exemptions 可以。
    """
    # 有外部人员的群也可以：提出人须是本公司的人，由 booking 向飞书核对
    return _authorize_request(onboarding, group_id, onboarding.profile.meeting_groups, "约会议", external_ok=True)


def authorize_scheduling(onboarding: Onboarding, group_id: str) -> Decision:
    """能否在该群提出、批准定时消息，以及到点照发批准过的固定内容。获准把消息发给模型的群都可以提，
    和「记住」一样不另外授权：每一条都由直属上级批准才设上，开了定时消息免审的群除外（见 exemptions）。"""
    return _authorize_request(onboarding, group_id, onboarding.profile.model_groups, "设定时消息")


def authorize_making(onboarding: Onboarding, group_id: str) -> Decision:
    """能否在该群提出做 PPT 和信息图。每一份仍须直属上级看过文件再批准，才发到群里。"""
    return _authorize_request(onboarding, group_id, onboarding.profile.make_groups, "做 PPT 和图片")


def authorize_search(onboarding: Onboarding, group_id: str, host: str = "") -> Decision:
    """能否把该群提问人写的搜索词发给搜索服务。host 给定时另核对是不是档案授权的那一家。"""
    decision = _authorize_request(onboarding, group_id, onboarding.profile.search_groups, "上网搜索")
    if decision.allowed and host and host != onboarding.profile.search_host:
        return Decision(False, "搜索服务与档案授权的不一致")
    return decision


def authorize_minutes(onboarding: Onboarding, group_id: str) -> Decision:
    """能否在该群读妙记、整理结论和待办。只看档案；提问人是不是妙记的所有者由 minutes 向飞书核对。"""
    return _authorize_request(onboarding, group_id, onboarding.profile.minutes_groups, "整理会议纪要")


def authorize_filing(onboarding: Onboarding, group_id: str, code: str = "") -> Decision:
    """能否在该群查审批进度、代拟审批单。code 给定时须是登记给该群的那种审批。

    提交另须申请人本人在卡片上确认；write:auto、auto_reply_groups 和直属上级的批准都不能代替。
    """
    types = types_for(onboarding.profile.approval_types, group_id)
    if code and code not in [t.code for t in types]:
        return Decision(False, "档案没有授权在该群使用这种审批")
    return _authorize_request(onboarding, group_id, [group_id] if types else [], "查审批、代拟审批单")


def authorize_precheck(onboarding: Onboarding, code: str, host: str = "", model: str = "") -> Decision:
    """能否预审这种审批。host、model 给定时另核对是不是档案授权的模型服务。

    只授权读审批单、把内容发给模型、把意见私聊给审批人；没有任何授权能让它同意或拒绝。
    """
    profile = onboarding.profile
    if not onboarding.is_active:
        return Decision(False, f"{profile.name} 当前状态 {onboarding.status}，入职审批通过后才能工作")
    if not PermissionPolicy(profile).has_scope(DRAFT_REPLY_SCOPE):
        return Decision(False, f"档案 scopes 未声明 {DRAFT_REPLY_SCOPE}")
    item = by_code(profile.approval_types, code)
    if item is None or not item.checks:
        return Decision(False, "档案没有授权预审这种审批")
    if host and (host, model) != (profile.model_host, profile.model_name):
        return Decision(False, "配置的模型服务与档案授权的不一致")
    return Decision(True, "档案已授权预审")


def _authorize_request(
    onboarding: Onboarding, group_id: str, granted: list[str], what: str, external_ok: bool = False,
) -> Decision:
    for scope in (READ_GROUP_SCOPE, DRAFT_REPLY_SCOPE):
        decision = authorize_group_action(onboarding, group_id, scope)
        if not decision.allowed:
            return decision
    profile = onboarding.profile
    if group_id in profile.sensitive_groups:
        return Decision(False, f"敏感群不能{what}")
    if group_id in profile.external_groups and not external_ok:
        return Decision(False, f"有外部人员的群不能{what}")
    if group_id not in granted:
        return Decision(False, f"档案没有授权在该群{what}")
    return Decision(True, f"档案已授权在该群{what}", requires_approval=True)


def authorize_draft(onboarding: Onboarding, draft: dict) -> Decision:
    """能否批准或发送这条草稿。"""
    decision = authorize_group_action(onboarding, draft["group_id"], DRAFT_REPLY_SCOPE)
    return check_draft_content(onboarding.profile, draft) if decision.allowed else decision


def authorize_auto_reply(onboarding: Onboarding, draft: dict) -> Decision:
    """能否不经逐条审批就发送：只限在获授权的群里，由 AI 同事自己起草、回复群成员提问的草稿。

    定时任务、巡检和任务网的草稿，以及会 @ 人的草稿，一律逐条审批。
    """
    decision = authorize_draft(onboarding, draft)
    if not decision.allowed:
        return decision
    profile = onboarding.profile
    if draft["group_id"] not in profile.auto_reply_groups:
        return Decision(False, f"档案未授权在群 {draft['group_id']} 直接回复")
    source = draft.get("reply_to") or ""
    if not source or source.startswith("task:") or draft.get("run_id"):
        return Decision(False, "只有回复群成员提问才能免逐条审批")
    if draft["created_by"] != profile.name or draft.get("allow_mentions"):
        return Decision(False, "人工录入或会 @ 人的草稿须逐条审批")
    if draft.get("minutes_note"):  # 会上的话未必适合全群看，自动转写也常认错人
        return Decision(False, "根据妙记写的回复须逐条审批")
    if needs_confirmation(profile, draft):
        return Decision(False, "涉及要先确认的话题，或没有按现在的话题核对过，须先经确认")
    return Decision(True, "档案已授权在该群直接回复")


def authorize_exemption(onboarding: Onboarding, group_id: str, kind: str, item: dict | None = None) -> Decision:
    """档案是否让该群的这种操作免逐条审批。操作本身须仍有授权。

    item 是提议或草稿，给定时另核对它本身的授权。暂停、内容和每日上限见 exemptions。
    """
    profile = onboarding.profile
    if group_id in profile.sensitive_groups or group_id in profile.external_groups:
        return Decision(False, "敏感群和有外部人员的群不能免逐条审批")
    if (SCHEDULE if kind == TIMER else kind) not in profile.exemptions.get(group_id, ()):
        return Decision(False, f"档案没有授权该群的{NAMES[kind]}免逐条审批")
    if kind == MEETING:
        return authorize_meeting(onboarding, group_id)
    if kind == TIMER:
        return authorize_scheduling(onboarding, group_id)
    if kind == WRITE:
        return (authorize_write(onboarding, group_id, item["url"]) if item is not None
                else authorize_group_action(onboarding, group_id, DRAFT_REPLY_SCOPE))
    if kind == SCHEDULE:
        if item is not None and item["created_by"] != profile.name:
            return Decision(False, "人工录入的草稿须逐条审批")
        return (authorize_draft(onboarding, item) if item is not None
                else authorize_group_action(onboarding, group_id, DRAFT_REPLY_SCOPE))
    return authorize_todo(onboarding, group_id)


def private_chat_groups(profile: CoworkerProfile) -> list[str]:
    """内容可以用来回答私聊的群。敏感群、外部群的内容不出本群。提问人在不在群里另查。"""
    return [g for g in profile.model_groups
            if g not in profile.sensitive_groups and g not in profile.external_groups]


def authorize_private_chat(onboarding: Onboarding, person: dict | None) -> Decision:
    """能否回答此人的私聊提问。person 是名册里已生效的人员，查不到则为 None。"""
    profile = onboarding.profile
    if not onboarding.is_active:
        return Decision(False, f"{profile.name} 当前状态 {onboarding.status}，入职审批通过后才能工作")
    policy = PermissionPolicy(profile)
    for scope in (READ_GROUP_SCOPE, DRAFT_REPLY_SCOPE):
        if not policy.has_scope(scope):
            return Decision(False, f"档案 scopes 未声明 {scope}")
    if person is None or person["name"] not in profile.private_chat_users:
        return Decision(False, "档案未授权此人私聊提问")
    if (onboarding.auth_mode == AUTH_FEISHU
            and profile.approver_ids.get(person["name"]) != person["id"]):
        return Decision(False, f"{person['name']} 换过绑定，须重新走入职审批")
    return Decision(True, "档案已授权私聊提问")


def readable_mailboxes(onboarding: Onboarding, person: dict | None) -> list[Mailbox]:
    """此人现在能问的邮箱。person 是名册里已生效的人员，查不到则为 None。"""
    profile = onboarding.profile
    policy = PermissionPolicy(profile)
    if person is None or not onboarding.is_active or not all(
            policy.has_scope(scope) for scope in (READ_GROUP_SCOPE, DRAFT_REPLY_SCOPE)):
        return []
    if onboarding.auth_mode == AUTH_FEISHU and profile.approver_ids.get(person["name"]) != person["id"]:
        return []  # 换过绑定，须重新走入职审批
    return [m for m in profile.mailboxes if person["name"] in m.readers]


def authorize_mail(onboarding: Onboarding, person: dict | None, name: str, host: str, model: str) -> Decision:
    """能否把这个邮箱的一封邮件发给模型，概括或拟回信给此人看。没有任何授权能让它发信。"""
    if name not in [m.name for m in readable_mailboxes(onboarding, person)]:
        return Decision(False, "档案没有授权你查这个邮箱")
    if (host, model) != (onboarding.profile.model_host, onboarding.profile.model_name):
        return Decision(False, "配置的模型服务与档案授权的不一致")
    return Decision(True, "档案已授权读这个邮箱")


def authorize_private_reply(
    onboarding: Onboarding, person: dict | None, draft: dict
) -> Decision:
    """这条草稿能否发给私聊提问的人。涉及要先确认的话题时，另须有人批准（见 authorize_private_auto）。"""
    decision = authorize_private_chat(onboarding, person)
    if not decision.allowed:
        return decision
    if draft.get("private_to") != person["id"] or not draft.get("reply_to"):
        return Decision(False, "只能回复本人的私聊提问")
    if draft["created_by"] != onboarding.profile.name or draft.get("allow_mentions"):
        return Decision(False, "人工录入或会 @ 人的草稿不能直接回复")
    if not set(draft["source_groups"]) <= set(private_chat_groups(onboarding.profile)):
        return Decision(False, "起草时用到的群已不能用于私聊")
    return decision


def authorize_private_auto(onboarding: Onboarding, person: dict | None, draft: dict) -> Decision:
    """能否不经任何人批准，就把这条草稿发给私聊提问的人。"""
    decision = authorize_private_reply(onboarding, person, draft)
    if decision.allowed and needs_confirmation(onboarding.profile, draft):
        return Decision(False, "涉及要先确认的话题，或没有按现在的话题核对过，须先经确认")
    return decision


def authorize_model_use(
    onboarding: Onboarding, group_id: str, host: str, model: str
) -> Decision:
    """能否把该群内容发给模型：须能读、能起草，且档案授权了该群外发。

    host / model 是运行时实际要用的，与档案不一致就拒绝，防止只改
    环境变量就把数据发到别处。
    """
    for scope in (READ_GROUP_SCOPE, DRAFT_REPLY_SCOPE):
        decision = authorize_group_action(onboarding, group_id, scope)
        if not decision.allowed:
            return decision
    profile = onboarding.profile
    if group_id not in profile.model_groups:
        return Decision(False, f"档案未授权把群 {group_id} 的消息发给模型")
    if (host, model) != (profile.model_host, profile.model_name):
        return Decision(False, "配置的模型服务与档案授权的不一致")
    return Decision(True, "档案已授权外发")


def authorize_patrol(onboarding: Onboarding, group_id: str, host: str, model: str) -> Decision:
    """能否巡检该群：须能把该群消息发给模型，且档案单独授权了巡检。"""
    decision = authorize_model_use(onboarding, group_id, host, model)
    if decision.allowed and group_id not in onboarding.profile.patrol_groups:
        return Decision(False, f"档案未授权巡检群 {group_id}")
    return decision


def authorize_learning(onboarding: Onboarding, group_id: str, host: str, model: str) -> Decision:
    """能否自动读取该群来了解团队，以及能否使用读到的内容。"""
    decision = authorize_model_use(onboarding, group_id, host, model)
    if not decision.allowed:
        return decision
    if not onboarding.profile.auto_learn:
        return Decision(False, "档案未授权自动了解团队")
    if group_id in onboarding.profile.external_groups:
        return Decision(False, f"群 {group_id} 有外部人员，不自动读取")
    return decision
