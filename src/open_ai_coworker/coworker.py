"""AI 同事状态文件 coworker.json 的读写与认证模式切换。

全局加锁顺序：approvals → coworker → 发送锁 → drafts，不得反向；
群里提出的记忆为 approvals → coworker → proposals → memory；
工作要求为 approvals → coworker → requirements。
"""
from __future__ import annotations

import json
from pathlib import Path

from .audit import AuditLog
from .drafts import DraftQueue
from .onboarding import AUTH_FEISHU, AUTH_LOCAL, DRAFT, Onboarding
from .people import PeopleStore
from .profile import CoworkerProfile
from .requirements import RequirementStore
from .storage import file_lock, write_json


def pin_approvers(profile: CoworkerProfile, people: PeopleStore) -> None:
    """把档案里各审批人的姓名固定为名册人员 ID（写入 profile.approver_ids）。

    固定之后按 ID 认人：审批人换账号须重新固定并重新走入职审批，
    不能靠停用后用同名绑定新账号来悄悄换人。
    """
    if not profile.department_approver:
        raise ValueError("档案缺少部门审批人，先用 init --force --department-approver 补上")
    names = [profile.supervisor, profile.department_approver, *profile.draft_approvers]
    if profile.name in names:
        raise ValueError(f"AI 同事 {profile.name} 不能担任审批人")
    found = {name: people.find_active(name=name) for name in names}
    missing = [name for name, person in found.items() if person is None]
    if missing:
        raise ValueError(f"以下审批人尚未绑定飞书账号：{missing}，先运行 people invite")
    profile.approver_ids = {name: person["id"] for name, person in found.items()}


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
