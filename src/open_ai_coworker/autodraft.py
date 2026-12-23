"""自动起草：被 @ 的消息排队，后台逐条起草并送审（方案见 docs/MODEL-DESIGN.md）。

只产出待审批草稿，不直接往群里发任何内容，起草失败时也不发。
任务存 jobs.json，按消息 ID 去重；处理完即删掉问题原文。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .audit import AuditLog
from .coworker import CoworkerStore
from .drafts import PENDING, DraftQueue
from .im import InboundMessage, remove_mention
from .model import ModelError
from .permissions import DRAFT_REPLY_SCOPE, authorize_group_action
from .storage import file_lock, write_json

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"

MAX_ATTEMPTS = 2
MAX_AGE_SECONDS = 30 * 60
KEEP_FINISHED_SECONDS = 7 * 86400  # 须长于平台重复推送的时限，去重才有效
ALERT_AFTER_FAILURES = 3
POLL_SECONDS = 2


def question_for(message: InboundMessage, bot_id: str) -> str:
    """消息是否在问本机器人：是则返回去掉 @ 占位符的问题，否则返回空串。"""
    if (
        not bot_id
        or bot_id not in message.mentions
        or message.chat_type != "group"
        or message.message_type != "text"
        or message.sender_type not in ("", "user")  # 不回应其他机器人，避免循环
        or not message.message_id
    ):
        return ""
    text = message.text
    for key, mentioned in zip(message.mention_keys, message.mentions):
        if mentioned == bot_id:
            text = remove_mention(text, key)
    return text.strip()


class JobQueue:
    def __init__(self, path: str | Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self._clock = clock

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("任务文件格式错误：应为列表")
        return data

    def list(self) -> list[dict]:
        return self._load()

    def add(self, message: InboundMessage, question: str) -> bool:
        """排入一条任务；同一条消息已有任务时返回 False。"""
        now = self._clock()
        with file_lock(self.path):
            jobs = [
                job for job in self._load()
                if job["status"] in (QUEUED, RUNNING)
                or now - job["finished_at"] < KEEP_FINISHED_SECONDS
            ]
            if any(job["message_id"] == message.message_id for job in jobs):
                return False
            jobs.append({
                "message_id": message.message_id,
                "group_id": message.chat_id,
                "question": question,
                # 平台可能延迟推送，按消息本身的时间判断是否过时
                "asked_at": min(message.created_at or now, now),
                "status": QUEUED,
                "attempts": 0,
                "reason": "",
                "draft_id": "",
                "finished_at": None,
            })
            write_json(self.path, jobs)
        return True

    def recover(self) -> None:
        """上次中断时正在处理的任务重新排队，超过次数则放弃。"""
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if job["status"] != RUNNING:
                    continue
                if job["attempts"] < MAX_ATTEMPTS:
                    job["status"] = QUEUED
                else:
                    self._close(job, FAILED, "服务多次中断，已放弃")
            write_json(self.path, jobs)

    def claim(self) -> dict | None:
        """取最早的一条排队任务并标为处理中。"""
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if job["status"] == QUEUED:
                    job["status"] = RUNNING
                    job["attempts"] += 1
                    write_json(self.path, jobs)
                    return dict(job)
        return None

    def _close(self, job: dict, status: str, reason: str, draft_id: str = "") -> None:
        job.update(status=status, reason=reason, draft_id=draft_id,
                   finished_at=self._clock(), question="")

    def finish(self, message_id: str, status: str, reason: str = "", draft_id: str = "") -> None:
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if job["message_id"] == message_id:
                    self._close(job, status, reason, draft_id)
            write_json(self.path, jobs)

    def is_stale(self, job: dict) -> bool:
        return self._clock() - job["asked_at"] > MAX_AGE_SECONDS


class AutoDrafter:
    """后台线程：一次只处理一条任务。

    generate(job) 返回回复文字；deliver(draft_id, actor) 送审并返回
    审批人姓名；alert(text) 私聊通知直属上级。
    """

    def __init__(
        self,
        queue: JobQueue,
        coworker: CoworkerStore,
        drafts: DraftQueue,
        audit: AuditLog,
        generate: Callable[[dict], str],
        deliver: Callable[[str, str], str],
        alert: Callable[[str], None],
    ):
        self.queue = queue
        self.coworker = coworker
        self.drafts = drafts
        self.audit = audit
        self._generate = generate
        self._deliver = deliver
        self._alert = alert
        self._failures = 0
        self._wake = threading.Event()
        self._stop = threading.Event()
        # 守护线程：正在调模型时也能退出，未完成的任务下次启动重新排队
        self._thread = threading.Thread(target=self._run, name="auto-draft", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout)

    def _run(self) -> None:
        # 多个服务进程共用数据目录时，只有拿到锁的那个处理任务
        with file_lock(self.queue.path, suffix=".worker.lock"):
            recovered = False
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    if not recovered:
                        self.queue.recover()
                        recovered = True
                    job = self.queue.claim()
                    if job is not None:
                        self.process(job)
                        continue
                except Exception as exc:  # 磁盘等故障不能让线程退出
                    print(f"[auto] 任务队列出错：{type(exc).__name__}: {exc}", file=sys.stderr)
                self._wake.wait(POLL_SECONDS)

    def process(self, job: dict) -> None:
        draft_id = ""
        try:
            draft = self._draft(job)
            draft_id = draft["id"]
            names = self._send_for_approval(draft)
            status, reason = DONE, ""
            print(f"[auto] 草稿 [{draft_id}] 已生成" + (f"，审批卡片已发给 {names}" if names else ""))
        except ValueError as exc:  # 未授权、超限、过时等，属正常跳过
            status, reason = SKIPPED, str(exc)
        except ModelError as exc:
            status, reason = FAILED, str(exc)
        except Exception as exc:
            status, reason = FAILED, f"{type(exc).__name__}: {exc}"
        if draft_id and status != DONE:
            status = FAILED
            reason = f"草稿已生成但审批卡片未发出，可运行 feishu request-approval 重发：{reason}"
        self.queue.finish(job["message_id"], status, reason, draft_id)
        if status != DONE:
            print(f"[auto] 消息 {job['message_id']} {status}：{reason}", file=sys.stderr)
        self.audit.append(
            "auto-draft", "draft.auto", job["message_id"],
            f"group={job['group_id']} status={status} draft={draft_id or '-'}", via="auto",
        )
        self._track(status)

    def _draft(self, job: dict) -> dict:
        existing = self.drafts.find_reply(job["message_id"])
        if existing is not None and existing["status"] != PENDING:
            return existing  # 中断前已送审并有结论
        if self.queue.is_stale(job):
            raise ValueError("消息已过时，" + (
                f"草稿 [{existing['id']}] 保留但不再自动送审" if existing else "不再起草"))
        if existing is not None:  # 上次存完草稿后中断
            return existing
        content = self._generate(job)
        with self.coworker.locked():  # 生成期间可能被停用或移出白名单
            onboarding = self.coworker.load()
            decision = authorize_group_action(onboarding, job["group_id"], DRAFT_REPLY_SCOPE)
            if not decision.allowed:
                raise ValueError(decision.reason)
            return self.drafts.add(
                content, job["group_id"], onboarding.profile.name,
                reply_to=job["message_id"], question=job["question"],
            )

    def _send_for_approval(self, draft: dict) -> str:
        if draft["status"] != PENDING:
            return ""
        return self._deliver(draft["id"], draft["created_by"])

    def _track(self, status: str) -> None:
        """连续失败达到次数时通知一次，成功后重新计数。跳过不算失败。"""
        if status == DONE:
            self._failures = 0
        elif status == FAILED:
            self._failures += 1
            if self._failures == ALERT_AFTER_FAILURES:
                self._alert(f"自动起草已连续失败 {ALERT_AFTER_FAILURES} 次，群里不会有任何提示。"
                            "请让管理员运行 model jobs 查看原因。")
