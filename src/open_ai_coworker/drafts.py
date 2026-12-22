"""回复草稿队列：AI 只起草，人工 approve 后才标记 sendable。

发送必须过草稿门 send_draft()：只发 sendable 草稿（pending /
rejected / 已 sent 一律拒绝，防重复发），发完标记 sent 并写审计。
平台发送由 im.IMAdapter 实现（如 feishu.FeishuAdapter）。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from .audit import AuditLog, utc_now_iso

PENDING = "pending"
SENDABLE = "sendable"
REJECTED = "rejected"
SENT = "sent"


class DraftQueue:
    def __init__(self, path: str | Path, audit: AuditLog | None = None):
        self.path = Path(path)
        self.audit = audit
        self._drafts: list[dict] = self._load()

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("草稿文件格式错误：应为列表")
        return data

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._drafts, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)

    def _find(self, draft_id: str) -> dict:
        for draft in self._drafts:
            if draft["id"] == draft_id:
                return draft
        raise KeyError(f"草稿不存在: {draft_id}")

    def add(self, content: str, group_id: str, created_by: str) -> dict:
        if not content.strip():
            raise ValueError("草稿内容不能为空")
        draft = {
            "id": uuid.uuid4().hex[:12],
            "content": content.strip(),
            "group_id": group_id,
            "created_by": created_by,
            "created_at": utc_now_iso(),
            "status": PENDING,
            "decided_by": None,
            "decided_at": None,
            "sent_by": None,
            "sent_at": None,
        }
        self._drafts.append(draft)
        self._save()
        if self.audit is not None:
            self.audit.append(created_by, "draft.add", draft["id"], f"group={group_id}")
        return draft

    def _decide(self, draft_id: str, actor: str, status: str, action: str) -> dict:
        draft = self._find(draft_id)
        if draft["status"] != PENDING:
            raise ValueError(f"草稿 {draft_id} 已是 {draft['status']}，不能再次裁决")
        draft["status"] = status
        draft["decided_by"] = actor
        draft["decided_at"] = utc_now_iso()
        self._save()
        if self.audit is not None:
            self.audit.append(actor, action, draft_id, f"group={draft['group_id']}")
        return draft

    def approve(self, draft_id: str, actor: str) -> dict:
        """人工批准：草稿变为 sendable，之后才允许经 send_draft 发送。"""
        return self._decide(draft_id, actor, SENDABLE, "draft.approve")

    def reject(self, draft_id: str, actor: str) -> dict:
        return self._decide(draft_id, actor, REJECTED, "draft.reject")

    def get(self, draft_id: str) -> dict:
        return dict(self._find(draft_id))

    def mark_sent(self, draft_id: str, actor: str, detail: str = "") -> dict:
        """发送成功后标记 sent。只有 sendable 可标记，防重复发。"""
        draft = self._find(draft_id)
        if draft["status"] != SENDABLE:
            raise ValueError(
                f"草稿 {draft_id} 状态为 {draft['status']}，只有 sendable 可发送"
            )
        draft["status"] = SENT
        draft["sent_by"] = actor
        draft["sent_at"] = utc_now_iso()
        self._save()
        if self.audit is not None:
            self.audit.append(
                actor, "draft.send", draft_id,
                detail or f"group={draft['group_id']}",
            )
        return draft

    def list(self, status: str | None = None) -> list[dict]:
        return [
            dict(d) for d in self._drafts if status is None or d["status"] == status
        ]


def send_draft(queue: DraftQueue, draft_id: str, adapter, actor: str = "coworker") -> dict:
    """草稿门：把一条已批准草稿经 IM 适配器发出。

    只有 status == "sendable" 才发送；pending / rejected / sent
    一律拒绝。发送抛错时草稿保持 sendable，可重试（注意：若平台
    已收到但响应丢失，重试可能重复发送，属已知边界）。
    成功后标记 sent 并写审计，返回更新后的草稿。
    """
    draft = queue.get(draft_id)
    if draft["status"] != SENDABLE:
        raise ValueError(
            f"草稿 {draft_id} 状态为 {draft['status']}，只有 sendable 可发送"
        )
    adapter.send_text(draft["group_id"], draft["content"])
    return queue.mark_sent(
        draft_id, actor, detail=f"group={draft['group_id']} via={adapter.name}"
    )
