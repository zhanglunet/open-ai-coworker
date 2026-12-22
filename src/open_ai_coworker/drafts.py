"""回复草稿队列：AI 只起草，人工 approve 后才标记 sendable。

本期不真正发送到飞书。FeishuAdapter 是接口桩：接通时在
read_messages / send_message 处调用 lark-cli（或飞书开放平台 API），
且 send_message 只应发送 status == "sendable" 的草稿。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from .audit import AuditLog, utc_now_iso

PENDING = "pending"
SENDABLE = "sendable"
REJECTED = "rejected"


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
        """人工批准：草稿变为 sendable（本期仅标记，不发送）。"""
        return self._decide(draft_id, actor, SENDABLE, "draft.approve")

    def reject(self, draft_id: str, actor: str) -> dict:
        return self._decide(draft_id, actor, REJECTED, "draft.reject")

    def list(self, status: str | None = None) -> list[dict]:
        return [
            dict(d) for d in self._drafts if status is None or d["status"] == status
        ]


class FeishuAdapter:
    """飞书接入接口桩（本期未接通，如实标注）。

    接通方式（后续期）：read_messages 调 lark-cli 读群消息（bot 身份，
    只读白名单群）；send_message 调 lark-cli 以 bot 身份发送，
    且只发送 DraftQueue 中 status == "sendable" 的草稿。
    """

    def read_messages(self, group_id: str, limit: int = 50) -> list[dict]:
        raise NotImplementedError(
            "飞书读取未接通：后续在此处调用 lark-cli 读白名单群消息"
        )

    def send_message(self, group_id: str, content: str) -> dict:
        raise NotImplementedError(
            "飞书发送未接通：后续在此处调用 lark-cli 发送已批准（sendable）草稿"
        )
