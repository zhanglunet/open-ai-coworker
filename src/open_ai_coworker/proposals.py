"""群里提出的记忆：群成员 @ 机器人说「记住……」，直属上级批准后才写入团队记忆。

不调用模型，只按固定说法识别。提议存 memory_proposals.json，按消息 ID
去重；批准前不进 memory.json，因此不会用于起草。审批见 approvals。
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
from .im import InboundMessage, remove_mention, strip_mentions
from .memory import MemoryStore
from .storage import file_lock, write_json

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"

MAX_CONTENT_CHARS = 500
# 一天内最多这么多条待审提议，防止有人刷屏给上级发卡片
MAX_PENDING_PER_DAY = 20

_KINDS = {"规则": "rule", "方法": "skill", "事实": "fact"}
_REMEMBER = re.compile(r"(?:请|麻烦)?(?:你|帮我|帮忙)?记住(?:一下)?(?P<rest>.*)", re.DOTALL)
_KIND_PREFIX = re.compile(r"(规则|方法|事实)\s*[:：]\s*(.*)", re.DOTALL)
# 「记住了吗」「记住没有？」是在提问，不是要求记住
_NOT_REQUEST = re.compile(r"[了吗]|没有?[\s?？]*$")


def parse_remember(text: str) -> tuple[str, str] | None:
    """识别「记住……」，返回 (kind, 内容)；不是则返回 None。

    默认记为事实；写「记住规则：」「记住方法：」可指定类型。
    只说「记住」而没有内容时返回空内容，由调用方提示。
    """
    match = _REMEMBER.fullmatch(text.strip())
    if match is None or _NOT_REQUEST.match(match["rest"]):
        return None
    content = match["rest"].lstrip(" \t\r\n:：,，")
    kind = "fact"
    if prefix := _KIND_PREFIX.fullmatch(content):
        kind, content = _KINDS[prefix[1]], prefix[2]
    return kind, content.strip()


def name_mentions(text: str, message: InboundMessage) -> str:
    """把正文里的 @ 占位符换成姓名：「@_user_2 负责发布」离开原消息就看不懂了。"""
    for key, name in zip(message.mention_keys, message.mention_names):
        if name:
            text = remove_mention(text, key, name)
    return text


class MemoryProposals:
    def __init__(
        self,
        path: str | Path,
        memory: MemoryStore,
        audit: AuditLog,
        clock: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self.memory = memory
        self.audit = audit
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("记忆提议文件格式错误：应为列表")
        return data

    @staticmethod
    def _find(proposals: list[dict], proposal_id: str) -> dict:
        for proposal in proposals:
            if proposal["id"] == proposal_id:
                return proposal
        raise KeyError(f"记忆提议不存在: {proposal_id}")

    def list(self, status: str | None = None) -> list[dict]:
        return [p for p in self._load() if status is None or p["status"] == status]

    def get(self, proposal_id: str) -> dict:
        return self._find(self._load(), proposal_id)

    def add(self, message: InboundMessage, kind: str, content: str, proposer: str = "") -> dict:
        """记下一条待审提议；同一条消息已有提议时原样返回。

        proposer 是提出人在名册里的姓名，不在名册里则留空，只记 open_id。
        """
        content = strip_mentions(content).strip()
        if not content:
            raise ValueError("没有写要记住的内容")
        if len(content) > MAX_CONTENT_CHARS:
            raise ValueError(f"内容超过 {MAX_CONTENT_CHARS} 字")
        if not message.message_id or not message.sender_id:
            raise ValueError("消息缺少 ID 或发送者")
        with file_lock(self.path):
            proposals = self._load()
            for old in proposals:
                if old["message_id"] == message.message_id:
                    return old
            recent = sum(
                p["status"] == PENDING and self._age(p) < 86400 for p in proposals
            )
            if recent >= MAX_PENDING_PER_DAY:
                raise ValueError("待审批的内容太多，请等上级处理后再提")
            proposal = {
                "id": uuid.uuid4().hex[:12],
                "kind": kind,
                "content": content,
                "group_id": message.chat_id,
                "message_id": message.message_id,
                "proposer_open_id": message.sender_id,
                "proposer": proposer,
                "created_at": utc_now_iso(),
                "status": PENDING,
                "decided_by": None,
                "decided_at": None,
                "entry_id": None,
            }
            proposals.append(proposal)
            write_json(self.path, proposals)
        self.audit.append(
            proposer or message.sender_id, "memory.propose", proposal["id"],
            f"group={message.chat_id} kind={kind} message={message.message_id}",
            via="feishu_message", auth=VERIFIED,
        )
        return proposal

    def _age(self, proposal: dict) -> float:
        return self._clock() - datetime.fromisoformat(proposal["created_at"]).timestamp()

    def decide(self, proposal_id: str, approved: bool, actor: str, **identity) -> dict:
        """裁决一条提议。批准时写入团队记忆，来源群为提出时所在的群。

        identity 原样写入审计。先写记忆再改提议状态：中途中断后重新批准，
        memory.add 按提议 ID 去重，不会记两条；改为拒绝则撤回已写入的那条。
        """
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        with file_lock(self.path):
            proposals = self._load()
            proposal = self._find(proposals, proposal_id)
            if proposal["status"] != PENDING:
                raise ValueError(f"提议 {proposal_id} 已是 {proposal['status']}，不能再次裁决")
            who = proposal["proposer"] or proposal["proposer_open_id"]
            if approved:
                entry = self.memory.add(
                    proposal["kind"], proposal["content"], f"{who} 在群里提出，{actor} 批准",
                    source_group=proposal["group_id"], proposal_id=proposal_id,
                )
                proposal["entry_id"] = entry["id"]
            else:
                self.memory.withdraw_proposal(proposal_id)
            proposal.update(
                status=APPROVED if approved else REJECTED,
                decided_by=actor, decided_at=utc_now_iso(),
            )
            write_json(self.path, proposals)
        detail = f"group={proposal['group_id']} proposer={who}"
        if approved:
            detail += f" entry={proposal['entry_id']}"
        self.audit.append(
            actor, "memory.approve" if approved else "memory.reject", proposal_id, detail, **identity
        )
        return proposal
