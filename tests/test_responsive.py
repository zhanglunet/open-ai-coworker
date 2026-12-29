"""让提问人知道它在处理：表情、固定说明、撤回、不同群并行、各环节耗时。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import InboundMessage, feishu, send_draft  # noqa: E402
from open_ai_coworker.autodraft import (  # noqa: E402
    MAX_ATTEMPTS, NOT_SENT_NOTE, NOT_SUBMITTED_NOTE, STALE_NOTE, WAITING_NOTE, AutoDrafter, Busy, JobQueue,
    note_key, parallel_from_env,
)
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.private_chat import FAILED_NOTE  # noqa: E402
from open_ai_coworker.timings import describe, model_calls, stages, summarize  # noqa: E402
from open_ai_coworker.usage import Call, QuotaExceeded, UsageLog  # noqa: E402
from test_approvals import ApprovalCase, FeishuCase  # noqa: E402
import test_autodraft  # noqa: E402
from test_autodraft import message  # noqa: E402
from test_feishu import FakeTransport, allow, make_adapter, token_resp  # noqa: E402


def in_group(group, message_id):
    return InboundMessage("feishu", group, "ou_a", "", message_id)


class WorkerCase(ApprovalCase):
    def setUp(self):
        super().setUp()
        self.init("--model-host", "m.example.com", "--model-name", "m", "--model-groups", "g1,g2", "--force")
        self.now = time.time()
        self.queue = JobQueue(self.dir / "jobs.json", clock=lambda: self.now)
        self.notes, self.delivered, self.sent = [], [], []
        self.answer = lambda job: "下周三"
        self.deliver = lambda draft_id: "王经理"
        self.worker = self.make()

    def make(self, **kwargs):
        def deliver(draft_id, actor):
            self.delivered.append(draft_id)
            return self.deliver(draft_id)

        return AutoDrafter(
            self.queue, self.store.coworker, self.store.drafts, self.store.audit,
            lambda job: (self.answer(job), {}), deliver, lambda text: True,
            reply_note=lambda job, text: self.notes.append((job["message_id"], text)), **kwargs)

    def run_one(self, message_id="om_1", **kwargs):
        self.queue.add(message(message_id=message_id, **kwargs), "问题")
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.process(self.queue.claim())
        return next(j for j in self.queue.list() if j["message_id"] == message_id)

    def fail_with(self, error):
        def answer(job):
            raise error

        self.answer = answer


class NoteTest(WorkerCase):
    def test_waiting_for_approval(self):
        self.run_one()
        self.assertEqual(self.notes, [("om_1", WAITING_NOTE)])
        self.assertIn("notice.send", [e["action"] for e in self.store.audit.all()])

    def test_failures_explained_with_fixed_text(self):
        self.fail_with(ModelError("模型服务 HTTP 500"))
        self.run_one("om_1")
        self.fail_with(QuotaExceeded("今天的模型调用已达上限 200 次", "今天的额度用完了。"))
        self.run_one("om_2")
        self.run_one("om_3", created_at=self.now - 31 * 60)
        self.assertEqual([n[0] for n in self.notes], ["om_1", "om_2", "om_3"])
        self.assertEqual([n[1] for n in self.notes], [FAILED_NOTE, "今天的额度用完了。", STALE_NOTE])
        for _, text in self.notes:  # 不带错误细节
            self.assertNotRegex(text, "HTTP|达上限")

    def test_card_not_delivered(self):
        def deliver(draft_id):
            raise ValueError("审批人未绑定")

        self.deliver = deliver
        self.run_one()
        self.assertEqual(self.notes, [("om_1", NOT_SUBMITTED_NOTE)])

    def test_direct_reply(self):
        self.init("--model-host", "m.example.com", "--model-name", "m", "--model-groups", "g1",
                  "--auto-reply-groups", "g1", "--force")
        self.worker = self.make(send=self.sent.append)
        self.run_one("om_1")
        self.assertEqual((len(self.sent), self.notes), (1, []))  # 已经答了，不再多说

        def broken(draft_id):
            raise feishu.FeishuError("x")

        self.worker = self.make(send=broken)
        self.run_one("om_2")
        self.assertEqual(self.notes, [("om_2", NOT_SENT_NOTE)])

    def test_at_most_once_per_question(self):
        self.queue.add(message(), "问题")
        self.worker.process(self.queue.claim())
        self.assertFalse(self.queue.take_notice("om_1"))
        self.worker._report_group(self.queue.list()[0], FAILED_NOTE)
        self.assertEqual(len(self.notes), 1)

    def test_silent_when_not_allowed_to_respond(self):
        self.fail_with(ModelError("x"))
        self.queue.add(in_group("g9", "om_9"), "问题")  # 不在白名单
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.process(self.queue.claim())
        self.cli("onboard", "suspend", "--actor", "admin")
        self.run_one()
        self.assertEqual(self.notes, [])

    def test_undelivered_note_does_not_change_result(self):
        def broken(job, text):
            raise feishu.FeishuError("x")

        self.worker._reply_note = broken
        self.assertEqual(self.run_one()["status"], "done")
        self.assertNotIn("notice.send", [e["action"] for e in self.store.audit.all()])

    def test_abandoned_after_crashes(self):
        self.queue.add(message(), "问题")
        for _ in range(MAX_ATTEMPTS - 1):
            self.queue.claim()
            self.queue.recover()
        self.queue.claim()
        self.worker.start()
        deadline = time.monotonic() + 30
        while not self.notes and time.monotonic() < deadline:
            time.sleep(0.01)
        self.worker.stop()
        self.assertEqual(self.notes, [("om_1", FAILED_NOTE)])

    def test_key_within_platform_limit(self):
        self.assertLessEqual(len(note_key("om_" + "x" * 100)), 50)
        self.assertNotEqual(note_key("om_1"), note_key("om_2"))


class RecallTest(WorkerCase):
    def test_queued_job_cancelled(self):
        self.queue.add(message(), "问题")
        self.assertTrue(self.queue.recall("om_1", "g1"))
        self.assertIsNone(self.queue.claim())
        job = self.queue.list()[0]
        self.assertEqual((job["status"], job["reason"], job["question"]), ("skipped", "提问已撤回", ""))
        self.assertFalse(self.queue.add(message(), "问题"))  # 平台重复推送也不再处理

    def test_only_the_same_message_in_the_same_group(self):
        self.queue.add(message(), "问题")
        self.assertFalse(self.queue.recall("om_1", "g2"))
        self.assertFalse(self.queue.recall("om_2", "g1"))
        self.assertIsNotNone(self.queue.claim())

    def test_recall_arrives_before_the_question(self):
        self.assertFalse(self.queue.recall("om_1", "g1"))
        self.assertFalse(self.queue.add(message(), "问题"))
        self.assertIsNone(self.queue.claim())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli("model", "jobs")
        self.assertIn("没有自动起草任务", out.getvalue())
        self.now += 8 * 86400  # 和其他任务一样保留 7 天
        self.queue.recall("om_2", "g1")
        self.assertEqual([j["message_id"] for j in self.queue.list()], ["om_2"])

    def recall_while_drafting(self, **kwargs):
        def answer(job):
            self.queue.recall("om_1", "g1")
            self.store.drafts.withdraw("om_1")  # 这时还没有草稿
            return "下周三"

        self.answer = answer
        self.worker = self.make(**kwargs)
        job = self.run_one()
        self.assertEqual((job["status"], job["reason"]), ("skipped", "提问已撤回"))
        self.assertEqual((self.delivered, self.sent, self.notes), ([], [], []))
        self.assertEqual([d["status"] for d in self.store.drafts.list()], ["rejected"])

    def test_recalled_while_drafting(self):
        self.recall_while_drafting()

    def test_recalled_while_drafting_direct_reply(self):
        self.init("--model-host", "m.example.com", "--model-name", "m", "--model-groups", "g1",
                  "--auto-reply-groups", "g1", "--force")
        self.recall_while_drafting(send=self.sent.append)

    def test_recalled_and_failed_is_silent(self):
        def answer(job):
            self.queue.recall("om_1", "g1")
            raise ModelError("x")

        self.answer = answer
        self.assertEqual(self.run_one()["reason"], "提问已撤回")
        self.assertEqual(self.notes, [])

    def test_interrupted_job_not_resumed(self):
        self.queue.add(message(), "问题")
        self.queue.claim()
        self.queue.recall("om_1", "g1")
        self.assertEqual(self.queue.recover(), [])
        self.assertEqual(self.queue.list()[0]["status"], "skipped")

    def test_approved_but_unsent_draft_not_sent(self):
        draft = self.store.drafts.add("好", "g1", "小同", reply_to="om_1", question="?")
        self.store.drafts.approve(draft["id"], "王经理")
        self.assertTrue(self.store.drafts.withdraw("om_1"))
        transport = FakeTransport([])
        with self.assertRaises(ValueError):
            send_draft(self.store.drafts, draft["id"], make_adapter(transport), allow)
        self.assertEqual(transport.calls, [])

    def test_sent_and_unrelated_drafts_untouched(self):
        sent = self.store.drafts.add("好", "g1", "小同", reply_to="om_1", question="?")
        self.store.drafts.approve(sent["id"], "王经理")
        self.store.drafts.mark_sent(sent["id"], "x")
        manual = self.store.drafts.add("人工录入", "g1", "李小明")
        for message_id in ("om_1", "", "om_x"):
            self.assertFalse(self.store.drafts.withdraw(message_id))
        self.assertEqual((self.status(sent["id"]), self.status(manual["id"])), ("sent", "pending"))


class ParallelTest(WorkerCase):
    def run_jobs(self, parallel, jobs, expected):
        """起草时停住，等同时在处理的条数稳定在 expected 再放行；返回处理的先后和最多同时几条。"""
        release, started, running, peak = threading.Event(), [], [], []
        lock = threading.Lock()
        self.addCleanup(release.set)

        def answer(job):
            with lock:
                started.append(job["message_id"])
                running.append(job["group_id"])
                self.assertEqual(len(running), len(set(running)))  # 同一个群不会同时两条
                peak.append(len(running))
            release.wait(5)
            with lock:
                running.remove(job["group_id"])
            return "好"

        self.answer = answer
        for group, message_id in jobs:
            self.queue.add(in_group(group, message_id), "问题")
        self.worker = self.make(parallel=parallel)
        self.worker.start()
        self.wait(lambda: len(started) == expected)
        time.sleep(0.1)
        self.assertEqual(len(started), expected)
        release.set()
        self.wait(lambda: all(j["status"] == "done" for j in self.queue.list()))
        self.worker.stop()
        return started, max(peak)

    def wait(self, condition):
        deadline = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), deadline, "等待超时")
            time.sleep(0.01)

    def test_other_group_does_not_wait_but_same_group_keeps_order(self):
        started, peak = self.run_jobs(3, [("g1", "a1"), ("g1", "a2"), ("g1", "a3"), ("g2", "b1")], 2)
        self.assertEqual((set(started[:2]), peak), ({"a1", "b1"}, 2))
        self.assertEqual([m for m in started if m.startswith("a")], ["a1", "a2", "a3"])

    def test_one_at_a_time_when_configured(self):
        started, peak = self.run_jobs(1, [("g1", "a1"), ("g2", "b1")], 1)
        self.assertEqual((started, peak), (["a1", "b1"], 1))

    def test_daily_limit_is_exact_across_threads(self):
        usage = UsageLog(self.dir / "u.jsonl", daily_limit=5, minute_limit=100)
        barrier, results = threading.Barrier(10), []

        def call(n):
            barrier.wait()
            try:
                usage.start(f"g{n}", "h", "m")
                results.append(True)
            except QuotaExceeded:
                results.append(False)

        threads = [threading.Thread(target=call, args=(n,)) for n in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count(True), 5)

    def test_must_wait(self):
        for group, message_id in (("g1", "a1"), ("g1", "a2"), ("g2", "b1"), ("g3", "c1")):
            self.queue.add(in_group(group, message_id), "问题")
        self.assertEqual([self.queue.must_wait(m, 2) for m in ("a1", "a2", "b1", "c1")],
                         [False, True, False, True])

    def test_setting(self):
        name = "COWORKER_PARALLEL_JOBS"
        self.assertEqual((parallel_from_env({}), parallel_from_env({name: "1"})), (3, 1))
        for bad in ("0", "11", "-1", "x"):
            with self.assertRaises(ValueError):
                parallel_from_env({name: bad})

    def test_profile_change_waits_for_all_jobs(self):
        busy, order = Busy(), []
        first, second = busy.job(), busy.job()
        first.__enter__()
        second.__enter__()

        def exclusive():
            with busy:
                order.append("exclusive")

        thread = threading.Thread(target=exclusive)
        thread.start()
        first.__exit__(None, None, None)
        time.sleep(0.05)
        self.assertEqual(order, [])
        second.__exit__(None, None, None)
        thread.join(5)
        with busy.job():
            order.append("job")
        self.assertEqual(order, ["exclusive", "job"])


class TimingTest(unittest.TestCase):
    JOB = {"asked_at": 100.0, "started_at": 103.0, "finished_at": 120.0}

    def test_stages(self):
        calls = model_calls([
            Call("c1", 105.0, "g1", "m", "question", "om_1", seconds=10.0),
            Call("c2", 90.0, "g1", "m", "try"), Call("c3", 1.0, "g1", "m", "question", "om_2")])
        draft = {"status": "sent", "created_at": "2026-01-05T09:00:00+00:00",
                 "decided_at": "2026-01-05T09:02:00+00:00", "decided_by": "王经理"}
        found = stages(self.JOB, calls["om_1"], draft)
        self.assertEqual(found, {"排队": 3, "准备": 2, "模型": 10, "发送": 5, "审批": 120})
        self.assertEqual(describe(found, draft),
                         "排队 3.0 秒、准备 2.0 秒、模型 10.0 秒、发送 5.0 秒、审批 2.0 分钟")
        self.assertEqual(summarize([found, {"排队": 9.0}, {}])[0],
                         "排队：一半在 3.0 秒 以内，最长 9.0 秒（2 条）")

    def test_unknown_is_left_out(self):
        self.assertEqual(stages({"asked_at": 1, "finished_at": 5}, None, None), {})  # 旧记录
        self.assertEqual(stages({**self.JOB, "finished_at": None}, None, None), {})
        auto = {"status": "sent", "created_at": "x", "decided_at": "x", "decided_by": "auto_reply"}
        self.assertEqual(stages(self.JOB, None, auto), {"排队": 3, "准备": 17})
        # 中断后重做，上次的调用对不上这次的时间
        self.assertEqual(stages(self.JOB, (50.0, 60.0), None), {"排队": 3, "处理": 17})
        waiting = {"status": "pending", "created_at": "x", "decided_at": None, "decided_by": None}
        self.assertTrue(describe(stages(self.JOB, None, waiting), waiting).endswith("还在等审批"))


class FeishuApiTest(unittest.TestCase):
    def test_react(self):
        transport = FakeTransport([token_resp(), {"code": 0, "data": {}}])
        make_adapter(transport).react("om_/1", "OnIt")
        method, url, _, body = transport.calls[1]
        self.assertEqual((method, body), ("POST", {"reaction_type": {"emoji_type": "OnIt"}}))
        self.assertTrue(url.endswith("/im/v1/messages/om_%2F1/reactions"))

    def test_parse_recall_checks_source(self):
        event = {"header": {"event_type": "im.message.recalled_v1", "token": "verify-me"},
                 "event": {"message_id": "om_1", "chat_id": "g1", "recall_type": "message_owner"}}
        adapter = make_adapter(FakeTransport([]))
        self.assertEqual(adapter.parse_recall(event), ("om_1", "g1"))
        self.assertIsNone(adapter.parse_recall(
            {"header": {"event_type": "im.message.receive_v1", "token": "verify-me"}}))
        event["header"]["token"] = "wrong"
        with self.assertRaises(feishu.FeishuVerificationError):
            adapter.parse_recall(event)


class ServiceTest(FeishuCase):
    """整条服务：收到、等批准、撤回。"""

    event = staticmethod(test_autodraft.EndToEndTest.event)
    wait_for = test_autodraft.EndToEndTest.wait_for
    jobs = test_autodraft.EndToEndTest.jobs

    def setUp(self):
        super().setUp()
        self.replies, self.reactions, self.react_code = [], [], 0
        self.release = threading.Event()
        self.release.set()
        self.addCleanup(self.release.set)
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if url.endswith("/bot/v3/info"):
                return {"code": 0, "bot": {"open_id": "ou_bot"}}
            if url.endswith("/reactions"):
                self.reactions.append((url.split("/")[-2], body["reaction_type"]["emoji_type"]))
                return {"code": self.react_code, "msg": "denied"}
            if url.endswith("/reply"):
                self.replies.append((url.split("/")[-2], json.loads(body["content"])["text"]))
                return {"code": 0, "data": {}}
            return inner(method, url, headers, body)

        def reply(*args, **kwargs):
            self.release.wait(10)
            return mock.Mock(private=False, completion=mock.Mock(text="下周三发布"), practice_ids=[], practice_note="",
                             documents=[], document_note="", file_note="", memory_groups=[])

        for patcher in (
            mock.patch.object(feishu, "urllib_transport", transport),
            mock.patch("open_ai_coworker.cli.generate_reply", side_effect=reply),
            mock.patch.dict("os.environ", {"COWORKER_MODEL_BASE_URL": "http://127.0.0.1:9"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.init("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1", "--force")

    @staticmethod
    def recall(message_id="om_q", chat="g1"):
        return {"header": {"event_type": "im.message.recalled_v1", "token": "verify-me"},
                "event": {"message_id": message_id, "chat_id": chat}}

    def test_acknowledged_then_told_to_wait(self):
        self.release.clear()
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            self.wait_for(lambda: self.reactions)  # 模型还没答，先有表情
            post("", payload=self.event())  # 平台重复推送
            post("", payload=self.event(message_id="om_q2"))
            self.wait_for(lambda: len(self.reactions) == 2)
            self.assertEqual(self.replies, [])
            self.release.set()
            self.wait_for(lambda: len(self.replies) == 2)
        self.assertEqual(self.reactions, [("om_q", "OnIt"), ("om_q2", "OneSecond")])
        self.assertEqual(self.replies, [("om_q", WAITING_NOTE), ("om_q2", WAITING_NOTE)])

    def test_no_reaction_where_it_cannot_answer(self):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event(chat="g2"))
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["finished_at"])
        self.assertEqual((self.reactions, self.replies), ([], []))

    def test_missing_permission_does_not_stop_the_answer(self):
        self.react_code = 99991672
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            self.wait_for(lambda: self.replies)
        self.assertEqual(self.jobs()[0]["status"], "done")

    def test_recall_voids_the_pending_card(self):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            self.wait_for(lambda: self.replies)
            approve, _ = self.pop_card()
            post("", payload=self.recall())
            self.wait_for(lambda: self.store.drafts.list("rejected"))
            post("", payload=self.click(approve))
            self.assertIn("已撤回", post.body["toast"]["content"])
        self.assertEqual(self.replies, [("om_q", WAITING_NOTE)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli("model", "usage")
            self.cli("model", "jobs")
        self.assertIn("拒绝 0、待审批 0、提问撤回 1", out.getvalue())
        self.assertIn("排队：一半在", out.getvalue())

    def test_recall_while_answering(self):
        self.release.clear()
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            self.wait_for(lambda: self.reactions)
            post("", payload=self.recall())
            self.release.set()
            self.wait_for(lambda: self.jobs()[0]["status"] == "skipped")
        self.assertEqual((self.replies, self.sent), ([], []))

    def test_forged_recall_rejected(self):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            self.wait_for(lambda: self.replies)
            forged = self.recall()
            forged["header"]["token"] = "wrong"
            with contextlib.suppress(Exception):
                post("", payload=forged)
        self.assertEqual([d["status"] for d in self.store.drafts.list()], ["pending"])

    def test_recall_voids_unapproved_proposal(self):
        todo = self.store.todos.add({
            "message_id": "om_q", "group_id": "g1", "requester_open_id": "ou_a", "requester": "",
            "request": "建任务", "source_ids": [], "similar": [], "title": "写周报", "description": "x",
            "assignee_open_id": "ou_a", "assignee": "李小明", "due": "2027-01-05"})
        with self.running_server("--auto-draft") as post:
            post("", payload=self.recall())
            self.wait_for(lambda: self.store.todos.get(todo["id"])["status"] == "rejected")


if __name__ == "__main__":
    unittest.main()
