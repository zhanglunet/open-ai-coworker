"""可复用的做法：群成员教 AI 同事某类事情分几步写，直属上级批准后启用。

与团队记忆的区别：有名称、适用场景和步骤，更新时留下旧版本，数量有上限，
满了就不能再批准新的，不会悄悄舍弃旧的。只有文字，不增加任何权限。

识别时不调用模型，只按固定格式。起草时怎么用见 drafting 模块；巡检不使用做法。
有外部人员的群不能教，也不使用；敏感群教的只在该群使用。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

from .audit import VERIFIED, AuditLog, utc_now_iso
from .im import InboundMessage, strip_mentions
from .permissions import PermissionPolicy
from .profile import CoworkerProfile
from .storage import file_lock, write_json

PENDING = "pending"
ACTIVE = "active"
REJECTED = "rejected"
SUPERSEDED = "superseded"
REMOVED = "removed"

MAX_NAME_CHARS = 20
MAX_WHEN_CHARS = 80
MAX_STEPS_CHARS = 600
MAX_PER_GROUP = 10  # 每个群能用到的套数；起草时会全部发给模型
MAX_PENDING_PER_DAY = 20

TEMPLATE = """记住做法：客诉回复
什么时候用：有人转来客户投诉，问怎么回
步骤：
1. 先用一句话复述客户的问题
2. 材料里没有订单号，就请对方补充"""

_TEACH = re.compile(
    r"(?:请|麻烦)?(?:你|帮我|帮忙)?记住(?:一下)?\s*做法\s*[:：](?P<body>.*)", re.DOTALL)
_BODY = re.compile(
    r"(?P<name>[^\n]*)\n\s*什么时候用\s*[:：](?P<when>.*?)\n\s*步骤\s*[:：](?P<steps>.*)", re.DOTALL)


def parse_practice(text: str) -> tuple[str, str, str] | None:
    """识别「记住做法：……」，返回 (名称, 适用场景, 步骤)；不是则返回 None。

    是在教做法但没写全时抛 ValueError，附上可以照抄的模板，不猜测内容。
    """
    match = _TEACH.fullmatch(text.strip())
    if match is None:
        return None
    body = _BODY.fullmatch(match["body"].strip())
    parts = tuple(part.strip() for part in body.group("name", "when", "steps")) if body else ()
    if not parts or not all(parts):
        raise ValueError(f"做法要写明名称、什么时候用和步骤，请照这个格式重发：\n{TEMPLATE}")
    return parts


def check_practice(name: str, when: str, steps: str) -> None:
    """名称和长度不合要求时抛 ValueError。"""
    for label, text, limit in (("名称", name, MAX_NAME_CHARS), ("什么时候用", when, MAX_WHEN_CHARS),
                               ("步骤", steps, MAX_STEPS_CHARS)):
        if not text:
            raise ValueError(f"「{label}」不能为空")
        if len(text) > limit:
            raise ValueError(f"「{label}」超过 {limit} 字")
    if re.search(r"[「」\n]", name):  # 以后要靠「名称」点名
        raise ValueError("名称不能换行，也不能含「」")


class PracticeChanged(ValueError):
    """审批人看到的现行版本已经变了。"""


class PracticeStore:
    """全部版本存一个文件。同一来源群的同一名称至多一版生效。"""

    def __init__(
        self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def list(self, status: str | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("做法文件格式错误：应为列表")
        return [item for item in data if status is None or item["status"] == status]

    @staticmethod
    def _find(items: list[dict], practice_id: str) -> dict:
        for item in items:
            if item["id"] == practice_id:
                return item
        raise KeyError(f"做法不存在: {practice_id}")

    def get(self, practice_id: str) -> dict:
        return self._find(self.list(), practice_id)

    @staticmethod
    def _current(items: list[dict], item: dict) -> dict | None:
        return next((old for old in items if old["status"] == ACTIVE and (
            old["name"], old["group_id"]) == (item["name"], item["group_id"])), None)

    def current(self, item: dict) -> dict | None:
        """批准 item 后会被替换的现行版本。"""
        return self._current(self.list(), item)

    def for_group(self, group_id: str, profile: CoworkerProfile) -> list[dict]:
        """该群能用的做法。同名时用本群自己教的。"""
        return self._usable(self.list(), group_id, profile)

    @staticmethod
    def _usable(items: list[dict], group_id: str, profile: CoworkerProfile) -> list[dict]:
        policy = PermissionPolicy(profile)
        if group_id not in profile.group_allowlist or policy.is_external_group(group_id):
            return []
        usable = [
            item for item in items
            if item["status"] == ACTIVE and not policy.is_external_group(item["group_id"])
            and policy.can_share_across_groups(item["group_id"], group_id).allowed
        ]
        own = {item["name"] for item in usable if item["group_id"] == group_id}
        return [i for i in usable if i["group_id"] == group_id or i["name"] not in own]

    @staticmethod
    def _check_group(items: list[dict], item: dict, profile: CoworkerProfile) -> None:
        """外部群不能教；普通群之间不能重名。

        与敏感群里的重名时不拦也不提示，以免透露那里有什么。
        """
        policy, group = PermissionPolicy(profile), item["group_id"]
        if policy.is_external_group(group):
            raise ValueError("有外部人员的群不能教做法")
        if policy.is_sensitive_group(group):
            return
        if any(
            other["status"] == ACTIVE and other["name"] == item["name"]
            and other["group_id"] != group
            and not policy.is_external_group(other["group_id"])
            and policy.can_share_across_groups(other["group_id"], group).allowed
            for other in items
        ):
            raise ValueError(f"别的群已经教过「{item['name']}」，只有那个群能更新，请换个名称")

    def add(
        self, message: InboundMessage, name: str, when: str, steps: str,
        profile: CoworkerProfile, proposer: str = "",
    ) -> dict:
        """记下一版待审批的；同一条消息已记过时原样返回。现行版本不受影响。

        proposer 是提出人在名册里的姓名，不在名册里则留空，只记 open_id。
        """
        name, when, steps = (strip_mentions(part).strip() for part in (name, when, steps))
        check_practice(name, when, steps)
        if not message.message_id or not message.sender_id:
            raise ValueError("消息缺少 ID 或发送者")
        item = {
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "when": when,
            "steps": steps,
            "group_id": message.chat_id,
            "message_id": message.message_id,
            "proposer_open_id": message.sender_id,
            "proposer": proposer,
            "created_at": utc_now_iso(),
            "status": PENDING,
            "version": None,  # 批准时才编号
            "decided_by": None,
            "decided_at": None,
        }
        with file_lock(self.path):
            items = self.list()
            for old in items:
                if old["message_id"] == message.message_id:
                    return old
            self._check_group(items, item, profile)
            recent = sum(old["status"] == PENDING and self._age(old) < 86400 for old in items)
            if recent >= MAX_PENDING_PER_DAY:
                raise ValueError("待审批的做法太多，请等上级处理后再提")
            write_json(self.path, [*items, item])
        self.audit.append(
            proposer or message.sender_id, "practice.propose", item["id"],
            f"group={message.chat_id} name={name} message={message.message_id}",
            via="feishu_message", auth=VERIFIED,
        )
        return item

    def _age(self, item: dict) -> float:
        return self._clock() - datetime.fromisoformat(item["created_at"]).timestamp()

    def decide(
        self, practice_id: str, approved: bool, actor: str, profile: CoworkerProfile,
        replaces: str | None = None, **identity,
    ) -> dict:
        """裁决一版。批准后替换同一来源群的同名旧版。identity 原样写入审计。

        replaces 是审批人看到的现行版本 ID（没有则为空串），批准时在锁内核对。
        """
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        with file_lock(self.path):
            items = self.list()
            item = self._find(items, practice_id)
            if item["status"] != PENDING:
                raise ValueError(f"做法「{item['name']}」这一版已是 {item['status']}，不能再次裁决")
            if approved:
                self._check_group(items, item, profile)
                current = self._current(items, item)
                if replaces not in (None, current["id"] if current else ""):
                    raise PracticeChanged(f"做法「{item['name']}」的现行版本已有变化")
            item.update(status=REJECTED, decided_by=actor, decided_at=utc_now_iso())
            if approved:
                self._activate(items, item, profile)
            write_json(self.path, items)
        self.audit.append(
            actor, "practice.approve" if approved else "practice.reject", practice_id,
            f"group={item['group_id']} name={item['name']}"
            + (f" version={item['version']}" if approved else ""), **identity)
        return item

    @classmethod
    def _activate(cls, items: list[dict], item: dict, profile: CoworkerProfile) -> None:
        """让 items 里的这一版生效，替换同一来源群的同名旧版；放不下时抛 ValueError。"""
        if (current := cls._current(items, item)) is not None:
            current["status"] = SUPERSEDED
        item["version"] = 1 + max((
            old["version"] or 0 for old in items
            if (old["name"], old["group_id"]) == (item["name"], item["group_id"])
        ), default=0)
        item["status"] = ACTIVE
        for group in profile.group_allowlist:
            usable = cls._usable(items, group, profile)
            if len(usable) > MAX_PER_GROUP and item in usable:
                raise ValueError(f"群 {group} 能用的做法已满 {MAX_PER_GROUP} 套，请先停用一套")

    @classmethod
    def _with_imported(
        cls, items: list[dict], content: dict, profile: CoworkerProfile, key: str = "", actor: str = "",
    ) -> tuple[list[dict], dict]:
        items = [dict(old) for old in items]
        now = utc_now_iso()
        item = {
            "id": uuid.uuid4().hex[:12], **{k: content[k] for k in ("name", "when", "steps", "group_id")},
            "message_id": key, "proposer_open_id": "", "proposer": "导入", "created_at": now,
            "status": PENDING, "version": None, "decided_by": actor, "decided_at": now,
        }
        cls._check_group(items, item, profile)
        items.append(item)
        cls._activate(items, item, profile)
        return items, item

    @classmethod
    def preview(cls, items: list[dict], content: dict, profile: CoworkerProfile) -> list[dict]:
        """假设导入这一套之后的全部做法，不写入；不能导入时抛 ValueError。"""
        items, item = cls._with_imported(items, content, profile)
        item["imported"] = True
        return items

    def adopt(self, key: str, content: dict, actor: str, profile: CoworkerProfile) -> dict:
        """写入一套已经批准的导入内容。同一个 key 只写一次；审计由 importing 记。"""
        with file_lock(self.path):
            items = self.list()
            if old := next((i for i in items if i["message_id"] == key), None):
                return old
            items, item = self._with_imported(items, content, profile, key, actor)
            write_json(self.path, items)
        return item

    def remove(self, name: str, actor: str, group_id: str | None = None) -> dict:
        """停用现行版本，记录保留。以后可以再教同名的。"""
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with file_lock(self.path):
            items = self.list()
            found = [i for i in items if i["status"] == ACTIVE and i["name"] == name
                     and group_id in (None, i["group_id"])]
            if not found:
                raise KeyError(f"没有启用中的做法「{name}」")
            if len(found) > 1:
                raise ValueError("多个群都有这个名称，请用 --group 指明来源群："
                                 + "、".join(i["group_id"] for i in found))
            found[0]["status"] = REMOVED
            write_json(self.path, items)
        self.audit.append(actor, "practice.remove", found[0]["id"],
                          f"group={found[0]['group_id']} name={name}")
        return found[0]
