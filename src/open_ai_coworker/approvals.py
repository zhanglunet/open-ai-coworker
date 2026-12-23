"""草稿的卡片审批：审批请求的创建、投递与裁决（方案见 docs/AUTH-DESIGN.md）。

审批人身份来自飞书回调的 open_id，不接受任何人自报姓名。点击时
在锁内重新核对：点击人、有效期、草稿内容、AI 同事是否仍可发送。
每个请求只能处理一次，重复点击或重复推送不会重复生效。

加锁顺序固定为 approvals → drafts，避免死锁。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .drafts import PENDING as DRAFT_PENDING
from .drafts import DraftQueue
from .onboarding import Onboarding
from .people import PeopleStore
from .permissions import DRAFT_REPLY_SCOPE, authorize_group_action
from .storage import file_lock, write_json

APPROVE = "approve"
REJECT = "reject"

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
VOID = "void"  # 未送达、被新请求取代或草稿已另行处理

REQUEST_TTL_SECONDS = 24 * 3600


def draft_digest(draft: dict) -> str:
    """审批所针对内容的摘要：目标群、正文、起草人任一变化都会不同。"""
    content = [draft["group_id"], draft["content"], draft["created_by"]]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Outcome:
    """一次点击的处理结果。decided 为真才表示裁决生效。"""

    message: str
    decided: bool = False
    request: dict | None = None
    draft: dict | None = None

    @property
    def approved(self) -> bool:
        return self.decided and self.request["status"] == APPROVED


class DraftApprovals:
    def __init__(
        self,
        path: str | Path,
        drafts: DraftQueue,
        people: PeopleStore,
        load_onboarding: Callable[[], Onboarding],
        audit: AuditLog,
        clock: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self.drafts = drafts
        self.people = people
        self.load_onboarding = load_onboarding
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("审批请求文件格式错误：应为列表")
        return data

    def list(self) -> list[dict]:
        return self._load()

    def _check_approver(self, person: dict, draft: dict, onboarding: Onboarding) -> None:
        profile = onboarding.profile
        if person["name"] != profile.supervisor:
            raise ValueError(f"{person['name']} 不是当前直属上级")
        if person["name"] in (draft["created_by"].strip(), profile.name):
            raise ValueError(f"起草人 {person['name']} 不能批准自己的草稿")

    def create(self, draft_id: str, actor: str) -> tuple[dict, dict, dict]:
        """为待审草稿创建请求，返回 (请求, 草稿, 审批人)。

        同一草稿的旧请求随之作废，因此可用来重发卡片。
        """
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with file_lock(self.path):
            draft = self.drafts.get(draft_id)
            if draft["status"] != DRAFT_PENDING:
                raise ValueError(f"草稿 {draft_id} 已是 {draft['status']}，无需审批")
            onboarding = self.load_onboarding()
            decision = authorize_group_action(onboarding, draft["group_id"], DRAFT_REPLY_SCOPE)
            if not decision.allowed:
                raise ValueError(decision.reason)
            supervisor = onboarding.profile.supervisor
            approver = self.people.find_active(name=supervisor)
            if approver is None:
                raise ValueError(f"直属上级 {supervisor} 尚未绑定飞书账号，先运行 people invite")
            self._check_approver(approver, draft, onboarding)
            requests = self._load()
            for old in requests:
                if old["draft_id"] == draft_id and old["status"] == PENDING:
                    old["status"] = VOID
            request = {
                "id": secrets.token_urlsafe(16),
                "draft_id": draft_id,
                "digest": draft_digest(draft),
                "approver_id": approver["id"],
                "created_at": utc_now_iso(),
                "expires_at": self._clock() + REQUEST_TTL_SECONDS,
                "status": PENDING,
                "decided_at": None,
            }
            requests.append(request)
            write_json(self.path, requests)
        self.audit.append(
            actor, "approval.request", draft_id,
            f"approver={approver['name']}", request_id=request["id"],
        )
        return request, draft, approver

    def void(self, request_id: str) -> None:
        """作废未处理的请求（卡片未送达时）。"""
        with file_lock(self.path):
            requests = self._load()
            for request in requests:
                if request["id"] == request_id and request["status"] == PENDING:
                    request["status"] = VOID
                    write_json(self.path, requests)

    def decide(self, request_id: str, decision: str, open_id: str, event_id: str = "") -> Outcome:
        """处理一次卡片点击。open_id 必须来自已校验的飞书回调。"""
        person = self.people.find_active(open_id=open_id) if open_id else None
        identity = {
            "via": "feishu_card", "auth": VERIFIED, "event_id": event_id,
            "actor_id": person["id"] if person else "",
        }
        with file_lock(self.path):
            requests = self._load()
            request = next((r for r in requests if r["id"] == request_id), None)
            if request is None or decision not in (APPROVE, REJECT):
                return Outcome("审批请求无效")
            identity["request_id"] = request_id
            if person is None or person["id"] != request["approver_id"]:
                self.audit.append(
                    person["name"] if person else open_id or "unknown",
                    "approval.denied", request["draft_id"], "点击人不是该请求的审批人", **identity,
                )
                return Outcome("你不是这条草稿的审批人")
            if request["status"] != PENDING:
                return Outcome(
                    {APPROVED: "已批准过，无需重复操作", REJECTED: "已拒绝过，无需重复操作"}.get(
                        request["status"], "这张卡片已作废，请以最新卡片为准"
                    )
                )
            if self._clock() >= request["expires_at"]:
                return Outcome("审批请求已过期，请重新发起")
            try:
                draft = self.drafts.get(request["draft_id"])
                if draft["status"] != DRAFT_PENDING:
                    request["status"] = VOID
                    write_json(self.path, requests)
                    return Outcome(f"草稿已是 {draft['status']}，本次点击未生效")
                if draft_digest(draft) != request["digest"]:
                    raise ValueError("草稿内容与卡片不一致，请重新发起审批")
                onboarding = self.load_onboarding()
                self._check_approver(person, draft, onboarding)
                if decision == APPROVE:
                    allowed = authorize_group_action(
                        onboarding, draft["group_id"], DRAFT_REPLY_SCOPE
                    )
                    if not allowed.allowed:
                        raise ValueError(allowed.reason)
                    draft = self.drafts.approve(draft["id"], person["name"], **identity)
                else:
                    draft = self.drafts.reject(draft["id"], person["name"], **identity)
            except (ValueError, KeyError) as exc:
                reason = str(exc.args[0]) if exc.args else "未知原因"
                self.audit.append(
                    person["name"], "approval.denied", request["draft_id"], reason, **identity
                )
                return Outcome(f"未生效：{reason}")
            request["status"] = APPROVED if decision == APPROVE else REJECTED
            request["decided_at"] = utc_now_iso()
            write_json(self.path, requests)
        return Outcome(
            "已批准" if decision == APPROVE else "已拒绝",
            decided=True, request=request, draft=draft,
        )
