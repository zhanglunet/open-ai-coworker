"""自动起草：被 @ 的消息和到点的定时任务排队，后台逐条起草并送审（方案见 docs/MODEL-DESIGN.md）。

结果都先存为草稿。档案授权直接回复的群，被 @ 提问的草稿随即发出；其余（未授权的群、
定时任务、巡检）送审，批准后才发。起草失败时群里不发任何内容。
请它写资料、建任务、约会议的要求（见 writing、tasking、booking）也在这里排队整理，另走自己的审批，不建草稿。
私聊提问（见 private_chat）只对档案点名的人开放，直接回复，从不送审。
任务存 jobs.json，按消息 ID（定时任务按运行编号）去重；处理完即删掉问题原文。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Collection

from .audit import AuditLog
from .booking import Booking
from .coworker import CoworkerStore
from .drafts import AUTO_REPLY, PENDING, SENDABLE, DraftQueue
from .im import TEXT_TYPES, InboundMessage, remove_mention
from .model import ModelError
from .permissions import DRAFT_REPLY_SCOPE, authorize_auto_reply, authorize_group_action
from .private_chat import PrivateChat
from .schedules import MAX_LATE_SECONDS, run_id
from .storage import file_lock, write_json
from .tasking import Tasking
from .usage import ALERT_FULL, CALLS, DAY, RateLimited, UsageLog
from .writing import Writing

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
RATE_LIMIT_WAIT_SECONDS = 60


def question_for(message: InboundMessage, bot_id: str) -> str:
    """消息是否在问本机器人：是则返回去掉 @ 占位符的问题，否则返回空串。"""
    if (
        not bot_id
        or bot_id not in message.mentions
        or message.chat_type != "group"
        or message.message_type not in TEXT_TYPES
        or message.sender_type not in ("", "user")  # 不回应其他机器人，避免循环
        or not message.message_id
    ):
        return ""
    text = message.text
    for key, mentioned in zip(message.mention_keys, message.mentions):
        if mentioned == bot_id:
            text = remove_mention(text, key)
    return text.strip()


def is_scheduled(job: dict) -> bool:
    return bool(job.get("schedule_id"))


def is_private(job: dict) -> bool:
    return bool(job.get("private_to"))


def is_write(job: dict) -> bool:
    return bool(job.get("write_to"))


def is_todo(job: dict) -> bool:
    return bool(job.get("todo"))


def is_meeting(job: dict) -> bool:
    return bool(job.get("meeting"))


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

    def add(
        self, message: InboundMessage, question: str, private_to: str = "", write_to: str = "",
        requester_name: str = "", todo: bool = False, files_from: Collection[str] = (),
        meeting: bool = False,
    ) -> bool:
        """排入一条任务；同一条消息已有任务时返回 False。

        private_to 是私聊提问人的名册人员 ID，群里的提问不填。
        write_to 是要写的资料名称，此时 question 是写入要求；requester_name 是提出人在
        名册里的姓名，不在名册里则留空。
        todo 为真时 question 是建任务的要求，meeting 为真时是查忙闲、约会议、改期或取消的要求。
        files_from 是要读其中文件和图片的消息 ID（见 file_reader），只用于群里的提问。
        """
        now = self._clock()
        # 平台可能延迟推送，按消息本身的时间判断是否过时
        asked_at = min(message.created_at or now, now)
        extra = {"private_to": private_to} if private_to else {}
        if files_from:
            extra["files_from"] = list(files_from)
        if write_to:
            extra = {"write_to": write_to, "requester": message.sender_id,
                     "requester_name": requester_name}
        if todo or meeting:
            extra = {"todo" if todo else "meeting": True, "requester": message.sender_id, "requester_name": requester_name,
                     "mentions": list(message.mentions), "reply_to": message.reply_to}
        return self._add(message.message_id, message.chat_id, question, asked_at, **extra)

    def add_scheduled(self, task: dict, due: float) -> bool:
        """排入一次定时运行；同一任务当天已排过时返回 False。"""
        return self._add(
            run_id(task, due), task["group_id"], task["prompt"], due,
            schedule_id=task["id"], schedule=task["name"], patrol=task.get("patrol", False),
        )

    def _add(
        self, job_id: str, group_id: str, question: str, asked_at: float, **extra
    ) -> bool:
        now = self._clock()
        with file_lock(self.path):
            jobs = [
                job for job in self._load()
                if job["status"] in (QUEUED, RUNNING)
                or now - job["finished_at"] < KEEP_FINISHED_SECONDS
            ]
            if any(job["message_id"] == job_id for job in jobs):
                return False
            jobs.append({
                "message_id": job_id,
                "group_id": group_id,
                "question": question,
                "asked_at": asked_at,
                "status": QUEUED,
                "attempts": 0,
                "reason": "",
                "draft_id": "",
                "finished_at": None,
                **extra,
            })
            write_json(self.path, jobs)
        return True

    def recover(self) -> list[dict]:
        """上次中断时正在处理的任务重新排队，超过次数则放弃并返回。"""
        abandoned = []
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if job["status"] != RUNNING:
                    continue
                if job["attempts"] < MAX_ATTEMPTS:
                    job["status"] = QUEUED
                else:
                    self._close(job, FAILED, "服务多次中断，已放弃")
                    abandoned.append(dict(job))
            write_json(self.path, jobs)
        return abandoned

    def claim(self, wanted: Callable[[dict], bool] = lambda job: True) -> dict | None:
        """取最早的一条排队任务并标为处理中。wanted 为假的留在队列里。"""
        now = self._clock()
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if job["status"] == QUEUED and job.get("not_before", 0) <= now and wanted(job):
                    job["status"] = RUNNING
                    job["attempts"] += 1
                    write_json(self.path, jobs)
                    return dict(job)
        return None

    def postpone(self, message_id: str, seconds: float) -> None:
        """退回排队，过一会儿再处理，不算一次尝试。"""
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if job["message_id"] == message_id:
                    job.update(status=QUEUED, attempts=job["attempts"] - 1,
                               not_before=self._clock() + seconds)
            write_json(self.path, jobs)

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
        limit = MAX_LATE_SECONDS if is_scheduled(job) else MAX_AGE_SECONDS
        return self._clock() - job["asked_at"] > limit


class AutoDrafter:
    """后台线程：一次只处理一条任务。

    generate(job) 返回回复文字和要随草稿保存的参考做法（DraftQueue.add 的参数）；patrol(job) 做一次巡检，返回提醒文字和所提到的
    消息 ID，没有发现则文字为空，此时不建草稿、不通知任何人。deliver(draft_id, actor) 送审并返回
    审批人姓名；send(draft_id) 把获准直接回复的草稿发到群里，不给则全部送审；alert(text) 私聊通知直属上级，返回是否送达。

    questions 为真才处理被 @ 的问题；collect 给定时才处理定时任务，它把
    到点的任务排入队列并返回要告诉上级的话。usage 给定时检查用量预警。
    groups 非空时只处理这些群的任务。check(job) 在起草前、以及恢复上次
    存下的草稿前调用，任务已不该继续时抛 ValueError。
    private 给定时才处理私聊提问；groups 对它的限制由它自己处理。
    writing 给定时才处理写资料的要求，tasking 给定时才处理建任务的，booking 给定时才处理会议的；submitted(提议 ID)
    表示卡片已经发过。group_name(群 ID) 返回给上级看的群名。
    """

    def __init__(
        self,
        queue: JobQueue,
        coworker: CoworkerStore,
        drafts: DraftQueue,
        audit: AuditLog,
        generate: Callable[[dict], tuple[str, dict]],
        deliver: Callable[[str, str], str],
        alert: Callable[[str], object],
        questions: bool = True,
        collect: Callable[[], list[str]] | None = None,
        usage: UsageLog | None = None,
        groups: Collection[str] = (),
        check: Callable[[dict], None] = lambda job: None,
        patrol: Callable[[dict], tuple[str, list[str]]] | None = None,
        send: Callable[[str], object] | None = None,
        private: PrivateChat | None = None,
        writing: Writing | None = None,
        submitted: Callable[[str], bool] = lambda proposal_id: False,
        tasking: Tasking | None = None,
        booking: Booking | None = None,
        group_name: Callable[[str], str] = str,
    ):
        self.queue = queue
        self.coworker = coworker
        self.drafts = drafts
        self.audit = audit
        self._generate = generate
        self._deliver = deliver
        self._alert = alert
        self._questions = questions
        self._collect = collect
        self._usage = usage
        self._groups = groups
        self._check = check
        self._patrol = patrol
        self._send = send
        self._private = private
        self._writing = writing
        self._tasking = tasking
        self._booking = booking
        self._submitted = submitted
        self._group_name = group_name
        self._collect_error = ""
        self._failures = 0
        self.busy = threading.Lock()  # 处理任务期间占用，见 learning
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
                        for job in self.queue.recover():
                            self._report_scheduled(job, job["status"], job["reason"])
                            self._report_private(job, job["status"])
                            self._report_request(job, job["status"])
                        recovered = True
                    self._collect_due()
                    job = self.queue.claim(self._wanted)
                    if job is not None:
                        with self.busy:
                            self.process(job)
                        continue
                except Exception as exc:  # 磁盘等故障不能让线程退出
                    print(f"[auto] 任务队列出错：{type(exc).__name__}: {exc}", file=sys.stderr)
                self._wake.wait(POLL_SECONDS)

    def _wanted(self, job: dict) -> bool:
        """重启时关掉了开关或缩小了群范围，队列里剩下的相应任务不再处理。"""
        if is_private(job):
            return self._questions and self._private is not None
        if (is_write(job) or is_todo(job) or is_meeting(job)) and self._handler(job) is None:
            return False
        if self._groups and job["group_id"] not in self._groups:
            return False
        return self._collect is not None if is_scheduled(job) else self._questions

    def _handler(self, job: dict) -> Writing | Tasking | Booking | None:
        """处理写资料、建任务或会议的要求的，都是整理成提议另走审批；普通提问返回 None。"""
        if is_meeting(job):
            return self._booking
        return self._writing if is_write(job) else self._tasking if is_todo(job) else None

    def _collect_due(self) -> None:
        """排入到点的定时任务。出错只打印，不影响已在队列里的任务。"""
        if self._collect is None:
            return
        try:
            notes = self._collect()
            self._collect_error = ""
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if error != self._collect_error:  # 每隔几秒就会重试，同样的错只打印一次
                print(f"[schedule] 检查定时任务出错：{error}", file=sys.stderr)
            self._collect_error = error
            return
        for note in notes:
            self._alert(note)

    def process(self, job: dict) -> None:
        draft_id, direct, error = "", False, None
        try:
            handler = self._handler(job)
            draft = self._propose(handler, job) if handler is not None else self._draft(job)
            if handler is not None:
                status, reason = DONE, ""
            elif draft is None:
                status, reason = DONE, "没有发现需要提醒的事"
            else:
                draft_id = draft["id"]
                direct = self._release(job, draft)
                if direct:
                    self._send(draft_id)
                    print(f"[auto] 草稿 [{draft_id}] 已直接回复")
                else:
                    names = self._send_for_approval(draft)
                    print(f"[auto] 草稿 [{draft_id}] 已生成"
                          + (f"，审批卡片已发给 {names}" if names else ""))
                status, reason = DONE, ""
        except RateLimited as exc:
            if is_scheduled(job):  # 没有人会重新问一次，所以等等再试，直到过时
                self.queue.postpone(job["message_id"], RATE_LIMIT_WAIT_SECONDS)
                return
            status, reason, error = SKIPPED, str(exc), exc
        except ValueError as exc:  # 未授权、超限、过时等，属正常跳过
            status, reason, error = SKIPPED, str(exc), exc
        except ModelError as exc:
            status, reason, error = FAILED, str(exc), exc
        except Exception as exc:
            status, reason, error = FAILED, f"{type(exc).__name__}: {exc}", exc
        if draft_id and status != DONE:
            status = FAILED
            reason = (f"私聊回复没有发出：{reason}" if is_private(job) else
                      f"直接回复没有发出，请先到群里确认，没收到再运行 feishu send-draft 重试：{reason}"
                      if direct else
                      f"草稿已生成但审批卡片未发出，可运行 feishu request-approval 重发：{reason}")
        self.queue.finish(job["message_id"], status, reason, draft_id)
        if status != DONE:
            print(f"[auto] 任务 {job['message_id']} {status}：{reason}", file=sys.stderr)
        self.audit.append(
            "auto-draft", "draft.auto", job["message_id"],
            f"group={job['group_id']} status={status} draft={draft_id or '-'}", via="auto",
        )
        if is_scheduled(job):
            self._report_scheduled(job, status, reason)
        else:
            self._track(status)
        self._report_private(job, status, error)
        self._report_request(job, status, error)
        self._check_usage()

    def _propose(self, handler: Writing | Tasking | Booking, job: dict) -> None:
        if self.queue.is_stale(job):
            raise ValueError("消息已过时，不再处理")
        handler.propose(job, self._submitted)

    def _report_request(self, job: dict, status: str, error: Exception | None = None) -> None:
        if status != DONE and (handler := self._handler(job)) is not None:
            handler.report_failure(job, error)

    def _draft(self, job: dict) -> dict | None:
        """为任务建草稿；巡检没有发现时返回 None。"""
        existing = self.drafts.find_reply(job["message_id"])
        # 已放行、还没发出就中断的，按未处理完对待：没过时就接着发
        unsent = existing is not None and self._is_released(existing)
        if existing is not None and existing["status"] != PENDING and not unsent:
            return existing  # 中断前已送审并有结论
        if self.queue.is_stale(job):
            raise ValueError(("定时任务" if is_scheduled(job) else "消息") + "已过时，" + (
                f"草稿 [{existing['id']}] 保留但不再自动{'发送' if unsent else '送审'}" if existing else "不再起草"))
        self._check(job)
        if existing is not None:  # 上次存完草稿后中断
            if is_private(job):
                self._private.recheck(existing)
            return existing
        # 生成前读取：生成期间才标为外部群的，草稿不带标记，之后批准会被拒绝
        external = job["group_id"] in self.coworker.load().profile.external_groups
        about: list[str] = []
        practice: dict = {}
        if job.get("patrol"):
            content, about = self._patrol(job)
            if not content:
                return None
        elif is_private(job):
            content, practice = self._private.generate(job)
        else:
            content, practice = self._generate(job)
        with self.coworker.locked():  # 生成期间可能被停用或移出白名单
            onboarding = self.coworker.load()
            decision = (self._private.authorize(onboarding, job["private_to"]) if is_private(job)
                        else authorize_group_action(onboarding, job["group_id"], DRAFT_REPLY_SCOPE))
            if not decision.allowed:
                raise ValueError(decision.reason)
            if is_scheduled(job):
                source = {"run_id": job["message_id"], "schedule": self._run_name(job)}
            else:
                source = {"reply_to": job["message_id"]}
            return self.drafts.add(
                content, job["group_id"], onboarding.profile.name,
                question=job["question"], external=external, about=about,
                **practice, **source,
            )

    @staticmethod
    def _run_name(job: dict) -> str:
        return f"「{job['schedule']}」{datetime.fromtimestamp(job['asked_at']):%Y-%m-%d %H:%M}"

    @staticmethod
    def _is_released(draft: dict) -> bool:
        return draft["status"] == SENDABLE and draft["decided_by"] == AUTO_REPLY

    def _release(self, job: dict, draft: dict) -> bool:
        """档案授权直接回复时放行草稿，返回是否应直接发送。"""
        if self._send is None or is_scheduled(job):
            return False
        if self._is_released(draft):
            return True
        if draft["status"] != PENDING:
            return False
        with self.coworker.locked():  # 生成期间授权可能被收回，收回了就送审
            onboarding = self.coworker.load()
            if is_private(job):
                decision = self._private.authorize_reply(onboarding, draft)
                if not decision.allowed:  # 私聊从不送审，直接作罢
                    raise ValueError(decision.reason)
            elif not authorize_auto_reply(onboarding, draft).allowed:
                return False
            self.drafts.approve_auto(
                draft["id"], f"supervisor={onboarding.profile.supervisor}")
        return True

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

    def _report_scheduled(self, job: dict, status: str, reason: str) -> None:
        """定时任务没有提问人会发现它没跑，所以每次没成都告诉上级。"""
        if is_scheduled(job) and status != DONE:
            self._alert(f"定时任务{self._run_name(job)} 这次没有完成：{reason}")

    def _report_private(self, job: dict, status: str, error: Exception | None = None) -> None:
        """私聊里只有提问人在等，没答成就告诉本人。"""
        if is_private(job) and status != DONE and self._private is not None:
            self._private.report_failure(job, error)

    def _check_usage(self) -> None:
        """每个限额到预警线、到上限时各通知一次；没送达则下个任务后再试。"""
        if self._usage is None:
            return
        for alert in self._usage.pending_alerts():
            limit = alert.limit
            where = f"群「{self._group_name(limit.group)}」" if limit.group else ""
            text = where + limit.describe(alert.used) + (
                "，含定时任务。" if (limit.unit, limit.group) == (CALLS, "") else "。") + (
                f"已到上限，{where}{'今天' if limit.period == DAY else '本月'}不再调用模型，提问人会收到固定说明；"
                f"{'零点后' if limit.period == DAY else '下月 1 日'}恢复。"
                if alert.level == ALERT_FULL else "到上限后就不再调用模型，提问人会收到固定说明。"
            ) + "要调整上限，请联系管理员。"
            if self._alert(text):
                self._usage.mark_alerted(alert)
                self.audit.append(
                    "auto-draft", "usage.alert", alert.level,
                    f"{limit.period} {limit.unit}={alert.used}/{limit.value} group={limit.group or '-'}",
                    via="auto")
