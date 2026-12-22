"""入职状态机：draft → pending_supervisor → pending_department → active，可 suspended。

每次迁移写审计；非法迁移抛 InvalidTransition。
"""
from __future__ import annotations

from .audit import AuditLog
from .profile import CoworkerProfile

DRAFT = "draft"
PENDING_SUPERVISOR = "pending_supervisor"
PENDING_DEPARTMENT = "pending_department"
ACTIVE = "active"
SUSPENDED = "suspended"

# action -> (允许的源状态集合, 目标状态)
TRANSITIONS: dict[str, tuple[frozenset, str]] = {
    "submit": (frozenset({DRAFT}), PENDING_SUPERVISOR),
    "approve_supervisor": (frozenset({PENDING_SUPERVISOR}), PENDING_DEPARTMENT),
    "approve_department": (frozenset({PENDING_DEPARTMENT}), ACTIVE),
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
    ):
        if status not in {DRAFT, PENDING_SUPERVISOR, PENDING_DEPARTMENT, ACTIVE, SUSPENDED}:
            raise ValueError(f"未知状态: {status}")
        self.profile = profile
        self.audit = audit
        self.status = status

    def _transition(self, action: str, actor: str) -> str:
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
            )
        return self.status

    def submit(self, actor: str) -> str:
        return self._transition("submit", actor)

    def approve_supervisor(self, actor: str) -> str:
        if actor != self.profile.supervisor:
            raise InvalidTransition(
                f"直属上级审批只能由 {self.profile.supervisor} 执行，收到 {actor}"
            )
        return self._transition("approve_supervisor", actor)

    def approve_department(self, actor: str) -> str:
        return self._transition("approve_department", actor)

    def suspend(self, actor: str) -> str:
        return self._transition("suspend", actor)

    def reinstate(self, actor: str) -> str:
        """停用后恢复须重新走入职审批（回到 draft）。"""
        return self._transition("reinstate", actor)

    @property
    def is_active(self) -> bool:
        return self.status == ACTIVE
