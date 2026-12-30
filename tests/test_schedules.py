"""定时任务与用量预警：触发时刻、不重不漏、送审、提醒。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import os
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import Inbox, InboundMessage, feishu, send_draft  # noqa: E402
from open_ai_coworker import inbox as inbox_module  # noqa: E402
from open_ai_coworker.cli import _auto_drafter  # noqa: E402
from open_ai_coworker.autodraft import AutoDrafter, JobQueue  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.schedules import (  # noqa: E402
    ScheduleStore,
    describe,
    due_times,
    next_time,
    parse_days,
    parse_time,
)
from open_ai_coworker.usage import Limit, UsageLog  # noqa: E402
from test_approvals import ApprovalCase, FeishuCase  # noqa: E402
from test_feishu import FakeTransport, allow, make_adapter, token_resp  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

PROMPT = "汇总昨天的进展和今天的安排"


def at(text):
    return datetime.fromisoformat(text).timestamp()


@contextlib.contextmanager
def timezone(name):
    try:
        with mock.patch.dict(os.environ, {"TZ": name}):
            time.tzset()
            yield
    finally:
        time.tzset()  # 此时环境变量已恢复


class TimesTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_days("1-3, 5"), [1, 2, 3, 5])
        self.assertEqual(describe({"days": [1, 7], "time": "09:00"}), "周一、周日 09:00")
        self.assertEqual(describe({"days": parse_days("1-7"), "time": "09:00"}), "每天 09:00")
        for text in ("", "0", "8", "5-1", "一", "1-", "1,,2"):
            with self.assertRaises(ValueError):
                parse_days(text)
        for text in ("9:00", "24:00", "09:60", "09:00:00", "０9:00", "09:00\n"):
            with self.assertRaises(ValueError):
                parse_time(text)

    def test_due_and_next(self):
        task = {"days": [1, 2, 3, 4, 5], "time": "09:00"}
        # 2026-01-09 是星期五：跨周末只有周五、周一两次
        due = due_times(task, at("2026-01-08T09:00"), at("2026-01-12T09:00"))
        self.assertEqual(due, [at("2026-01-09T09:00"), at("2026-01-12T09:00")])
        self.assertEqual(next_time(task, at("2026-01-09T09:00")), at("2026-01-12T09:00"))
        self.assertEqual(next_time(task, at("2026-01-09T08:59")), at("2026-01-09T09:00"))
        weekly = {"days": [5], "time": "09:00"}
        self.assertEqual(next_time(weekly, at("2026-01-09T09:00")), at("2026-01-16T09:00"))

    @unittest.skipUnless(hasattr(time, "tzset"), "需要 tzset")
    def test_uses_server_timezone(self):
        task = {"days": [1, 2, 3, 4, 5, 6, 7], "time": "09:00"}
        with timezone("CST-8"):
            self.assertEqual(next_time(task, 0), 3600)  # 1970-01-01 09:00 UTC+8

    @unittest.skipUnless(hasattr(time, "tzset"), "需要 tzset")
    def test_daylight_saving_runs_once_a_day(self):
        # 2026-03-08 跳过 02:30，2026-11-01 有两个 01:30
        with timezone("EST5EDT,M3.2.0,M11.1.0"):
            for clock, start, end in (("02:30", "2026-03-07T12:00", "2026-03-09T12:00"),
                                      ("01:30", "2026-10-31T12:00", "2026-11-02T12:00")):
                task = {"days": [1, 2, 3, 4, 5, 6, 7], "time": clock}
                due = due_times(task, at(start), at(end))
                self.assertEqual(len(due), 2)
                self.assertEqual(len({datetime.fromtimestamp(t).date() for t in due}), 2)


class ScheduleCase(ApprovalCase):
    """2026-01-05（星期一）08:00 建好每天 09:00 的任务。"""

    def setUp(self):
        super().setUp()
        self.now = at("2026-01-05T08:00")
        clock = lambda: self.now  # noqa: E731
        self.schedules = ScheduleStore(self.dir / "schedules.json", self.store.audit, clock)
        self.queue = JobQueue(self.dir / "jobs.json", clock)
        self.usage = UsageLog(self.dir / "usage.jsonl", 10, 5, clock)
        self.task = self.add()

    def add(self, name="晨报", group="g1", when="09:00", days="1-7"):
        return self.schedules.add(name, group, when, days, PROMPT, "admin")

    def collect(self, active=True, groups=None):
        return self.schedules.collect(self.queue.add_scheduled, active, groups)

    def job_ids(self):
        return [job["message_id"] for job in self.queue.list()]

    def run_id(self, day):
        return f"schedule-{self.task['id']}-{day}"

    def audit_actions(self):
        return [entry["action"] for entry in self.store.audit.all()]


class CollectTest(ScheduleCase):
    def test_queued_once_at_the_right_time(self):
        self.now = at("2026-01-05T08:59:59")
        self.assertEqual((self.collect(), self.job_ids()), ([], []))
        self.now += 1
        for _ in range(3):
            self.assertEqual(self.collect(), [])
        self.assertEqual(self.job_ids(), [self.run_id("2026-01-05")])
        self.now = at("2026-01-06T09:00:05")
        self.collect()
        self.assertEqual(self.job_ids()[1:], [self.run_id("2026-01-06")])
        self.assertEqual(self.queue.list()[1]["asked_at"], at("2026-01-06T09:00"))

    def test_time_already_passed_today_waits_for_tomorrow(self):
        self.add(when="07:00")
        self.collect()
        self.assertEqual(self.job_ids(), [])

    def test_restart_catches_up_recent_run(self):
        self.now = at("2026-01-05T11:59")
        self.assertEqual(self.collect(), [])
        self.assertEqual(self.job_ids(), [self.run_id("2026-01-05")])

    def test_crash_between_queueing_and_recording(self):
        self.now = at("2026-01-05T09:00")
        with mock.patch("open_ai_coworker.schedules.write_json", side_effect=OSError):
            with self.assertRaises(OSError):
                self.collect()
        self.collect()
        self.assertEqual(self.job_ids(), [self.run_id("2026-01-05")])

    def test_long_outage_reports_missed_and_runs_latest_only(self):
        self.now = at("2026-01-08T10:00")
        notes = self.collect()
        self.assertEqual(self.job_ids(), [self.run_id("2026-01-08")])
        self.assertEqual(len(notes), 1)
        self.assertIn("错过了 3 次（最近一次是 2026-01-07 09:00）", notes[0])
        self.assertEqual(self.store.audit.tail(1)[0]["action"], "schedule.missed")
        self.assertEqual(self.collect(), [])

    def test_too_late_is_not_run(self):
        self.now = at("2026-01-05T12:01")
        self.assertIn("错过了 1 次", self.collect()[0])
        self.assertEqual(self.job_ids(), [])

    def test_inactive_coworker_is_silent_and_does_not_catch_up(self):
        self.now = at("2026-01-05T09:00")
        self.assertEqual(self.collect(active=False), [])
        self.assertEqual((self.collect(), self.job_ids()), ([], []))
        self.assertIn("未在职", self.store.audit.tail(1)[0]["detail"])

    def test_pause_resume_remove(self):
        self.schedules.set_enabled(self.task["id"], False, "admin")
        self.now = at("2026-01-05T09:30")
        self.assertEqual((self.collect(), self.job_ids()), ([], []))
        self.schedules.set_enabled(self.task["id"], True, "admin")
        self.assertEqual((self.collect(), self.job_ids()), ([], []))  # 暂停期间的不补
        with self.assertRaises(ValueError):
            self.schedules.set_enabled(self.task["id"], True, "admin")
        self.schedules.remove(self.task["id"], "admin")
        with self.assertRaises(KeyError):
            self.schedules.remove(self.task["id"], "admin")
        self.assertEqual(self.audit_actions()[-4:], [
            "schedule.add", "schedule.pause", "schedule.resume", "schedule.remove"])
        self.assertNotIn(PROMPT, self.store.audit.path.read_text(encoding="utf-8"))

    def test_other_groups_left_alone(self):
        self.now = at("2026-01-05T09:00")
        self.collect(groups=["g2"])
        self.assertEqual(self.job_ids(), [])
        self.collect(groups=["g1"])
        self.assertEqual(len(self.job_ids()), 1)

    def test_patrol_task(self):
        with self.assertRaisesRegex(ValueError, "巡检"):
            self.schedules.add("巡检", "g1", "09:00", "1-7", PROMPT, "admin", patrol=True)
        task = self.schedules.add("巡检", "g1", "09:00", "1-7", "", "admin", patrol=True)
        self.assertTrue(task["patrol"])
        self.assertIn("巡检", self.store.audit.tail(1)[0]["detail"])
        self.now = at("2026-01-05T09:00")
        self.collect()
        self.assertEqual([job.get("patrol", False) for job in self.queue.list()], [False, True])

    def test_validation(self):
        for name, prompt, actor in (("", "x", "a"), ("n", " ", "a"), ("n", "x", ""),
                                    ("长" * 31, "x", "a"), ("n", "长" * 1001, "a")):
            with self.assertRaises(ValueError):
                self.schedules.add(name, "g1", "09:00", "1-7", prompt, actor)


class ScheduledWorkerTest(ScheduleCase):
    def setUp(self):
        super().setUp()
        self.alerts, self.delivered, self.generated = [], [], []
        self.answer = lambda: "昨天完成了联调"
        self.reachable = True

        def generate(job):
            self.usage.start(job["group_id"], "h", "m", "schedule", job["message_id"])
            self.generated.append(job["message_id"])
            return self.answer(), {}

        def alert(text):
            if self.reachable:
                self.alerts.append(text)
            return self.reachable

        def deliver(draft_id, actor):
            self.delivered.append(draft_id)
            return "王经理"

        self.worker = AutoDrafter(
            self.queue, self.store.coworker, self.store.drafts, self.store.audit,
            generate, deliver, alert, collect=self.collect, usage=self.usage)

    def run_due(self, when="2026-01-05T09:00"):
        self.now = at(when)
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker._collect_due()
            while job := self.queue.claim(self.worker._wanted):
                self.worker.process(job)
        return self.queue.list()[-1]

    def test_draft_sent_as_new_message_after_approval(self):
        job = self.run_due()
        self.assertEqual((job["status"], job["question"]), ("done", ""))
        draft = self.store.drafts.get(job["draft_id"])
        self.assertEqual((draft["status"], draft["group_id"], draft["created_by"]),
                         ("pending", "g1", "小同"))
        lines = self.store.approvals.create_draft(draft["id"], "小同").lines
        self.assertIn("定时任务：「晨报」2026-01-05 09:00", lines)
        self.assertIn(f"任务要求：{PROMPT}", lines)
        self.store.drafts.approve(draft["id"], "王经理")
        transport = FakeTransport([token_resp(), {"code": 0, "data": {}}])
        send_draft(self.store.drafts, draft["id"], make_adapter(transport), allow)
        self.assertEqual(transport.calls[1][3]["receive_id"], "g1")  # 不是回复某条消息

    def test_interrupted_run_does_not_draft_twice(self):
        self.now = at("2026-01-05T09:00")
        self.collect()
        job = self.queue.claim()
        self.store.drafts.add("已存的草稿", "g1", "小同", run_id=job["message_id"],
                              schedule="晨报", question=PROMPT)
        self.queue.recover()
        self.run_due()
        self.assertEqual((self.generated, len(self.delivered)), ([], 1))
        self.assertEqual(len(self.store.drafts.list()), 1)

    def test_failure_reported_every_time(self):
        def fail():
            raise ModelError("模型服务 HTTP 500")

        self.answer = fail
        self.run_due()
        self.run_due("2026-01-06T09:00")
        self.assertEqual(len(self.alerts), 2)
        self.assertIn("「晨报」2026-01-05 09:00 这次没有完成：模型服务 HTTP 500", self.alerts[0])

    def test_abandoned_after_crashes_is_reported(self):
        self.now = at("2026-01-05T09:00")
        self.collect()
        self.queue.claim()
        self.queue.recover()
        self.queue.claim()
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.start()
            deadline = time.monotonic() + 30
            while not self.alerts and time.monotonic() < deadline:
                time.sleep(0.01)
            self.worker.stop()
        self.assertIn("服务多次中断", self.alerts[0])

    def test_minute_limit_waits_instead_of_dropping(self):
        for _ in range(5):
            self.now = at("2026-01-05T08:59:30")
            self.usage.start("g1", "h", "m")
        self.assertEqual(self.run_due()["status"], "queued")
        self.assertEqual(self.run_due("2026-01-05T09:00:59")["status"], "queued")
        job = self.run_due("2026-01-05T09:01")
        self.assertEqual((job["status"], job["attempts"], self.alerts), ("done", 1, []))

    def test_minute_limit_gives_up_when_too_late(self):
        self.usage.minute_limit = 0
        self.run_due()
        self.assertEqual(self.run_due("2026-01-05T12:01")["status"], "skipped")
        self.assertIn("已过时", self.alerts[0])

    def test_disabled_kinds_stay_in_queue(self):
        self.now = at("2026-01-05T09:00")
        self.queue.add(InboundMessage("feishu", "g1", "ou_a", "", "om_1"), "问题")
        self.worker._questions = False
        self.run_due()
        self.assertEqual(self.generated, [self.run_id("2026-01-05")])
        self.worker._questions, self.worker._collect = True, None
        self.run_due("2026-01-05T09:01")
        self.assertEqual(self.generated[1:], ["om_1"])

    def test_queued_jobs_of_excluded_groups_stay_in_queue(self):
        self.now = at("2026-01-05T09:00")
        self.collect()  # 重启前已排队
        self.queue.add(InboundMessage("feishu", "g1", "ou_a", "", "om_1"), "问题")
        self.worker._groups = ["g2"]
        self.run_due()
        self.assertEqual(self.generated, [])
        self.worker._groups = ["g1"]
        self.run_due()
        self.assertEqual(self.generated, [self.run_id("2026-01-05"), "om_1"])

    def test_broken_schedule_file_printed_once(self):
        self.schedules.path.write_text("{", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.worker._collect_due()
            self.worker._collect_due()
        self.assertEqual(err.getvalue().count("检查定时任务出错"), 1)

    def use(self, count):
        for i in range(count):
            self.usage.start(f"other{i}", "h", "m")

    def test_usage_alert_levels(self):
        self.use(7)
        self.run_due()  # 8/10
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("8/10 次（80%", self.alerts[0])
        restarted = UsageLog(self.usage.path, 10, 5, lambda: self.now)
        self.assertEqual(restarted.pending_alerts(), [])  # 重启不重复
        self.use(2)
        self.worker._check_usage()
        self.worker._check_usage()
        self.assertEqual(len(self.alerts), 2)
        self.assertIn("已到上限", self.alerts[1])
        self.assertEqual(self.audit_actions().count("usage.alert"), 2)
        self.now += 86400
        self.assertEqual(self.usage.pending_alerts(), [])
        self.use(8)
        self.assertEqual([(a.level, a.used) for a in self.usage.pending_alerts()], [("near", 8)])

    def test_group_and_monthly_alerts(self):
        self.usage.monthly_tokens = 100
        self.usage.group_limits = [Limit("day", "tokens", 90, "g1")]
        self.usage.end(self.usage.start("g1", "h", "m"), "ok", 1, 85, 5)
        self.worker._check_usage()
        self.worker._check_usage()
        self.assertEqual(self.alerts, [
            "本月的模型用量已用 90/100 token（90%）。到上限后就不再调用模型，提问人会收到固定说明。"
            "要调整上限，请联系管理员。",
            "群「g1」今天的模型用量已用 90/90 token（100%）。已到上限，群「g1」今天不再调用模型，"
            "提问人会收到固定说明；零点后恢复。要调整上限，请联系管理员。"])

    def test_undelivered_usage_alert_retried(self):
        self.use(8)
        self.reachable = False
        self.worker._check_usage()
        self.reachable = True
        self.worker._check_usage()
        self.assertEqual(len(self.alerts), 1)

    def test_usage_alert_settings(self):
        self.use(8)
        for limit, percent, expected in (
            (10, 0, []), (0, 80, []), (10, 90, []), (8, 80, [("full", 8)]),
        ):
            usage = UsageLog(self.usage.path, limit, 5, lambda: self.now, percent)
            self.assertEqual([(a.level, a.used) for a in usage.pending_alerts()], expected)
        self.usage.mark_alerted(self.usage.pending_alerts()[0])
        raised = UsageLog(self.usage.path, 9, 5, lambda: self.now)
        self.assertEqual([(a.level, a.used) for a in raised.pending_alerts()], [("near", 8)])  # 改了上限重新提醒
        with self.assertRaises(ValueError):
            UsageLog.from_env("x", {"COWORKER_MODEL_ALERT_PERCENT": "101"})


class ScheduleEndToEndTest(FeishuCase, FakeServerCase):
    MODEL = ("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1", "--force")

    def setUp(self):
        super().setUp()
        self.url, self.calls = self.serve(reply("昨天完成了联调"))
        patcher = mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": self.url})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init(*self.MODEL)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli(*args)
        return code, out.getvalue() + err.getvalue()

    def add_due_task(self):
        """建一个刚刚到点的任务。"""
        self.assertEqual(self.run_cli(
            "schedule", "add", "--name", "晨报", "--group", "g1",
            "--time", "09:00", "--prompt", PROMPT)[0], 0)
        path = self.dir / "schedules.json"
        tasks = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        tasks[0].update(time=f"{datetime.fromtimestamp(now):%H:%M}", handled_until=now - 120)
        path.write_text(json.dumps(tasks), encoding="utf-8")
        return tasks[0]["id"]

    def wait_for(self, condition):
        deadline = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), deadline, "等待超时")
            time.sleep(0.01)

    def test_draft_approved_then_sent(self):
        self.store.memory.add("fact", "敏感群的记忆", "李小明", source_group="g-secret")
        self.add_due_task()
        with mock.patch.dict(os.environ, {"COWORKER_MODEL_DAILY_LIMIT": "1"}):
            with self.running_server("--schedule") as post:
                self.wait_for(lambda: len(self.sent) == 2)
                notice, card = self.sent.pop(), json.dumps(self.sent[-1][3], ensure_ascii=False)
                self.assertEqual(notice[:3], ("open_id", "ou_wang", "text"))
                self.assertIn("1/1 次", notice[3]["text"])
                self.assertIn(PROMPT, card)
                self.assertIn("昨天完成了联调", card)
                approve, _ = self.pop_card()
                self.assertEqual(self.sent, [])  # 批准前群里没有任何消息
                post("", payload=self.click(approve))
                self.wait_for(lambda: self.sent)
        self.assertEqual(self.sent, [("chat_id", "g1", "text", {"text": "昨天完成了联调"})])
        self.assertEqual(len(self.calls), 1)
        system, user = json.loads(self.calls[0][2])["messages"]
        self.assertIn(PROMPT, system["content"])
        self.assertNotIn("敏感群的记忆", system["content"])
        self.assertEqual(json.loads(user["content"]), {"近期消息": []})
        _, usage = self.run_cli("model", "usage")
        self.assertIn("其中定时任务 1 次", usage)
        self.assertIn("累计 1 条：批准 1", usage)

    def test_paused_after_queueing(self):
        for saved in (False, True):  # 中断前有没有存下草稿
            task_id = self.add_due_task()
            worker = _auto_drafter(
                self.store, feishu.FeishuAdapter.from_env(), None, None, False, True, [])
            worker._alert = mock.Mock()
            worker._collect_due()
            job = worker.queue.claim()
            if saved:
                self.store.drafts.add("旧草稿", "g1", "小同", run_id=job["message_id"])
            self.assertEqual(self.run_cli("schedule", "pause", task_id)[0], 0)
            with contextlib.redirect_stderr(io.StringIO()):
                worker.process(job)
            self.assertIn("已暂停或删除", worker._alert.call_args[0][0])
            self.assertEqual((self.calls, self.sent), ([], []))
            (self.dir / "schedules.json").unlink()

    def test_not_run_without_flag(self):
        self.add_due_task()
        with mock.patch.object(ScheduleStore, "collect") as collect, \
                mock.patch.object(feishu.FeishuAdapter, "bot_open_id", return_value="ou_bot"):
            with self.running_server("--auto-draft"):
                time.sleep(0.1)
        collect.assert_not_called()

    def test_commands(self):
        code, text = self.run_cli("schedule", "add", "--name", "x", "--group", "g2",
                                  "--time", "09:00", "--prompt", "y")
        self.assertEqual(code, 1)
        self.assertIn("未授权", text)
        task_id = self.add_due_task()
        code, text = self.run_cli("schedule", "try", task_id)
        self.assertEqual(code, 0)
        self.assertIn("昨天完成了联调", text)
        self.assertEqual(self.store.drafts.list(), [])
        self.assertEqual(self.run_cli("schedule", "pause", task_id)[0], 0)
        self.assertIn("已暂停", self.run_cli("schedule", "list")[1])
        self.assertEqual(self.run_cli("schedule", "resume", task_id)[0], 0)
        self.assertEqual(self.run_cli("schedule", "remove", task_id)[0], 0)
        code, text = self.run_cli("schedule", "remove", task_id)
        self.assertEqual(code, 1)
        self.assertIn("不存在", text)

    def test_refuses_to_start_when_misconfigured(self):
        self.init("--force")
        code, text = self.run_cli("feishu", "serve-webhook", "--port", "0", "--schedule")
        self.assertEqual(code, 1)
        self.assertIn("无法启用定时任务", text)


class ScheduledPatrolTest(FeishuCase, FakeServerCase):
    FOUND = '[{"编号": 1, "类型": "问题"}]'

    run_cli = ScheduleEndToEndTest.run_cli
    wait_for = ScheduleEndToEndTest.wait_for

    def start(self, *texts):
        """模型依次返回 texts。群里有一条昨天没人回答的问题。"""
        self.url, self.calls = self.serve(*[reply(text) for text in texts])
        patcher = mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": self.url})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init(*ScheduleEndToEndTest.MODEL, "--patrol-groups", "g1")
        self.say("测试环境谁来准备？", "om_1")

    def say(self, text, message_id):
        sent = time.time() - 86400
        stamp = datetime.fromtimestamp(sent).astimezone().isoformat()
        with mock.patch.object(inbox_module, "utc_now_iso", return_value=stamp):
            Inbox(self.dir / "inbox.jsonl").append(InboundMessage(
                "feishu", "g1", "ou_a", text, message_id, "group", created_at=sent))

    def add_due_patrol(self):
        self.assertEqual(self.run_cli("schedule", "add", "--name", "傍晚巡检", "--group", "g1",
                                      "--time", "16:30", "--patrol")[0], 0)
        path = self.dir / "schedules.json"
        tasks = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        tasks[-1].update(time=f"{datetime.fromtimestamp(now):%H:%M}", handled_until=now - 120)
        path.write_text(json.dumps(tasks), encoding="utf-8")
        return tasks[-1]["id"]

    def run_once(self):
        """新建一个到点的巡检并处理，返回队列里的结果。"""
        self.add_due_patrol()
        worker = _auto_drafter(
            self.store, feishu.FeishuAdapter.from_env(), Inbox(self.dir / "inbox.jsonl"),
            lambda *args: self.alerts.append(args) or True, False, True, [])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            worker._collect_due()
            worker.process(worker.queue.claim())
        return worker.queue.list()[-1]

    def setUp(self):
        super().setUp()
        self.alerts = []

    def test_waits_longer_than_a_question_would(self):
        self.start(self.FOUND)
        post = ModelClient._post
        limits = []

        def record(client, data):
            limits.append(client._timeout)
            return post(client, data)

        with mock.patch.object(ModelClient, "_post", record), mock.patch.dict(
                os.environ, {"COWORKER_MODEL_TIMEOUT": "7", "COWORKER_MODEL_BACKGROUND_TIMEOUT": "70"}):
            self.assertEqual(self.run_once()["status"], "done")
            self.run_cli("patrol", "try", "--group", "g1")
            self.run_cli("model", "try", "--group", "g1", "--content", "什么时候发布？")
        self.assertEqual(limits, [70, 7])  # 试跑时那条已经提醒过，不再调用模型

    def test_reminder_approved_then_sent_to_same_group(self):
        self.start(self.FOUND)
        self.add_due_patrol()
        with self.running_server("--schedule") as post:
            self.wait_for(lambda: self.sent)
            card = json.dumps(self.sent[-1][3], ensure_ascii=False)
            self.assertIn("定时巡检：「傍晚巡检」", card)
            self.assertIn("先确认", card)
            self.assertNotIn("任务要求", card)
            approve, _ = self.pop_card()
            self.assertEqual(self.sent, [])  # 批准前群里没有任何消息
            post("", payload=self.click(approve))
            self.wait_for(lambda: self.sent)
        kind, target, _, body = self.sent[0]
        self.assertEqual((kind, target, len(self.sent)), ("chat_id", "g1", 1))
        self.assertIn("有人问：“测试环境谁来准备？”", body["text"])
        self.assertIn("其中巡检 1 次", self.run_cli("model", "usage")[1])

    def test_nothing_found_disturbs_nobody(self):
        self.start("[]")
        job = self.run_once()
        self.assertEqual((job["status"], job["draft_id"]), ("done", ""))
        self.assertIn("没有发现", job["reason"])
        self.assertEqual((self.store.drafts.list(), self.sent, self.alerts), ([], [], []))

    def test_requests_it_handled_are_not_unanswered(self):
        """请它写资料的，结果私聊告诉了提出人，群里看不到，不算没人回答。"""
        self.start(self.FOUND)
        source = {"message_id": "om_1", "group_id": "g1", "requester_open_id": "ou_a", "requester": "赵一", "request": "x",
                  "document": "需求表", "url": "u"}
        self.store.changes.add(source, {key: "" for key in (
            "action", "kind", "token", "table", "record_id", "wanted", "content", "values", "cells", "row", "tail",
            "baseline")})
        self.assertEqual(self.run_once()["draft_id"], "")
        sent = json.loads(json.loads(self.calls[0][2])["messages"][1]["content"])["群消息"]
        self.assertTrue(sent[0]["已答复"])

    def test_same_message_reminded_once_even_if_rejected(self):
        self.start(self.FOUND)
        draft_id = self.run_once()["draft_id"]
        self.assertEqual(self.store.drafts.get(draft_id)["about"], ["om_1"])
        self.store.drafts.reject(draft_id, "王经理")
        self.assertEqual(self.run_once()["draft_id"], "")
        self.assertEqual(len(self.store.drafts.list()), 1)
        self.assertIn("没有调用模型", self.run_cli("patrol", "try", "--group", "g1")[1])
        self.assertEqual(len(self.calls), 1)  # 只剩提醒过的，不再花钱问模型

    def test_failure_reported(self):
        self.start("不是清单")
        self.assertEqual(self.run_once()["status"], "failed")
        self.assertIn("清单", self.alerts[0][1])

    def test_authorization_withdrawn(self):
        self.start(self.FOUND)
        self.add_due_patrol()
        self.init(*ScheduleEndToEndTest.MODEL)
        worker = _auto_drafter(
            self.store, feishu.FeishuAdapter.from_env(), Inbox(self.dir / "inbox.jsonl"),
            lambda *args: self.alerts.append(args) or True, False, True, [])
        with contextlib.redirect_stderr(io.StringIO()):
            worker._collect_due()
            worker.process(worker.queue.claim())
        self.assertIn("未授权巡检", self.alerts[0][1])
        self.assertEqual(self.calls, [])

    def test_commands(self):
        self.start(self.FOUND)
        self.init(*ScheduleEndToEndTest.MODEL, "--model-groups", "g1,g2", "--patrol-groups", "g1")
        add = ("schedule", "add", "--name", "x", "--time", "16:30", "--group")
        code, text = self.run_cli(*add, "g2", "--patrol")
        self.assertEqual(code, 1)
        self.assertIn("未授权巡检", text)
        for extra in ((), ("--patrol", "--prompt", "y")):  # 二者必选其一
            with self.assertRaises(SystemExit):
                self.run_cli(*add, "g1", *extra)
        task_id = self.add_due_patrol()
        self.assertIn("群内巡检", self.run_cli("schedule", "list")[1])
        code, text = self.run_cli("schedule", "try", task_id)
        self.assertEqual(code, 0)
        self.assertIn("有人问", text)
        self.assertEqual(self.store.drafts.list(), [])


if __name__ == "__main__":
    unittest.main()
