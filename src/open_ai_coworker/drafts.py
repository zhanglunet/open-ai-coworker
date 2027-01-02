"""回复草稿队列：人工 approve，或所在群获准直接回复，草稿才标记 sendable。

发送必须过草稿门 send_draft()：只发 sendable 草稿（pending /
rejected / 已 sent 一律拒绝，防重复发），且发送时须通过授权检查，
发完标记 sent 并写审计。起草人不能批准自己的草稿。
每次读写都以磁盘为准，修改在跨进程锁内完成。
平台发送由 im.IMAdapter 实现（如 feishu.FeishuAdapter）。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Collection

from .audit import AuditLog, utc_now_iso
from .im import has_mentions, strip_mentions
from .permissions import Decision
from .storage import file_lock, write_json

PENDING = "pending"
SENDABLE = "sendable"
REJECTED = "rejected"
SENT = "sent"

AUTO_REPLY = "auto_reply"  # decided_by 取此值：按档案授权放行，没有人逐条看过
EXEMPT = "exempt"  # 同上，是免逐条审批的群里的操作（见 exemptions）；提议的 decided_by 也用它
PRESET = "preset"  # 同上，是到点照发的固定内容：设定时直属上级已经批准过原文（见 scheduling）
RECALLED = "recalled"  # decided_by 取此值：提问被撤回而作废，不是谁拒绝的
CANCELLED = "cancelled"  # 同上：定时消息被取消，还没发出的作废


class DraftQueue:
    def __init__(self, path: str | Path, audit: AuditLog | None = None):
        self.path = Path(path)
        self.audit = audit
        self._load()  # 尽早发现文件格式错误；不缓存，读写都用局部快照

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("草稿文件格式错误：应为列表")
        return data

    def _save(self, drafts: list[dict]) -> None:
        write_json(self.path, drafts)

    @staticmethod
    def _find(drafts: list[dict], draft_id: str) -> dict:
        for draft in drafts:
            if draft["id"] == draft_id:
                return draft
        raise KeyError(f"草稿不存在: {draft_id}")

    def add(
        self, content: str, group_id: str, created_by: str, allow_mentions: bool = False,
        reply_to: str = "", question: str = "", run_id: str = "", schedule: str = "",
        external: bool = False, about: Collection[str] = (),
        practice_ids: Collection[str] = (), practice_note: str = "",
        private_to: str = "", source_groups: Collection[str] = (),
        documents: Collection[str] = (), document_note: str = "",
        todo: dict | None = None,
        file_note: str = "",
        search_note: str = "",
        minutes_note: str = "",
        answer_to: str = "", answer_person: dict | None = None,
        own_columns: dict[str, str] | None = None,
        memory_groups: Collection[str] = (),
        asked_at: float = 0.0,
        topic_check: dict | None = None,
    ) -> dict:
        """新增待审批草稿。默认去掉 @ 标签，以免误 @ 或被诱导 @所有人；
        allow_mentions 只供人工明确要求时使用。

        reply_to / question 是所回复的消息 ID 和原文（自动起草用）；
        同一条消息至多一份草稿，已有则原样返回。
        定时任务起草的没有 reply_to，改填 run_id（这次运行的编号，同样
        至多一份草稿）、schedule（任务名称和触发时间），question 为任务要求。
        about 是巡检提醒所提到的消息 ID，用来避免重复提醒。
        practice_ids 是起草时参考的做法版本，practice_note 是给审批人看的说明。
        private_to 是私聊提问人的名册人员 ID，此时 group_id 是私聊会话的 ID；
        source_groups 是起草时可以用到内容的群；asked_at 是私聊提问的时间，用来分清是不是「新对话」之前问的。
        documents 是起草时读到的资料的链接，批准和发送时据此核对授权；
        document_note 是给审批人看的说明。
        answer_to 是群里提问人的 open_id：用到了限定范围的资料，只能私聊发给本人，不发到群里；
        answer_person 是其名册人员 ID 和姓名，不在名册里则为空；own_columns 是只读了本人的行的资料和
        当时的人员列，之后改了就不能再发。
        file_note 是起草时读了哪些群文件和图片的说明，批准和发送时据此核对授权。
        search_note 是上网搜了什么的说明，同样据此核对授权。
        minutes_note 是读了哪份妙记的说明，同样据此核对授权；有它的一律逐条批准。
        memory_groups 是起草时用到了哪些别的群的记忆，批准和发送时据此核对是否仍互通。
        todo 是任务提醒对应的任务和第几次提醒（见 tasking），发送前据此核对任务还没办完。
        topic_check 是发出前对「要先确认的话题」的判断（见 topics），只有原本会直接发的才有。
        external 表示起草时该群已标为外部群，批准和发送时据此核对
        （见 permissions.check_draft_content）。
        """
        if not allow_mentions:
            content = strip_mentions(content)
        if not content.strip():
            raise ValueError("草稿内容不能为空")
        if not created_by.strip():
            raise ValueError("起草人不能为空")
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
            "allow_mentions": allow_mentions and has_mentions(content),
            "reply_to": reply_to,
            "question": question,
            "run_id": run_id,
            "schedule": schedule,
            "external": external,
            "about": list(about),
            "practice_ids": list(practice_ids),
            "practice_note": practice_note,
            "private_to": private_to,
            "source_groups": list(source_groups),
            "documents": list(documents),
            "document_note": document_note,
            **({"asked_at": asked_at} if asked_at else {}),
            **({"todo": todo} if todo else {}),
            **({"topic_check": topic_check} if topic_check else {}),
            **({"file_note": file_note} if file_note else {}),
            **({"search_note": search_note} if search_note else {}),
            **({"minutes_note": minutes_note} if minutes_note else {}),
            **({"memory_groups": list(memory_groups)} if memory_groups else {}),
            **({"answer_to": answer_to, "answer_person": answer_person,
                "own_columns": own_columns or {}} if answer_to else {}),
        }
        with file_lock(self.path):
            drafts = self._load()
            if existing := self._find_source(drafts, reply_to or run_id):
                return existing
            drafts.append(draft)
            self._save(drafts)
        if self.audit is not None:
            detail = f"group={group_id}" + (" mentions=1" if draft["allow_mentions"] else "") + (
                " external=1" if external else "") + (
                f" private_to={private_to} source_groups={','.join(source_groups) or '-'}"
                if private_to else "") + (f" answer_to={answer_to}" if answer_to else "")
            self.audit.append(created_by, "draft.add", draft["id"], detail,
                              via="auto" if reply_to or run_id else "cli")
        return draft

    def _decide(
        self, draft_id: str, actor: str, status: str, action: str, identity: dict,
        detail: str = "",
    ) -> dict:
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        with file_lock(self.path):
            drafts = self._load()
            draft = self._find(drafts, draft_id)
            if draft["status"] != PENDING:
                raise ValueError(f"草稿 {draft_id} 已是 {draft['status']}，不能再次裁决")
            if status == SENDABLE and actor.strip() == draft["created_by"].strip():
                raise ValueError(f"起草人 {actor} 不能批准自己的草稿")
            draft["status"] = status
            draft["decided_by"] = actor
            draft["decided_at"] = utc_now_iso()
            self._save(drafts)
        if self.audit is not None:
            self.audit.append(actor, action, draft_id,
                              f"group={draft['group_id']} {detail}".strip(), **identity)
        return draft

    def approve(self, draft_id: str, actor: str, **identity) -> dict:
        """人工批准（不能是起草人）：草稿变为 sendable，才允许经 send_draft 发送。

        identity 原样写入审计（via / auth / actor_id 等），下同。
        """
        return self._decide(draft_id, actor, SENDABLE, "draft.approve", identity)

    def approve_auto(self, draft_id: str, detail: str, actor: str = AUTO_REPLY) -> dict:
        """按档案的授权放行。调用方须先通过 permissions.authorize_auto_reply
        （私聊为 authorize_private_auto；定时消息和任务提醒由 exemptions 核对，actor 为 EXEMPT；
        到点照发的固定内容由 scheduling 核对，actor 为 PRESET）。

        裁决人记为 AUTO_REPLY、EXEMPT 或 PRESET 而不是某个人，以免看上去像有人看过这一条。
        """
        return self._decide(draft_id, actor, SENDABLE, "draft.auto_approve",
                            {"via": "auto"}, detail)

    def reject(self, draft_id: str, actor: str, **identity) -> dict:
        return self._decide(draft_id, actor, REJECTED, "draft.reject", identity)

    def withdraw(self, message_id: str) -> bool:
        """提问被撤回：回复它的草稿还没发出就作废，返回是否作废了。

        先拿发送锁：正在发的等它发完，返回之后就不会再发出。
        """
        with file_lock(self.path, suffix=".send.lock"), file_lock(self.path):
            drafts = self._load()
            draft = next((d for d in drafts if message_id and d.get("reply_to") == message_id), None)
            if draft is None or draft["status"] not in (PENDING, SENDABLE):
                return False
            draft.update(status=REJECTED, decided_by=RECALLED, decided_at=utc_now_iso())
            self._save(drafts)
        if self.audit is not None:
            self.audit.append(RECALLED, "draft.recall", draft["id"], f"group={draft['group_id']}", via="auto")
        return True

    def of_schedule(self, schedule_id: str) -> list[dict]:
        """这个定时任务历次运行写的草稿。"""
        return [d for d in self._load() if schedule_id and (d.get("run_id") or "").startswith(f"schedule-{schedule_id}-")]

    def cancel_schedule(self, schedule_id: str) -> list[dict]:
        """定时消息取消了：它写的、还没发出的草稿作废，返回历次的草稿。

        先拿发送锁：正在发的等它发完，返回之后就不会再发出。
        """
        with file_lock(self.path, suffix=".send.lock"), file_lock(self.path):
            mine = {d["id"] for d in self.of_schedule(schedule_id)}
            drafts = self._load()
            cancelled = [d for d in drafts if d["id"] in mine and d["status"] in (PENDING, SENDABLE)]
            for draft in cancelled:
                draft.update(status=REJECTED, decided_by=CANCELLED, decided_at=utc_now_iso())
            if cancelled:
                self._save(drafts)
        if self.audit is not None:
            for draft in cancelled:
                self.audit.append(CANCELLED, "draft.cancel", draft["id"], f"group={draft['group_id']}", via="auto")
        return [d for d in drafts if d["id"] in mine]

    def revoke_approvals(self, actor: str) -> int:
        """把已批准未发送的草稿全部退回待审批，返回条数（切换认证模式和交接时用）。

        先拿发送锁，等正在进行的发送结束，避免发出后状态又被退回。
        """
        with file_lock(self.path, suffix=".send.lock"), file_lock(self.path):
            drafts = self._load()
            revoked = [draft for draft in drafts if draft["status"] == SENDABLE]
            for draft in revoked:
                draft.update(status=PENDING, decided_by=None, decided_at=None)
            if revoked:
                self._save(drafts)
        if self.audit is not None:
            for draft in revoked:
                self.audit.append(actor, "draft.revoke", draft["id"], f"group={draft['group_id']}")
        return len(revoked)

    def get(self, draft_id: str) -> dict:
        drafts = self._load()
        return dict(self._find(drafts, draft_id))

    @staticmethod
    def _find_source(drafts: list[dict], source: str) -> dict | None:
        return next(
            (d for d in drafts if source and source in (d.get("reply_to"), d.get("run_id"))), None
        )

    def find_reply(self, source: str) -> dict | None:
        """回复某条消息的草稿，或某次定时运行的草稿。"""
        return self._find_source(self._load(), source)

    def mark_sent(self, draft_id: str, actor: str, detail: str = "", message_id: str = "", **identity) -> dict:
        """发送成功后标记 sent。只有 sendable 可标记，防重复发。message_id 是发出的那条消息，之后有人回复它时据此找到原文。"""
        with file_lock(self.path):
            drafts = self._load()
            draft = self._find(drafts, draft_id)
            if draft["status"] != SENDABLE:
                raise ValueError(
                    f"草稿 {draft_id} 状态为 {draft['status']}，只有 sendable 可发送"
                )
            draft["status"] = SENT
            draft["sent_by"] = actor
            draft["sent_at"] = utc_now_iso()
            if message_id:
                draft["sent_message_id"] = message_id
            self._save(drafts)
        if self.audit is not None:
            self.audit.append(
                actor, "draft.send", draft_id,
                detail or f"group={draft['group_id']}", **identity,
            )
        return draft

    def sent_to(self, group_id: str, max_age_seconds: float) -> list[dict]:
        """近期发到这个群里的，按发出的时间从早到晚。私聊发给提问人的不算。"""
        since = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
        return sorted((d for d in self._load() if d["status"] == SENT and d["group_id"] == group_id
                       and not d.get("answer_to") and datetime.fromisoformat(d["sent_at"]) >= since),
                      key=lambda d: datetime.fromisoformat(d["sent_at"]))

    def list(self, status: str | None = None) -> list[dict]:
        drafts = self._load()
        return [
            dict(d) for d in drafts if status is None or d["status"] == status
        ]


def send_draft(
    queue: DraftQueue,
    draft_id: str,
    adapter,
    authorize: Callable[[dict], Decision],
    actor: str = "coworker",
    **identity,
) -> dict:
    """草稿门：把一条已批准草稿经 IM 适配器发出。

    只有 status == "sendable" 且 authorize(草稿) 放行才发送，否则抛
    ValueError。检查、发送、标记 sent 在同一把发送锁内完成，多个
    进程同时发同一草稿也只发一次；网络请求期间不占用队列锁，不
    阻塞起草和裁决。

    发送抛错时草稿保持 sendable，可重试。每次重试用同一个去重编号，
    平台已收到但响应丢失、或进程崩溃未及标记时不会重复发；去重有
    时限（飞书为 1 小时），超时后重试须先人工确认群里没有收到。
    """
    if not actor.strip():
        raise ValueError("发送操作人不能为空")
    with file_lock(queue.path, suffix=".send.lock"):
        draft = queue.get(draft_id)
        if draft["status"] != SENDABLE:
            raise ValueError(
                f"草稿 {draft_id} 状态为 {draft['status']}，只有 sendable 可发送"
            )
        decision = authorize(draft)
        if not decision.allowed:
            raise ValueError(decision.reason)
        if has_mentions(draft["content"]) and not draft.get("allow_mentions"):
            raise ValueError("草稿含未经允许的 @ 标签，请重新录入")  # 旧数据
        detail, dedup_key = f"group={draft['group_id']} via={adapter.name}", f"draft-{draft['id']}"
        if draft.get("answer_to"):
            sent = adapter.send_private_text(draft["answer_to"], draft["content"], dedup_key=dedup_key)
            detail += f" answer_to={draft['answer_to']}"
        else:
            options = {"reply_to": draft["reply_to"]} if draft.get("reply_to") else {}
            sent = adapter.send_text(draft["group_id"], draft["content"], dedup_key=dedup_key, **options)
        return queue.mark_sent(
            draft_id, actor, detail=detail, message_id=str((sent or {}).get("message_id") or ""), **identity)
