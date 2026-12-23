"""人员名册：把审批人的姓名绑定到飞书 open_id（方案见 docs/AUTH-DESIGN.md）。

绑定流程：管理员 invite 生成配对码 → 本人私聊发给机器人（bind）→
机器人私聊回一个核对码 → 本人把核对码报给管理员 → 管理员 confirm。
核对码证明绑定的是本人的账号：配对码若被他人截走抢先绑定，
核对码只会出现在对方的私聊里，本人报不出来。

卡片审批（见 approvals）用名册认人。
配对码与核对码只存哈希，不写日志和审计。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Callable

from .audit import AuditLog, utc_now_iso
from .storage import file_lock, write_json

INVITED = "invited"  # 已生成配对码，等本人私聊
BOUND = "bound"  # 已绑定 open_id，等管理员核对
ACTIVE = "active"
DISABLED = "disabled"

INVITE_TTL_SECONDS = 10 * 60
# 80 位随机数的 base32，无法猜中，因此不设输错次数限制
# （按次数作废反而会让任何人都能废掉别人的配对码）
_CODE_PATTERN = re.compile(r"[A-Z2-7]{16}")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_code(text: str) -> str | None:
    code = re.sub(r"[\s-]", "", text).upper()
    return code if _CODE_PATTERN.fullmatch(code) else None


class PeopleStore:
    def __init__(
        self,
        path: str | Path,
        audit: AuditLog | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("人员名册格式错误：应为列表")
        return data

    @staticmethod
    def _find(people: list[dict], person_id: str) -> dict:
        for person in people:
            if person["id"] == person_id:
                return person
        raise KeyError(f"人员不存在: {person_id}")

    def _record(self, actor: str, action: str, person: dict, **fields) -> None:
        if self.audit is not None:
            self.audit.append(actor, action, person["id"], f"name={person['name']}", **fields)

    def list(self) -> list[dict]:
        """名册内容，不含配对码和核对码的哈希。"""
        hidden = ("invite_hash", "check_hash")
        return [{k: v for k, v in p.items() if k not in hidden} for p in self._load()]

    def find_active(
        self, *, name: str = "", open_id: str = "", person_id: str = ""
    ) -> dict | None:
        """按姓名、open_id 或人员 ID 查已生效人员；未核对或已停用的不返回。"""
        for person in self.list():
            if person["status"] == ACTIVE and (
                (name and person["name"] == name)
                or (open_id and person["open_id"] == open_id)
                or (person_id and person["id"] == person_id)
            ):
                return person
        return None

    def invite(self, name: str, actor: str) -> tuple[dict, str]:
        """新增人员或重发配对码，返回 (人员, 配对码)。配对码只在此时可见。

        未生效的同名人员会作废原配对码与原绑定，重新开始。
        """
        name = name.strip()
        if not name or not actor.strip():
            raise ValueError("姓名与操作人不能为空")
        code = base64.b32encode(secrets.token_bytes(10)).decode("ascii")
        with file_lock(self.path):
            people = self._load()
            person = next(
                (p for p in people if p["name"] == name and p["status"] != DISABLED), None
            )
            if person is None:
                person = {"id": uuid.uuid4().hex[:12], "name": name, "created_at": utc_now_iso()}
                people.append(person)
            elif person["status"] == ACTIVE:
                raise ValueError(f"{name} 已绑定生效；要换账号请先 disable {person['id']}")
            person.update(
                status=INVITED, open_id=None, bound_at=None, confirmed_at=None,
                invite_hash=_digest(code),
                invite_expires_at=self._clock() + INVITE_TTL_SECONDS,
                check_hash=None,
            )
            write_json(self.path, people)
        self._record(actor, "people.invite", person)
        return person, "-".join(code[i:i + 4] for i in range(0, 16, 4))

    def bind(self, text: str, open_id: str) -> str | None:
        """用私聊里的配对码绑定发送者，返回要回给对方的核对码。

        不是配对码、配对码无效或过期、该账号已绑定他人时返回 None。
        """
        code = _normalize_code(text)
        if code is None or not open_id:
            return None
        digest = _digest(code)
        with file_lock(self.path):
            people = self._load()
            person = next(
                (
                    p for p in people
                    if p["status"] == INVITED
                    and p["invite_expires_at"] > self._clock()
                    and hmac.compare_digest(p["invite_hash"], digest)
                ),
                None,
            )
            if person is None:
                return None
            taken = any(p.get("open_id") == open_id and p["status"] != DISABLED for p in people)
            if not taken:
                check = f"{secrets.randbelow(10**6):06d}"
                person.update(
                    status=BOUND, open_id=open_id, bound_at=utc_now_iso(),
                    invite_hash=None, invite_expires_at=None,
                    check_hash=_digest(person["id"] + check),
                )
                write_json(self.path, people)
        self._record(
            open_id, "people.bind_rejected" if taken else "people.bind",
            person, via="feishu_message",
        )
        return None if taken else check

    def confirm(self, person_id: str, check: str, actor: str) -> dict:
        """管理员用本人报来的核对码确认绑定，之后才生效。"""
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with file_lock(self.path):
            people = self._load()
            person = self._find(people, person_id)
            if person["status"] != BOUND:
                raise ValueError(f"{person['name']} 状态为 {person['status']}，没有待确认的绑定")
            if not hmac.compare_digest(person["check_hash"], _digest(person_id + check.strip())):
                raise ValueError(
                    "核对码不符：绑定的可能不是本人账号，请重新 invite"
                )
            person.update(status=ACTIVE, confirmed_at=utc_now_iso(), check_hash=None)
            write_json(self.path, people)
        self._record(actor, "people.confirm", person)
        return person

    def disable(self, person_id: str, actor: str) -> dict:
        """停用人员（离职/换账号）。记录保留，可用同名重新 invite。"""
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with file_lock(self.path):
            people = self._load()
            person = self._find(people, person_id)
            if person["status"] == DISABLED:
                raise ValueError(f"{person['name']} 已停用")
            person.update(
                status=DISABLED, invite_hash=None, invite_expires_at=None, check_hash=None
            )
            write_json(self.path, people)
        self._record(actor, "people.disable", person)
        return person
