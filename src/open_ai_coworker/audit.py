"""Append-only JSONL 审计日志：每行一条事件，只追加不修改。

auth 标明操作人身份是否经过认证：self_asserted 为自报（CLI 填写的
姓名），verified 为已认证。没有该字段的旧条目按 self_asserted 看待。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .storage import make_private_dir, private_opener

SELF_ASSERTED = "self_asserted"
VERIFIED = "verified"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AuditLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(
        self,
        actor: str,
        action: str,
        target: str,
        detail: str = "",
        *,
        via: str = "cli",
        auth: str = SELF_ASSERTED,
        actor_id: str = "",
        request_id: str = "",
        event_id: str = "",
    ) -> dict:
        if not actor or not action:
            raise ValueError("actor 与 action 不能为空")
        if auth not in (SELF_ASSERTED, VERIFIED):
            raise ValueError(f"未知的 auth: {auth}")
        entry = {
            "timestamp": utc_now_iso(),
            "actor": actor,
            "action": action,
            "target": target,
            "detail": detail,
            "via": via,
            "auth": auth,
        }
        optional = {"actor_id": actor_id, "request_id": request_id, "event_id": event_id}
        entry.update({key: value for key, value in optional.items() if value})
        make_private_dir(self.path.parent)
        with open(self.path, "a", encoding="utf-8", opener=private_opener) as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def tail(self, n: int = 20) -> list[dict]:
        if n <= 0 or not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        entries = []
        for line in lines[-n:]:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
        return entries

    def all(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
