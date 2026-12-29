"""工作要求：直属上级写给 AI 同事的做事方式（语气、格式、侧重点等），起草时按它来。

整份替换，不逐条增减；旧版本保留可查。只有直属上级能让新版本生效：
local 模式在命令行自报姓名，飞书认证模式须本人点卡片（见 approvals）。
不改变权限边界，所以改动后不用重新入职审批。

可能写有内部信息，因此不用于外部群（见 drafting）。
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from .audit import VERIFIED, AuditLog, utc_now_iso
from .im import strip_mentions
from .storage import file_lock, write_json

PENDING = "pending"
ACTIVE = "active"
REJECTED = "rejected"
SUPERSEDED = "superseded"

MAX_CONTENT_CHARS = 1000

SHOW = "show"
SET = "set"
CLEAR = "clear"

_SET_COMMAND = re.compile(r"(?:修改|更新)?工作要求\s*[:：](.*)", re.DOTALL)


def parse_command(text: str) -> tuple[str, str] | None:
    """识别私聊里的固定说法，返回 (动作, 内容)；不是则返回 None。"""
    text = text.strip()
    if text in ("工作要求", "查看工作要求"):
        return SHOW, ""
    if text == "清空工作要求":
        return CLEAR, ""
    match = _SET_COMMAND.fullmatch(text)
    return (SET, match[1].strip()) if match else None


class RequirementStore:
    """全部版本存一个文件。至多一版生效、一版待确认；内容为空表示已清空。"""

    def __init__(self, path: str | Path, audit: AuditLog):
        self.path = Path(path)
        self.audit = audit

    def list(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("工作要求文件格式错误：应为列表")
        return data

    def _latest(self, status: str) -> dict | None:
        return next((v for v in reversed(self.list()) if v["status"] == status), None)

    def current(self) -> dict | None:
        return self._latest(ACTIVE)

    def pending(self) -> dict | None:
        return self._latest(PENDING)

    def text(self) -> str:
        """现行的工作要求正文；没有则为空串。"""
        current = self.current()
        return current["content"] if current else ""

    def get(self, version_id: str) -> dict:
        for version in self.list():
            if version["id"] == version_id:
                return version
        raise KeyError(f"工作要求不存在: {version_id}")

    @staticmethod
    def _retire(versions: list[dict], *statuses: str) -> None:
        for version in versions:
            if version["status"] in statuses:
                version["status"] = SUPERSEDED

    def _add(
        self, content: str, actor: str, status: str, action: str, message_id: str = "", **identity
    ) -> dict:
        content = strip_mentions(content).strip()
        if not actor.strip():
            raise ValueError("操作人不能为空")
        if len(content) > MAX_CONTENT_CHARS:
            raise ValueError(f"工作要求超过 {MAX_CONTENT_CHARS} 字")
        with file_lock(self.path):
            versions = self.list()
            if message_id:
                for old in versions:
                    if old["message_id"] == message_id:  # 平台重复推送
                        return old
            self._retire(versions, PENDING, *([ACTIVE] if status == ACTIVE else []))
            version = {
                "id": uuid.uuid4().hex[:12],
                "content": content,
                "created_by": actor,
                "created_at": utc_now_iso(),
                "message_id": message_id,
                "status": status,
                "decided_by": actor if status == ACTIVE else None,
                "decided_at": utc_now_iso() if status == ACTIVE else None,
                "verified": status == ACTIVE and identity.get("auth") == VERIFIED,
            }
            versions.append(version)
            write_json(self.path, versions)
        self.audit.append(actor, action, version["id"], f"chars={len(content)}", **identity)
        return version

    def set(self, content: str, actor: str) -> dict:
        """直接生效。仅供 local 模式，调用方须先核对 actor 是直属上级。"""
        return self._add(content, actor, ACTIVE, "requirements.set")

    def adopt(self, key: str, content: str, actor: str, **identity) -> dict:
        """写入一版已经批准的导入内容，一步生效，不留待确认的中间状态。同一个 key 只写一次。"""
        return self._add(content, actor, ACTIVE, "requirements.approve", key, **identity)

    def propose(self, content: str, actor: str, message_id: str = "", **identity) -> dict:
        """记下一版待确认的，取代之前待确认的；现行版本不受影响。"""
        return self._add(content, actor, PENDING, "requirements.propose", message_id, **identity)

    def decide(self, version_id: str, approved: bool, actor: str, **identity) -> dict:
        """裁决待确认的一版。identity 原样写入审计。"""
        with file_lock(self.path):
            versions = self.list()
            version = next((v for v in versions if v["id"] == version_id), None)
            if version is None or version["status"] != PENDING:
                raise ValueError(f"工作要求 {version_id} 已不在待确认状态")
            if approved:
                self._retire(versions, ACTIVE)
            version.update(
                status=ACTIVE if approved else REJECTED,
                decided_by=actor, decided_at=utc_now_iso(),
                verified=identity.get("auth") == VERIFIED,
            )
            write_json(self.path, versions)
        self.audit.append(
            actor, "requirements.approve" if approved else "requirements.reject",
            version_id, f"chars={len(version['content'])}", **identity,
        )
        return version

    def revoke_unverified(self, actor: str) -> bool:
        """启用飞书认证时，自报身份设定的那版退回待确认；已有更新的待确认版则作废。"""
        with file_lock(self.path):
            versions = self.list()
            current = next((v for v in versions if v["status"] == ACTIVE), None)
            if current is None or current["verified"]:
                return False
            newer = any(v["status"] == PENDING for v in versions)
            current["status"] = SUPERSEDED if newer else PENDING
            write_json(self.path, versions)
        self.audit.append(actor, "requirements.revoke", current["id"], f"-> {current['status']}")
        return True
