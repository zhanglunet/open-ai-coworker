"""自动起草：被 @ 的消息和到点的定时任务排队，后台起草并送审（方案见 docs/MODEL-DESIGN.md）。

结果都先存为草稿。档案授权直接回复的群，被 @ 提问的草稿随即发出；其余（未授权的群、
定时任务、巡检）送审，批准后才发；定时任务所在的群开了免审的除外（见 exemptions），
设定时已批准过原文的固定内容也除外（见 scheduling）。在等人批准或没答成时，群里回提问人一句固定说明，同一条提问最多一句。
提问被撤回的，排队的取消，还没发出的不再发。不同的群同时处理，同一个群按先后顺序。
请它写资料、建任务、约会议的要求（见 writing、tasking、booking）也在这里排队整理，另走自己的审批，不建草稿。
查审批进度、代拟审批单（见 applying）和审批预审（见 prechecking）同样排队，结果只私聊。
私聊查邮件、拟回信（见 mailing）也在这里排队，结果只给提出的人。
私聊提问（见 private_chat）只对档案点名的人开放，直接回复。
本来会直接发的回答，发出前先判断是否涉及档案登记的话题（见 screening），涉及的改送确认人，批准才发。
任务存 jobs.json，按消息 ID（定时任务按运行编号）去重；处理完即删掉问题原文。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Collection, Mapping

from .applying import Applying
from .audit import AuditLog
from .booking import Booking
from .coworker import CoworkerStore
from .drafts import AUTO_REPLY, EXEMPT, PENDING, PRESET, RECALLED, SENDABLE, DraftQueue, SENT
from .exemption_rules import SCHEDULE as EXEMPT_SCHEDULE
from .exemptions import Exempter
from .feishu import ApprovalTask
from .im import TEXT_TYPES, InboundMessage, remove_mention
from .making import Making
from .mailing import Mailing
from .minutes import MinutesError
from .model import ModelError
from .onboarding import Onboarding
from .permissions import DRAFT_REPLY_SCOPE, authorize_auto_reply, authorize_group_action
from .prechecking import Prechecking
from .private_chat import CONFIRM_NOTE, FAILED_NOTE, PrivateChat
from .search_service import QueryRefused, SearchError
from .schedules import late_limit, run_id
from .scheduling import Scheduling
from .storage import file_lock, write_json
from .tasking import RESEND_SECONDS, Tasking
from .topics import needs_confirmation
from .usage import ALERT_FULL, CALLS, DAY, QuotaExceeded, RateLimited, UsageLog
from .writing import Writing

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
RECALLED_REASON = "提问已撤回"

MAX_ATTEMPTS = 2
MAX_AGE_SECONDS = 30 * 60
PRECHECK_MAX_AGE_SECONDS = 24 * 3600  # 审批单多半要等一阵才有人处理；处理前会再核对还用不用预审
KEEP_FINISHED_SECONDS = 7 * 86400  # 须长于平台重复推送的时限，去重才有效
ALERT_AFTER_FAILURES = 3
POLL_SECONDS = 2
RATE_LIMIT_WAIT_SECONDS = 60
PARALLEL_ENV = "COWORKER_PARALLEL_JOBS"
DEFAULT_PARALLEL = 3
MAX_PARALLEL = 10

# 回在提问下面的固定说明，不含 AI 生成的内容，所以不走草稿门。群里可能有外部人员，不写姓名
WAITING_NOTE = "回答已经起草好，正在等负责人批准，批准后会发在这里。一天内没有等到，就是没有获批，请直接问负责人。"
WAITING_PRIVATE_NOTE = "回答已经起草好，正在等负责人批准，批准后会私聊发给你。一天内没有等到，就是没有获批，请直接问负责人。"
PRIVATE_NOTE = "这个回答不适合发在群里，已经私聊发给你。"
STALE_NOTE = "这个问题排队太久，没有处理。还需要的话，请重新 @ 我。"
NOT_SUBMITTED_NOTE = "回答已经起草好，但没能送去审批，请联系管理员。"
NOT_SENT_NOTE = "回答已经写好，但没能确认发出。没有看到的话，请联系管理员。"

# 收到提问时加的表情（飞书的 emoji_type，区分大小写）
WORKING_EMOJI = "OnIt"
QUEUED_EMOJI = "OneSecond"


class TooLate(ValueError):
    """排队超过时限，不再处理。"""


class Recalled(ValueError):
    """提问已被撤回。"""


def parallel_from_env(env: Mapping[str, str] | None = None) -> int:
    """最多同时处理几个群的任务。"""
    raw = (os.environ if env is None else env).get(PARALLEL_ENV, "").strip()
    if not raw:
        return DEFAULT_PARALLEL
    if not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= MAX_PARALLEL):
        raise ValueError(f"环境变量 {PARALLEL_ENV} 须是 1 到 {MAX_PARALLEL} 的整数")
    return int(raw)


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


def can_respond(onboarding: Onboarding, group_id: str) -> bool:
    """能否在这个群里加表情、回固定说明：须在职、在白名单，且群里的提问获准交给模型。"""
    return (group_id in onboarding.profile.model_groups
            and authorize_group_action(onboarding, group_id, DRAFT_REPLY_SCOPE).allowed)


def note_key(message_id: str) -> str:
    """固定说明的去重编号；飞书限 50 个字符。"""
    return f"note-{hashlib.sha256(message_id.encode()).hexdigest()[:32]}"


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


def is_filing(job: dict) -> bool:
    return bool(job.get("filing"))


def is_work(job: dict) -> bool:
    return bool(job.get("work"))


def is_timer(job: dict) -> bool:
    return bool(job.get("timer"))


def is_mail(job: dict) -> bool:
    return bool(job.get("mail"))


def is_precheck(job: dict) -> bool:
    return bool(job.get("approver"))


class Busy:
    """多个任务可以同时处理；with 本身是独占，要等手头的任务都做完，等待期间不开始新任务。"""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._jobs = self._waiting = 0
        self._exclusive = False

    @contextmanager
    def job(self):
        with self._changed:
            self._changed.wait_for(lambda: not self._exclusive and not self._waiting)
            self._jobs += 1
        try:
            yield
        finally:
            with self._changed:
                self._jobs -= 1
                self._changed.notify_all()

    def __enter__(self) -> None:
        with self._changed:
            self._waiting += 1
            try:
                self._changed.wait_for(lambda: not self._exclusive and not self._jobs)
                self._exclusive = True
            finally:
                self._waiting -= 1

    def __exit__(self, *exc) -> None:
        with self._changed:
            self._exclusive = False
            self._changed.notify_all()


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
        meeting: bool = False, filing: bool = False, mail: bool = False, search: bool = False,
        minutes: bool = False,
        work: bool = False,
        timer: bool = False,
    ) -> bool:
        """排入一条任务；同一条消息已有任务时返回 False。

        private_to 是私聊提问人的名册人员 ID，群里的提问不填；群里的提问记下提问人的 open_id（asker），
        用来判定限定了谁能问的资料。
        write_to 是要写的资料名称，此时 question 是写入要求；requester_name 是提出人在
        名册里的姓名，不在名册里则留空。
        todo 为真时 question 是建任务的要求，meeting 为真时是查忙闲、约会议、改期或取消的要求，
        filing 为真时是查审批进度或代拟审批单的要求，mail 为真时是私聊里查邮件、拟回信的要求。
        work 为真时是做 PPT 或信息图的要求，timer 为真时是设定时消息的要求。
        search 为真时 question 是「上网查：……」（见 search_answer），照常建草稿。
        minutes 为真时 question 里有妙记链接（见 minutes），也照常建草稿，但一律送审。
        files_from 是要读其中文件和图片的消息 ID（见 file_reader），只用于群里的提问。
        """
        now = self._clock()
        # 平台可能延迟推送，按消息本身的时间判断是否过时
        asked_at = min(message.created_at or now, now)
        extra = {"private_to": private_to} if private_to else {"asker": message.sender_id}
        if message.thread_id and not private_to:  # 在话题里问的，回答时优先看这个话题
            extra.update(thread_id=message.thread_id, root_id=message.root_id)
        if search:
            extra["search"] = True
        if minutes:
            extra["minutes"] = True
        if files_from:
            extra["files_from"] = list(files_from)
        if write_to:
            extra = {"write_to": write_to, "requester": message.sender_id,
                     "requester_name": requester_name}
        if kind := "todo" if todo else "meeting" if meeting else "filing" if filing else "mail" if mail else "work" if work else "timer" if timer else "":
            extra = {kind: True, "requester": message.sender_id, "requester_name": requester_name,
                     "mentions": list(message.mentions), "reply_to": message.reply_to}
        return self._add(message.message_id, message.chat_id, question, asked_at, **extra)

    def add_scheduled(self, task: dict, due: float) -> bool:
        """排入一次定时运行；同一任务当天已排过时返回 False。"""
        return self._add(
            run_id(task, due), task["group_id"], task["prompt"], due,
            schedule_id=task["id"], schedule=task["name"], patrol=task.get("patrol", False),
            **({"fixed": True} if task.get("text") else {}),
        )

    def add_precheck(self, task: ApprovalTask) -> bool:
        """排入一次审批预审；同一个审批任务已排过时返回 False。"""
        now = self._clock()
        return self._add(
            f"approval:{task.task_id}", f"approval:{task.code}", "", min(task.time or now, now),
            code=task.code, instance_code=task.instance_code, task_id=task.task_id, approver=task.open_id)

    def _is_kept(self, job: dict) -> bool:
        return (job["status"] in (QUEUED, RUNNING)
                or self._clock() - job["finished_at"] < KEEP_FINISHED_SECONDS)

    def _add(
        self, job_id: str, group_id: str, question: str, asked_at: float, **extra
    ) -> bool:
        with file_lock(self.path):
            jobs = [job for job in self._load() if self._is_kept(job)]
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
                if job.get("recalled"):
                    self._close(job, SKIPPED, RECALLED_REASON)
                elif job["attempts"] < MAX_ATTEMPTS:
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
                    job["started_at"] = now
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

    def recall(self, message_id: str, group_id: str) -> bool:
        """提问被撤回：排队的取消，处理中的做上记号，由处理者停下。

        撤回可能比提问先到：没有这条任务时只记下消息 ID，提问到了也不再处理，返回 False。
        """
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if (job["message_id"], job["group_id"]) == (message_id, group_id):
                    job["recalled"] = True
                    if job["status"] == QUEUED:
                        self._close(job, SKIPPED, RECALLED_REASON)
                    write_json(self.path, jobs)
                    return True
            if all(job["message_id"] != message_id for job in jobs):
                now = self._clock()
                jobs = [job for job in jobs if self._is_kept(job)] + [{
                    "message_id": message_id, "group_id": group_id, "question": "", "asked_at": now,
                    "status": SKIPPED, "attempts": 0, "reason": RECALLED_REASON, "draft_id": "",
                    "finished_at": now, "recalled": True, "unseen": True,
                }]
                write_json(self.path, jobs)
        return False

    def is_recalled(self, message_id: str) -> bool:
        return any(job["message_id"] == message_id and job.get("recalled") for job in self._load())

    def take_notice(self, message_id: str) -> bool:
        """占用这条提问唯一一次固定说明的机会；说过了或已撤回则返回 False。

        先记下再发：发送时中断会少说一句，但不会说两遍。
        """
        with file_lock(self.path):
            jobs = self._load()
            for job in jobs:
                if job["message_id"] == message_id and not job.get("noticed") and not job.get("recalled"):
                    job["noticed"] = True
                    write_json(self.path, jobs)
                    return True
        return False

    def must_wait(self, message_id: str, parallel: int) -> bool:
        """前面是否还有任务要先做：同一个群的，或同时处理的名额已满。"""
        ahead = []
        for job in self._load():
            if job["message_id"] == message_id:
                return len({j["group_id"] for j in ahead}) >= parallel or any(
                    j["group_id"] == job["group_id"] for j in ahead)
            if job["status"] in (QUEUED, RUNNING) and job.get("not_before", 0) <= self._clock():
                ahead.append(job)
        return False

    def is_stale(self, job: dict) -> bool:
        limit = (late_limit(bool(job.get("fixed"))) if is_scheduled(job) else PRECHECK_MAX_AGE_SECONDS if is_precheck(job)
                 else MAX_AGE_SECONDS)
        return self._clock() - job["asked_at"] > limit


class AutoDrafter:
    """后台线程：不同的群同时处理，最多 parallel 条；同一个群一次一条，按先后顺序。

    generate(job) 返回回复文字和要随草稿保存的参考做法（DraftQueue.add 的参数）；patrol(job) 做一次巡检，返回提醒文字和所提到的
    消息 ID，没有发现则文字为空，此时不建草稿、不通知任何人。deliver(draft_id, actor) 送审并返回
    审批人姓名；send(draft_id) 把获准直接回复的草稿发到群里，不给则全部送审；alert(text) 私聊通知直属上级，返回是否送达。

    questions 为真才处理被 @ 的问题；collect 给定时才处理定时任务，它把
    到点的任务排入队列并返回要告诉上级的话。usage 给定时检查用量预警。
    groups 非空时只处理这些群的任务。check(job) 在起草前、以及恢复上次
    存下的草稿前调用，任务已不该继续时抛 ValueError。
    private 给定时才处理私聊提问；groups 对它的限制由它自己处理。
    writing 给定时才处理写资料的要求，tasking 给定时才处理建任务的，booking 给定时才处理会议的，
    applying 给定时才处理查审批和代拟的，prechecking 给定时才预审，mailing 给定时才处理邮件的，making 给定时才处理做 PPT 和图片的，
    scheduling 给定时才处理设定时消息的，并让固定内容到点照发；submitted(提议 ID)
    表示卡片已经发过。group_name(群 ID) 返回给上级看的群名。
    reply_note(任务, 文字) 在群里的提问下面回一句固定说明，不给则不说。withdraw(消息 ID) 作废这条消息
    已有的、还没发出的草稿和还没批准的提议。
    screen(任务, 回答, 随草稿保存的参数) 判断一条要直接发的回答是否涉及要先确认的话题，返回要一起保存的结果；不给则不判断，
    此时登记了话题的，一律送审。
    exempter 给定时，免审的群里定时起草的消息直接发，并每天汇总给直属上级。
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
        reply_note: Callable[[dict, str], object] | None = None,
        withdraw: Callable[[str], object] | None = None,
        parallel: int = 1,
        applying: Applying | None = None,
        prechecking: Prechecking | None = None,
        mailing: Mailing | None = None,
        exempter: Exempter | None = None,
        making: Making | None = None,
        screen: Callable[[dict, str, dict], dict] | None = None,
        scheduling: Scheduling | None = None,
    ):
        self._scheduling = scheduling
        self._exempter = exempter
        self._making = making
        self._screen = screen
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
        self._applying = applying
        self._prechecking = prechecking
        self._mailing = mailing
        self._submitted = submitted
        self._group_name = group_name
        self._reply_note = reply_note
        self._withdraw = withdraw or drafts.withdraw
        self.parallel = parallel
        self._active: dict[threading.Thread, str] = {}  # 正在处理的线程 -> 群
        self._slots = threading.Lock()
        self._tally = threading.Lock()  # 失败计数和用量预警由各线程共用
        self._collect_error = ""
        self._failures = 0
        self.busy = Busy()  # 处理任务期间占用，见 learning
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
            try:
                self._loop()
            finally:  # 手头的做完再放开锁，免得别的进程以为它们中断了
                with self._slots:
                    threads = list(self._active)
                for thread in threads:
                    thread.join()

    def _loop(self) -> None:
        recovered = False
        while not self._stop.is_set():
            self._wake.clear()
            try:
                if not recovered:
                    for job in self.queue.recover():
                        self._report_scheduled(job, job["status"], job["reason"])
                        self._report_private(job, job["status"])
                        self._report_request(job, job["status"])
                        self._report_group(job, FAILED_NOTE)
                    recovered = True
                self._collect_due()
                self._start_jobs()
                if self._applying is not None:  # 没人确认的审批单一过期就删掉内容，不等下次有人代拟
                    self._applying.filings.purge()
                if self._making is not None:
                    self._making.works.purge()
                if self._scheduling is not None:
                    self._scheduling.expire()
                if self._exempter is not None:
                    self._exempter.report()
            except Exception as exc:  # 磁盘等故障不能让线程退出
                print(f"[auto] 任务队列出错：{type(exc).__name__}: {exc}", file=sys.stderr)
            self._wake.wait(POLL_SECONDS)

    def _start_jobs(self) -> None:
        while True:
            with self._slots:
                groups = set(self._active.values())  # 每个群至多一条，所以也是条数
            if len(groups) >= self.parallel:
                return
            job = self.queue.claim(lambda job: job["group_id"] not in groups and self._wanted(job))
            if job is None:
                return
            thread = threading.Thread(target=self._work, args=(job,), name="auto-draft-job", daemon=True)
            with self._slots:
                self._active[thread] = job["group_id"]
            thread.start()

    def _work(self, job: dict) -> None:
        try:
            with self.busy.job():
                self.process(job)
        except Exception as exc:
            print(f"[auto] 任务队列出错：{type(exc).__name__}: {exc}", file=sys.stderr)
        finally:
            with self._slots:
                del self._active[threading.current_thread()]
            self._wake.set()

    def _wanted(self, job: dict) -> bool:
        """重启时关掉了开关或缩小了群范围，队列里剩下的相应任务不再处理。"""
        if is_private(job):
            return self._questions and self._private is not None
        if self._is_request(job) and self._handler(job) is None:
            return False
        if self._groups and job["group_id"] not in self._groups:
            return False
        return self._collect is not None if is_scheduled(job) else self._questions

    @staticmethod
    def _is_request(job: dict) -> bool:
        return any(kind(job) for kind in (is_write, is_todo, is_meeting, is_filing, is_precheck, is_mail, is_work, is_timer))

    def _handler(self, job: dict) -> Writing | Tasking | Booking | Applying | Prechecking | Mailing | Making | Scheduling | None:
        """处理写资料、建任务、会议、审批、邮件、PPT 和图片、设定时消息的，都不建草稿，另走各自的流程；普通提问返回 None。"""
        if is_filing(job):
            return self._applying
        if is_precheck(job):
            return self._prechecking
        if is_mail(job):
            return self._mailing
        if is_work(job):
            return self._making
        if is_timer(job):
            return self._scheduling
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
                    print(f"[auto] 草稿 [{draft_id}] 已直接{'发出' if is_scheduled(job) else '回复'}")
                else:
                    self._stop_if_recalled(job)
                    names = self._send_for_approval(draft)
                    print(f"[auto] 草稿 [{draft_id}] 已生成"
                          + (f"，审批卡片已发给 {names}" if names else ""))
                status, reason = DONE, ""
        except RateLimited as exc:
            if is_scheduled(job) or is_precheck(job):  # 没有人会重新问一次，所以等等再试，直到过时
                self.queue.postpone(job["message_id"], RATE_LIMIT_WAIT_SECONDS)
                return
            status, reason, error = SKIPPED, str(exc), exc
        except ValueError as exc:  # 未授权、超限、过时等，属正常跳过
            status, reason, error = SKIPPED, str(exc), exc
        except (ModelError, SearchError) as exc:
            status, reason, error = FAILED, str(exc), exc
        except Exception as exc:
            status, reason, error = FAILED, f"{type(exc).__name__}: {exc}", exc
        if not is_scheduled(job) and self.queue.is_recalled(job["message_id"]):
            self._withdraw(job["message_id"])
            if status != DONE:
                status, reason, error = SKIPPED, RECALLED_REASON, Recalled(RECALLED_REASON)
        if draft_id and status != DONE and not isinstance(error, Recalled):
            status = FAILED
            reason = (f"私聊回复没有发出：{reason}" if is_private(job) and direct else
                      f"直接{'发送' if is_scheduled(job) else '回复'}没有发出，请先到群里确认，没收到再运行 feishu send-draft 重试：{reason}"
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
            with self._tally:
                self._track(status)
        if not isinstance(error, Recalled):
            self._report_private(job, status, error, draft_id, direct)
            self._report_request(job, status, error)
            self._report_group(job, self._group_note(status, draft_id, direct, error))
        with self._tally:
            self._check_usage()

    def _stop_if_recalled(self, job: dict) -> None:
        if not is_scheduled(job) and self.queue.is_recalled(job["message_id"]):
            raise Recalled(RECALLED_REASON)

    def _group_note(self, status: str, draft_id: str, direct: bool, error: Exception | None) -> str:
        """这次的结果要不要在群里说明；已经答了的不用。"""
        if draft_id and status == DONE:
            draft = self.drafts.get(draft_id)
            private = bool(draft.get("answer_to"))
            if draft["status"] == PENDING:
                return WAITING_PRIVATE_NOTE if private else WAITING_NOTE
            return PRIVATE_NOTE if private and draft["status"] == SENT else ""
        if status == DONE:
            return ""
        if draft_id:
            return NOT_SENT_NOTE if direct else NOT_SUBMITTED_NOTE
        if isinstance(error, TooLate):
            return STALE_NOTE
        if isinstance(error, (QuotaExceeded, QueryRefused, SearchError, MinutesError)):
            return error.notice
        return FAILED_NOTE

    def _report_group(self, job: dict, text: str) -> None:
        """在群里的提问下面回一句固定说明。私聊提问和各种要求另有私聊告知。

        已停用、移出白名单或没有获准使用模型的群不回应。
        """
        if not text or self._reply_note is None or any(
                (is_scheduled(job), is_private(job), self._is_request(job))):
            return
        if not can_respond(self.coworker.load(), job["group_id"]) or not self.queue.take_notice(job["message_id"]):
            return
        try:
            self._reply_note(job, text)
        except Exception as exc:  # 说明发不出去，不影响任务本身的结果
            print(f"[auto] 没能告诉提问人 {job['message_id']}：{exc}", file=sys.stderr)
            return
        self.audit.append("auto-draft", "notice.send", job["message_id"], f"group={job['group_id']}", via="auto")

    def _propose(self, handler: Writing | Tasking | Booking | Applying | Prechecking | Mailing | Making | Scheduling, job: dict) -> None:
        if self.queue.is_stale(job):
            raise TooLate("消息已过时，不再处理")
        handler.propose(job, self._submitted, lambda: self._stop_if_recalled(job))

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
            raise TooLate(("定时任务" if is_scheduled(job) else "消息") + "已过时，" + (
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
        if self._screen is not None and self._would_send(job, practice):
            self._stop_if_recalled(job)
            practice = {**practice, **self._screen(job, content, practice)}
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
            draft = self.drafts.add(
                content, job["group_id"], onboarding.profile.name,
                question=job["question"], external=external, about=about,
                **practice, **source,
            )
        if is_scheduled(job):
            try:
                self._check(job)  # 起草期间可能被取消
            except ValueError:
                self.drafts.cancel_schedule(job["schedule_id"])
                raise
        return draft

    def _would_send(self, job: dict, practice: dict) -> bool:
        """这条回答是不是本来会不经人看就发出。逐条送审的不用判断话题。"""
        if is_scheduled(job) or self._send is None:
            return False
        return is_private(job) or (not practice.get("minutes_note")
                                   and job["group_id"] in self.coworker.load().profile.auto_reply_groups)

    @staticmethod
    def _run_name(job: dict) -> str:
        return f"「{job['schedule']}」{datetime.fromtimestamp(job['asked_at']):%Y-%m-%d %H:%M}"

    @staticmethod
    def _is_released(draft: dict) -> bool:
        return draft["status"] == SENDABLE and draft["decided_by"] in (AUTO_REPLY, EXEMPT, PRESET)

    def _release(self, job: dict, draft: dict) -> bool:
        """档案授权直接回复时放行草稿，返回是否应直接发送。"""
        if self._send is None:
            return False
        if is_scheduled(job):
            if self._is_released(draft):  # 上次放行之后、发出之前中断了
                if time.time() - datetime.fromisoformat(draft["decided_at"]).timestamp() > RESEND_SECONDS:
                    raise ValueError("上次中断时可能已经发出，请先到群里看一下")
                return True
            # 批准的就是这段原文；取消了、内容变了的这次作罢，不改成送审
            if job.get("fixed") and draft["status"] == PENDING:
                if self._scheduling is None:
                    raise ValueError("服务没有启用在群里设定时消息")
                if self._scheduling.release(draft):
                    return True
            return (draft["status"] == PENDING and self._exempter is not None and not job.get("patrol")
                    and self._exempter.release(EXEMPT_SCHEDULE, draft["id"]).released)
        if self._is_released(draft):
            return True
        if draft["status"] != PENDING:
            return False
        self._stop_if_recalled(job)
        with self.coworker.locked():  # 生成期间授权可能被收回，收回了就送审
            onboarding = self.coworker.load()
            if is_private(job):
                decision = self._private.authorize_reply(onboarding, draft)
                if not decision.allowed:  # 不能发给他的，送审也没有用，直接作罢
                    raise ValueError(decision.reason)
                if needs_confirmation(onboarding.profile, draft):
                    return False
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
                self._alert(f"自动起草已连续失败 {ALERT_AFTER_FAILURES} 次，提问人只会收到一句固定说明。"
                            "请让管理员运行 model jobs 查看原因。")

    def _report_scheduled(self, job: dict, status: str, reason: str) -> None:
        """定时任务没有提问人会发现它没跑，所以每次没成都告诉上级。"""
        if is_scheduled(job) and status != DONE:
            self._alert(f"定时任务{self._run_name(job)} 这次没有完成：{reason}")

    def _report_private(
        self, job: dict, status: str, error: Exception | None = None, draft_id: str = "", direct: bool = False,
    ) -> None:
        """私聊里只有提问人在等，没答成、或要等人确认，就告诉本人。"""
        if not is_private(job) or self._private is None:
            return
        if status == DONE:
            if draft_id and self.drafts.get(draft_id)["status"] == PENDING and self.queue.take_notice(job["message_id"]):
                self._private.tell(job, CONFIRM_NOTE)
        elif draft_id and not direct:
            self._private.tell(job, NOT_SUBMITTED_NOTE)
        else:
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
