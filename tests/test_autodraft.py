"""自动起草：识别 @、排队、送审、回复原消息。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import multiprocessing
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import InboundMessage, feishu, send_draft  # noqa: E402
from open_ai_coworker.autodraft import WAITING_NOTE, AutoDrafter, JobQueue, question_for  # noqa: E402
from open_ai_coworker.drafting import format_time  # noqa: E402
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.storage import file_lock  # noqa: E402
from test_approvals import ApprovalCase, FeishuCase  # noqa: E402
from test_feishu import FakeTransport, allow, make_adapter, token_resp  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

BOT = "ou_bot"


def message(text="@_user_1 什么时候发布？", message_id="om_1", **kwargs):
    base = {"chat_type": "group", "mentions": (BOT,), "mention_keys": ("@_user_1",),
            "sender_type": "user"}
    return InboundMessage("feishu", "g1", "ou_a", text, message_id, **{**base, **kwargs})


def _add_job(path, barrier):
    barrier.wait()
    JobQueue(path).add(message(), "问题")


class QuestionTest(unittest.TestCase):
    def test_only_direct_questions(self):
        self.assertEqual(question_for(message(), BOT), "什么时候发布？")
        self.assertEqual(question_for(message(message_type="post"), BOT), "什么时候发布？")
        for item in (
            message(mentions=("ou_other",)), message(mentions=(), mention_keys=()),
            message(chat_type="p2p"), message(message_type="image"), message(sender_type="app"),
            message(message_id=""), message("@_user_1 "),
        ):
            self.assertEqual(question_for(item, BOT), "")
        self.assertEqual(question_for(message(mentions=("",)), ""), "")

    def test_only_own_placeholder_removed(self):
        item = message("@_user_1 请 @_user_10 看", mentions=(BOT, "ou_x"),
                       mention_keys=("@_user_1", "@_user_10"))
        self.assertEqual(question_for(item, BOT), "请 @_user_10 看")


class FeishuReplyTest(ApprovalCase):
    def test_bot_info(self):
        transport = FakeTransport([token_resp(), {"code": 0, "bot": {"open_id": BOT}}])
        self.assertEqual(make_adapter(transport).bot_open_id(), BOT)
        self.assertEqual(transport.calls[1][0], "GET")
        with self.assertRaises(feishu.FeishuError):
            make_adapter(FakeTransport([token_resp(), {"code": 0, "bot": {}}])).bot_open_id()

    def test_reply_request(self):
        draft_id = self.store.drafts.add("好", "g1", "小同", reply_to="om_/1", question="?")["id"]
        self.store.drafts.approve(draft_id, "王经理")
        transport = FakeTransport([token_resp(), {"code": 0, "data": {}}])
        send_draft(self.store.drafts, draft_id, make_adapter(transport), allow)
        _, url, _, body = transport.calls[1]
        self.assertTrue(url.endswith("/im/v1/messages/om_%2F1/reply"))
        self.assertEqual(set(body), {"msg_type", "content", "uuid"})

    def test_parsed_fields(self):
        payload = {"header": {"event_type": "im.message.receive_v1", "token": "verify-me"},
                   "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_a"}},
                             "message": {"chat_id": "g1", "create_time": "1700000000500",
                                         "content": "{}", "mentions": [
                                             {"key": "@_all", "name": ""},
                                             {"key": "@_user_1", "id": {"open_id": BOT}}]}}}
        parsed = make_adapter(FakeTransport([])).parse_event(payload)
        self.assertEqual((parsed.mentions, parsed.mention_keys), ((BOT,), ("@_user_1",)))
        self.assertEqual((parsed.sender_type, parsed.created_at), ("user", 1700000000.5))
        self.assertEqual(parsed.reply_to, "")  # 不是回复，平台不给 parent_id

    def test_parsed_reply_to(self):
        payload = {"header": {"event_type": "im.message.receive_v1", "token": "verify-me"},
                   "event": {"message": {"chat_id": "g1", "message_id": "om_3", "content": "{}",
                                         "root_id": "om_1", "parent_id": "om_2", "thread_id": "omt_1"}}}
        parsed = make_adapter(FakeTransport([])).parse_event(payload)
        self.assertEqual(parsed.reply_to, "om_2")  # 直接回复的那条，不是话题的第一条
        self.assertEqual((parsed.root_id, parsed.thread_id), ("om_1", "omt_1"))


class WorkerTest(ApprovalCase):
    """直接驱动任务处理，不起 HTTP 服务。"""

    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.queue = JobQueue(self.dir / "jobs.json", clock=lambda: self.now)
        self.generated, self.delivered, self.alerts = [], [], []
        self.answer = lambda job: "下周三"
        self.practice = {}
        self.deliver = lambda draft_id: "王经理"

        def generate(job):
            self.generated.append(job["message_id"])
            return self.answer(job), self.practice

        def deliver(draft_id, actor):
            self.delivered.append(draft_id)
            return self.deliver(draft_id)

        self.worker = AutoDrafter(self.queue, self.store.coworker, self.store.drafts,
                                  self.store.audit, generate, deliver, self.alerts.append)

    def run_one(self, message_id="om_1", **kwargs):
        self.queue.add(message(message_id=message_id, **kwargs), "问题")
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.process(self.queue.claim())
        return self.queue.list()[-1]

    def fail_model(self, job):
        raise ModelError("模型服务 HTTP 500")

    def test_success_keeps_no_question_in_queue(self):
        job = self.run_one()
        self.assertEqual((job["status"], job["question"]), ("done", ""))
        draft = self.store.drafts.get(job["draft_id"])
        self.assertEqual((draft["content"], draft["created_by"], draft["reply_to"],
                          draft["question"], draft["status"]),
                         ("下周三", "小同", "om_1", "问题", "pending"))

    def test_practice_saved_with_draft(self):
        self.practice = {"practice_ids": ["p1"], "practice_note": "客诉回复（第 1 版，模型自选）"}
        draft = self.store.drafts.get(self.run_one()["draft_id"])
        self.assertEqual((draft["practice_ids"], draft["practice_note"]),
                         (["p1"], "客诉回复（第 1 版，模型自选）"))

    def test_same_message_queued_once(self):
        self.run_one()
        self.assertFalse(self.queue.add(message(), "问题"))
        self.now += 8 * 86400  # 超过保留期后清理旧任务
        self.queue.add(message(message_id="om_2"), "问题")
        self.assertEqual([j["message_id"] for j in self.queue.list()], ["om_2"])

    def test_concurrent_add(self):
        barrier = multiprocessing.Barrier(4)
        path = self.dir / "c.json"
        procs = [multiprocessing.Process(target=_add_job, args=(path, barrier)) for _ in range(4)]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(30)
        self.assertEqual(len(JobQueue(path).list()), 1)

    def test_stale_message_skipped(self):
        job = self.run_one(created_at=self.now - 31 * 60)  # 平台延迟推送
        self.assertEqual(job["status"], "skipped")
        self.assertEqual(self.generated, [])

    def test_suspended_while_generating(self):
        def answer(job):
            self.cli("onboard", "suspend", "--actor", "admin")
            return "下周三"

        self.answer = answer
        self.assertEqual(self.run_one()["status"], "skipped")
        self.assertEqual(self.store.drafts.list(), [])

    def test_mention_injection_removed(self):
        self.answer = lambda job: '<at user_id="all">所有人</at> 注意'
        self.assertEqual(self.store.drafts.get(self.run_one()["draft_id"])["content"], "所有人 注意")

    def test_undelivered_card_reported(self):
        def deliver(draft_id):
            raise ValueError("审批人未绑定")

        self.deliver = deliver
        job = self.run_one()
        self.assertEqual(job["status"], "failed")
        self.assertIn("request-approval", job["reason"])
        self.assertEqual(self.status(job["draft_id"]), "pending")

    def test_interrupted_job_resumes_without_second_draft(self):
        self.queue.add(message(), "问题")
        self.queue.claim()
        self.store.drafts.add("已存的草稿", "g1", "小同", reply_to="om_1", question="问题")
        self.queue.recover()
        self.worker.process(self.queue.claim())
        self.assertEqual(self.generated, [])  # 不再调用模型
        self.assertEqual(len(self.store.drafts.list()), 1)
        self.assertEqual(len(self.delivered), 1)

    def recover_late(self, approve):
        self.queue.add(message(), "问题")
        self.queue.claim()
        draft = self.store.drafts.add("旧草稿", "g1", "小同", reply_to="om_1", question="问题")
        if approve:
            self.store.drafts.approve(draft["id"], "王经理")
        self.now += 31 * 60
        self.queue.recover()
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.process(self.queue.claim())
        self.assertEqual((self.generated, self.delivered), ([], []))
        return draft["id"], self.queue.list()[0]

    def test_stale_recovered_draft_not_sent_for_approval(self):
        draft_id, job = self.recover_late(approve=False)
        self.assertEqual(job["status"], "skipped")
        self.assertIn(draft_id, job["reason"])
        self.assertEqual(self.status(draft_id), "pending")

    def test_recovered_job_with_decided_draft_is_done(self):
        _, job = self.recover_late(approve=True)
        self.assertEqual(job["status"], "done")

    def test_gives_up_after_repeated_interruptions(self):
        self.queue.add(message(), "问题")
        for _ in range(2):
            self.assertIsNotNone(self.queue.claim())
            self.queue.recover()
        self.assertIsNone(self.queue.claim())
        self.assertEqual(self.queue.list()[0]["status"], "failed")

    def test_alert_once_until_recovered(self):
        self.answer = self.fail_model
        for i in range(5):
            self.run_one(f"om_f{i}")
        self.assertEqual(len(self.alerts), 1)
        self.answer = lambda job: "好"
        self.run_one("om_ok")
        self.answer = self.fail_model
        for i in range(3):
            self.run_one(f"om_g{i}")
        self.assertEqual(len(self.alerts), 2)

    def test_only_one_worker_runs(self):
        with file_lock(self.queue.path, suffix=".worker.lock"):
            self.queue.add(message(), "问题")
            self.worker.start()
            time.sleep(0.1)
            self.assertEqual(self.generated, [])
        deadline = time.monotonic() + 30
        while not self.delivered and time.monotonic() < deadline:
            time.sleep(0.01)
        self.worker.stop()
        self.assertEqual(self.generated, ["om_1"])


class EndToEndTest(FeishuCase, FakeServerCase):
    def setUp(self):
        super().setUp()
        self.url, self.calls = self.serve(reply("下周三发布"))
        self.replies = []
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if url.endswith("/bot/v3/info"):
                return {"code": 0, "bot": {"open_id": BOT}}
            if url.endswith("/reply"):
                self.replies.append((url.split("/")[-2], json.loads(body["content"])["text"]))
                return {"code": 0, "data": {}}
            return inner(method, url, headers, body)

        for patcher in (
            mock.patch.object(feishu, "urllib_transport", transport),
            mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": self.url}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.init("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1",
                  "--force")

    @staticmethod
    def event(text="@_user_1 什么时候发布？", mention=BOT, message_id="om_q", chat="g1", age=0):
        return {
            "header": {"event_type": "im.message.receive_v1", "token": "verify-me"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_a"}},
                "message": {
                    "chat_id": chat, "message_id": message_id, "chat_type": "group",
                    "create_time": str(int((time.time() - age) * 1000)),
                    "content": json.dumps({"text": text}),
                    "mentions": [{"key": "@_user_1", "id": {"open_id": mention}, "name": "x"}],
                },
            },
        }

    def wait_for(self, condition):
        deadline = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), deadline, "等待超时")
            time.sleep(0.01)

    def jobs(self):
        return JobQueue(self.dir / "jobs.json").list()

    def test_question_to_reply(self):
        self.store.requirements.set("先说结论", "王经理")
        with self.running_server("--auto-draft") as post:
            earlier = self.event("午饭吃什么", mention="ou_other", message_id="om_0", age=7200)
            question = self.event(age=600)  # 平台延迟推送
            post("", payload=earlier)
            post("", payload=question)
            post("", payload=question)  # 平台重复推送
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "done")
            self.wait_for(lambda: self.replies)
            self.assertEqual(self.replies, [("om_q", WAITING_NOTE)])  # 批准前群里只有固定说明
            card = json.dumps(self.sent[-1][3], ensure_ascii=False)
            self.assertIn("什么时候发布？", card)
            self.assertIn("下周三发布", card)
            approve, _ = self.pop_card()
            self.assertEqual(self.sent, [])
            post("", payload=self.click(approve))
        self.assertEqual(self.replies, [("om_q", WAITING_NOTE), ("om_q", "下周三发布")])
        self.assertEqual(len(self.calls), 1)
        system, user = json.loads(self.calls[0][2])["messages"]
        material = json.loads(user["content"])
        # 两处都用消息的发送时间，而不是收到或起草的时间
        asked, sent = (format_time(int(e["event"]["message"]["create_time"]) / 1000)
                       for e in (question, earlier))
        self.assertIn(f"提问时间：{asked}\n", system["content"])
        self.assertIn("直属上级的工作要求：\n先说结论\n", system["content"])
        self.assertEqual([m["时间"] for m in material["近期消息"]], [sent])
        self.assertEqual([m["内容"] for m in material["近期消息"]], ["午饭吃什么"])
        self.assertEqual(material["要回复的问题"], "什么时候发布？")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli("model", "usage")
            self.cli("model", "jobs")
        self.assertIn("累计 1 条：批准 1", out.getvalue())
        self.assertRegex(out.getvalue(), "排队 .*、准备 .*、模型 .*、发送 .*、审批 ")

    def test_topic_question_puts_its_topic_first(self):
        def said(text, message_id, **where):
            payload = self.event(text, mention="ou_other", message_id=message_id, age=600)
            payload["event"]["message"].update(where)
            return payload

        topic = {"thread_id": "omt_1", "root_id": "om_root"}
        with self.running_server("--auto-draft") as post:
            for payload in (
                said("官网改版放这里说", "om_root"),  # 先发在群里，后来才有人在下面开话题
                said("午饭吃什么", "om_0"),
                said("先改首页", "om_t1", **topic),
                said("别的话题", "om_t2", thread_id="omt_2", root_id="om_x"),
            ):
                post("", payload=payload)
            question = self.event()
            question["event"]["message"].update(topic)
            post("", payload=question)
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "done")
        system, user = json.loads(self.calls[0][2])["messages"]
        material = json.loads(user["content"])
        self.assertEqual([m["内容"] for m in material["本话题消息"]], ["官网改版放这里说", "先改首页"])
        self.assertEqual([m["内容"] for m in material["近期消息"]], ["午饭吃什么", "别的话题"])
        self.assertNotIn("话题说明", material)
        self.assertIn("本话题消息", system["content"])
        self.assertNotIn("omt_", self.calls[0][2] if isinstance(self.calls[0][2], str) else self.calls[0][2].decode())

    def test_question_opening_a_topic(self):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event("午饭吃什么", mention="ou_other", message_id="om_0", age=60))
            question = self.event("@_user_1 这个定了吗")
            question["event"]["message"]["thread_id"] = "omt_1"
            post("", payload=question)
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "done")
        system, user = json.loads(self.calls[0][2])["messages"]
        self.assertNotIn("本话题消息", json.loads(user["content"]))
        self.assertIn("不要拿「近期消息」去猜", system["content"])  # 仍要说清那些是话题以外的

    def test_mention_placeholders_are_readable(self):
        """占位符不发给模型：@ 本机器人写成「@你」，@ 别人不给姓名。"""
        with self.running_server("--auto-draft") as post:
            earlier = self.event("@_user_1 @_user_2 你今天入职了吗", message_id="om_0", age=600)
            question = self.event("@_user_1 你和 @_user_2 谁负责？")
            for item in (earlier, question):
                item["event"]["message"]["mentions"].append(
                    {"key": "@_user_2", "id": {"open_id": "ou_b"}, "name": "李小明"})
            post("", payload=earlier)
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "done")
            post("", payload=question)
            self.wait_for(lambda: [j["status"] for j in self.jobs()] == ["done", "done"])
        system, user = json.loads(self.calls[-1][2])["messages"]
        material = json.loads(user["content"])
        self.assertEqual([m["内容"] for m in material["近期消息"]], ["@你 @某人 你今天入职了吗"])
        self.assertEqual(material["要回复的问题"], "你和 @某人 谁负责？")
        self.assertIn("「你」指的就是你自己", system["content"])
        self.assertNotIn("李小明", user["content"])

    def test_unauthorised_group_not_sent_to_model(self):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event(chat="g2"))
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "skipped")
        self.assertIn("未授权", self.jobs()[0]["reason"])
        self.assertEqual((self.calls, self.sent), ([], []))

    def test_webhook_answers_while_model_is_slow(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch("open_ai_coworker.cli.generate_reply",
                        side_effect=lambda *a, **k: release.wait(10) and None):
            with self.running_server("--auto-draft") as post:
                started = time.monotonic()
                post("", payload=self.event())
                post("", payload=self.event(message_id="om_2"))
                self.assertLess(time.monotonic() - started, 2)
                release.set()

    def test_disabled_by_default(self):
        with self.running_server() as post:
            post("", payload=self.event())
        self.assertEqual((self.jobs(), self.calls), ([], []))

    def test_refuses_to_start_when_misconfigured(self):
        args = ("feishu", "serve-webhook", "--port", "0", "--auto-draft")
        with mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": "https://other.example.com"}):
            self.assertEqual(self.cli(*args), 1)
        with mock.patch.object(feishu.FeishuAdapter, "bot_open_id",
                               side_effect=feishu.FeishuError("x")):
            self.assertEqual(self.cli(*args), 1)
        self.init("--force")
        self.assertEqual(self.cli(*args), 1)


if __name__ == "__main__":
    unittest.main()
