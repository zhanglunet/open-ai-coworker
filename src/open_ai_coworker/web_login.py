"""后台登录码：谁能进只读后台，见 docs/WEB-DESIGN.md。

登录码由接收飞书消息的服务（直属上级私聊「后台登录」）或管理员在服务器上运行命令生成，
写进数据目录；后台进程只读这个文件，「已经用过」记在它自己的内存里（见 web.Sessions）。
只存哈希，明文只在生成时出现一次。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path
from typing import Callable, Iterable

from .audit import SELF_ASSERTED, AuditLog
from .onboarding import AUTH_FEISHU
from .storage import file_lock, write_json

CODE_TTL_SECONDS = 5 * 60
KEEP_SECONDS = 86400  # 过期后再留一天，平台重复推送同一条消息时不再发一个
_COMMAND = re.compile(r"\s*后台登录\s*[。.!！]?\s*")


def is_login_command(text: str) -> bool:
    return _COMMAND.fullmatch(text or "") is not None


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def _normalize(text: str) -> str:
    """去掉空格和连字符；不像登录码的返回空串。"""
    code = re.sub(r"[\s-]+", "", text or "").upper()
    return code if re.fullmatch(r"[A-Z2-7]{16}", code) else ""


def supervisor_for_login(coworker, approvals) -> dict | None:
    """现在能登录后台的直属上级：须启用飞书认证，且是档案固定的那个人、绑定仍有效。"""
    try:
        return approvals.supervisor() if coworker.load().auth_mode == AUTH_FEISHU else None
    except ValueError:
        return None


class LoginCodes:
    """web_codes.json。person_id 为空表示管理员在服务器上生成的。"""

    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("登录码文件格式错误：应为列表")
        return data

    def issue(
        self, actor: str, person_id: str = "", message_id: str = "",
        via: str = "cli", auth: str = SELF_ASSERTED,
    ) -> str | None:
        """生成一个登录码并记审计；同一条消息已经生成过时返回 None。"""
        if not actor.strip():
            raise ValueError("操作人不能为空")
        code = base64.b32encode(secrets.token_bytes(10)).decode("ascii")
        now = self._clock()
        with file_lock(self.path):
            codes = [c for c in self._load() if c["expires_at"] + KEEP_SECONDS > now]
            if message_id and any(c["message_id"] == message_id for c in codes):
                return None
            codes.append({
                "hash": _digest(code), "person_id": person_id, "name": actor.strip(),
                "issued_at": now, "expires_at": now + CODE_TTL_SECONDS, "message_id": message_id,
            })
            write_json(self.path, codes)
        self.audit.append(actor.strip(), "web.login_code", person_id or "admin",
                          via=via, auth=auth, actor_id=person_id)
        return "-".join(code[i:i + 4] for i in range(0, 16, 4))

    def find(self, text: str) -> dict | None:
        """没过期的登录码对应的记录。不写文件，是否用过由调用方判断。"""
        code = _normalize(text)
        if not code:
            return None
        digest, now = _digest(code), self._clock()
        return next((c for c in self._load() if hmac.compare_digest(c["hash"], digest)
                     and c["issued_at"] <= now < c["expires_at"]), None)


class ChatNames:
    """chat_names.json：群 ID -> 群名。后台没有飞书凭据，只能用发登录码时存下的。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("群名文件格式错误：应为对象")
        return data

    def refresh(self, chats: Iterable[dict], wanted: Iterable[str]) -> None:
        """只存档案白名单里的群；这次没查到的沿用旧名字。"""
        wanted = set(wanted)
        found = {c["chat_id"]: c["name"] for c in chats if c.get("chat_id") in wanted and c.get("name")}
        with file_lock(self.path):
            old = {k: v for k, v in self.load().items() if k in wanted}
            write_json(self.path, {**old, **found})
