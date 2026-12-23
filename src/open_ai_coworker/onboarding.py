"""入职状态机：draft → pending_supervisor → pending_department → active，可 suspended。

审批被拒绝时回到 draft。auth_mode 为 feishu 时，两道审批只接受
已认证的身份（来自飞书卡片回调），自报姓名一律拒绝。

每次迁移写审计；非法迁移抛 InvalidTransition。
"""
from __future__ import annotations

import secrets

from .audit import VERIFIED, AuditLog
from .profile import CoworkerProfile

DRAFT = "draft"
PENDING_SUPERVISOR = "pending_supervisor"
PENDING_DEPARTMENT = "pending_department"
ACTIVE = "active"
SUSPENDED = "suspended"

AUTH_LOCAL = "local"  # 操作人身份自报，仅供本地试用
AUTH_FEISHU = "feishu"  # 审批只接受飞书卡片

# action -> (允许的源状态集合, 目标状态)
TRANSITIONS: dict[str, tuple[frozenset, str]] = {
    "submit": (frozenset({DRAFT}), PENDING_SUPERVISOR),
    "approve_supervisor": (frozenset({PENDING_SUPERVISOR}), PENDING_DEPARTMENT),
    "approve_department": (frozenset({PENDING_DEPARTMENT}), ACTIVE),
    "reject": (frozenset({PENDING_SUPERVISOR, PENDING_DEPARTMENT}), DRAFT),
    "suspend": (frozenset({ACTIVE, PENDING_SUPERVISOR, PENDING_DEPARTMENT}), SUSPENDED),
    "reinstate": (frozenset({SUSPENDED}), DRAFT),
}


class InvalidTransition(Exception):
    """非法状态迁移。"""


class Onboarding:
    """一个 AI 同事的入职流程。actor 为操作人标识（审批人/管理员）。"""

    def __init__(
        self,
        profile: CoworkerProfile,
        audit: AuditLog | None = None,
        status: str = DRAFT,
        auth_mode: str = AUTH_LOCAL,
        round_id: str = "",
    ):
        if status not in {DRAFT, PENDING_SUPERVISOR, PENDING_DEPARTMENT, ACTIVE, SUSPENDED}:
            raise ValueError(f"未知状态: {status}")
        if auth_mode not in (AUTH_LOCAL, AUTH_FEISHU):
            raise ValueError(f"未知认证模式: {auth_mode}")
        self.auth_mode = auth_mode
        self.round_id = round_id  # 每次提交入职更新，用来区分新旧卡片
        self.profile = profile
        self.audit = audit
        self.status = status

    def _transition(self, action: str, actor: str, **identity) -> str:
        allowed, target = TRANSITIONS[action]
        if self.status not in allowed:
            raise InvalidTransition(
                f"不能在状态 {self.status} 执行 {action}（允许源状态: {sorted(allowed)}）"
            )
        previous = self.status
        self.status = target
        if self.audit is not None:
            self.audit.append(
                actor=actor,
                action=f"onboard.{action}",
                target=self.profile.name,
                detail=f"{previous} -> {target}",
                **identity,
            )
        return self.status

    def submit(self, actor: str) -> str:
        status = self._transition("submit", actor)
        self.round_id = secrets.token_hex(8)
        return status

    def _require_verified(self, identity: dict) -> None:
        if self.auth_mode == AUTH_FEISHU and identity.get("auth") != VERIFIED:
            raise InvalidTransition("已启用飞书认证，入职审批只能由审批人在飞书卡片上操作")

    def approve_supervisor(self, actor: str, **identity) -> str:
        self._require_verified(identity)
        if actor != self.profile.supervisor:
            raise InvalidTransition(
                f"直属上级审批只能由 {self.profile.supervisor} 执行，收到 {actor}"
            )
        return self._transition("approve_supervisor", actor, **identity)

    def approve_department(self, actor: str, **identity) -> str:
        self._require_verified(identity)
        expected = self.profile.department_approver
        if expected and actor != expected:
            raise InvalidTransition(f"部门审批只能由 {expected} 执行，收到 {actor}")
        return self._transition("approve_department", actor, **identity)

    def reject(self, actor: str, **identity) -> str:
        """审批人拒绝：回到 draft，修改后可重新提交。"""
        self._require_verified(identity)
        return self._transition("reject", actor, **identity)

    def suspend(self, actor: str) -> str:
        return self._transition("suspend", actor)

    def reinstate(self, actor: str) -> str:
        """停用后恢复须重新走入职审批（回到 draft）。"""
        return self._transition("reinstate", actor)

    @property
    def is_active(self) -> bool:
        return self.status == ACTIVE
