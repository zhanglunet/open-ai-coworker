"""工作要求：谁能改、何时生效、起草时怎么用、外部群不使用。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import Inbox, ModelClient, feishu  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from open_ai_coworker.drafting import generate_reply  # noqa: E402
from open_ai_coworker.requirements import MAX_CONTENT_CHARS, parse_command  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from test_approvals import ApprovalCase, FeishuCase  # noqa: E402
from test_drafting import MODEL  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

TEXT = "先说结论\n再列 {要点}"


class ParseTest(unittest.TestCase):
    def test_commands(self):
        for text, expected in {
            "工作要求": ("show", ""), " 查看工作要求 ": ("show", ""),
            "清空工作要求": ("clear", ""),
            "工作要求：先说结论\n再说理由": ("set", "先说结论\n再说理由"),
            "修改工作要求: 简短": ("set", "简短"), "工作要求：": ("set", ""),
            "工作要求是什么": None, "你好": None, "": None,
        }.items():
            self.assertEqual(parse_command(text), expected, text)


class LocalTest(ApprovalCase):
    def test_only_supervisor_and_takes_effect_at_once(self):
        requirements = self.store.requirements
        self.assertEqual(self.cli("requirements", "set", "--content", "x", "--by", "李小明"), 1)
        self.assertEqual(requirements.list(), [])
        self.assertEqual(self.cli("requirements", "set", "--content", TEXT, "--by", "王经理"), 0)
        self.assertEqual(requirements.text(), TEXT)
        self.assertTrue(self.store.load_onboarding().is_active)  # 不用重新入职审批
        for bad in (" ", "长" * (MAX_CONTENT_CHARS + 1)):
            self.assertEqual(self.cli("requirements", "set", "--content", bad, "--by", "王经理"), 1)
        self.assertEqual(self.cli("requirements", "clear", "--by", "王经理"), 0)
        self.assertEqual(requirements.text(), "")
        self.assertEqual([v["status"] for v in requirements.list()], ["superseded", "active"])
        for action in ("show", "history"):
            self.assertEqual(self.cli("requirements", action), 0)
        audit = [e for e in self.store.audit.all() if e["action"].startswith("requirements.")]
        self.assertEqual([e["action"] for e in audit], ["requirements.set"] * 2)
        self.assertNotIn("结论", json.dumps(audit, ensure_ascii=False))

    def test_kept_when_profile_rebuilt(self):
        self.store.requirements.set(TEXT, "王经理")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.init("--force")
        self.assertIn("原有的工作要求继续有效", out.getvalue())
        self.assertEqual(self.store.requirements.text(), TEXT)


class CardTest(ApprovalCase):
    def request(self, content=TEXT):
        self.store.requirements.propose(content, "admin")
        return self.store.approvals.create_requirements("admin")

    def decide(self, ticket, decision="approve", open_id="ou_wang"):
        return self.store.approvals.decide(ticket.request["id"], decision, open_id, "ev_1")

    def test_only_supervisor_approves(self):
        self.init("--force", "--draft-approvers", "李小明")
        self.store.requirements.set("旧要求", "王经理")
        ticket = self.request()
        self.assertIn(TEXT, ticket.lines)
        self.assertIn("旧要求", ticket.lines)
        self.assertFalse(self.decide(ticket, open_id="ou_li").decided)
        self.assertEqual(self.store.requirements.text(), "旧要求")
        self.assertTrue(self.decide(ticket).approved)
        self.assertFalse(self.decide(ticket).decided)
        self.assertEqual(self.store.requirements.text(), TEXT)
        entry = self.store.audit.tail(1)[0]
        self.assertEqual((entry["action"], entry["actor"], entry["auth"]),
                         ("requirements.approve", "王经理", "verified"))

    def test_reject_keeps_current(self):
        self.store.requirements.set("旧要求", "王经理")
        self.assertTrue(self.decide(self.request(), "reject").decided)
        self.assertEqual(self.store.requirements.text(), "旧要求")
        with self.assertRaisesRegex(ValueError, "没有待确认"):
            self.store.approvals.create_requirements("admin")

    def test_old_cards_void(self):
        old, new = self.request("第一版"), self.request("第二版")
        self.assertIn("已作废", self.decide(old).message)
        self.store.requirements.decide(self.store.requirements.pending()["id"], True, "王经理")
        self.assertFalse(self.decide(new).decided)
        self.assertEqual(self.store.requirements.text(), "第二版")

    def test_changed_current_voids_card(self):
        ticket = self.request()
        path = self.store.requirements.path
        versions = json.loads(path.read_text(encoding="utf-8"))
        versions.append({**versions[0], "id": "other", "content": "别的", "status": "active"})
        path.write_text(json.dumps(versions), encoding="utf-8")
        self.assertFalse(self.decide(ticket).decided)

    def test_model_and_external_notes(self):
        self.init("--force", "--external-groups", "g2", *MODEL, "--model-groups", "g1")
        text = "\n".join(self.request().lines)
        self.assertIn("会发给模型服务 127.0.0.1", text)
        self.assertIn("有外部人员的群不使用", text)


class FeishuTest(FeishuCase):
    def enable(self):
        self.bind("部门负责人", "ou_dept")
        self.init("--force", "--department-approver", "部门负责人", active=False)
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)

    def wait_sent(self, count):
        deadline = time.monotonic() + 30
        while len(self.sent) < count:
            self.assertLess(time.monotonic(), deadline, "等待超时")
            time.sleep(0.01)

    @staticmethod
    def private(text, sender="ou_wang", message_id="om_p1"):
        return {
            "header": {"event_type": "im.message.receive_v1", "token": "verify-me"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": sender}},
                "message": {"chat_id": "oc_p2p", "message_id": message_id, "chat_type": "p2p",
                            "message_type": "text", "content": json.dumps({"text": text})},
            },
        }

    def test_cli_needs_card_when_authenticated(self):
        self.enable()
        self.assertEqual(self.cli("requirements", "set", "--content", TEXT, "--by", "王经理"), 0)
        self.assertEqual(self.store.requirements.text(), "")
        approve, _ = self.pop_card()
        with self.running_server() as post:
            post("", payload=self.click(approve))
            self.assertIn("从下一次起草开始使用", json.dumps(post.body, ensure_ascii=False))
        self.assertEqual(self.store.requirements.text(), TEXT)

    def test_self_asserted_version_revoked_when_enabling_auth(self):
        self.store.requirements.set(TEXT, "王经理")
        self.enable()
        self.assertEqual(self.store.requirements.text(), "")
        self.assertEqual(self.cli("requirements", "request-approval"), 0)
        approve, _ = self.pop_card()
        with self.running_server() as post:
            post("", payload=self.click(approve))
        self.assertEqual(self.store.requirements.text(), TEXT)
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)  # 本人确认过的不受影响
        self.assertEqual(self.store.requirements.text(), TEXT)

    def test_supervisor_changes_in_private_chat(self):
        with self.running_server() as post:
            post("", payload=self.private("工作要求：简短"))
            self.wait_sent(1)
            post("", payload=self.private("工作要求：简短"))  # 重复推送
            post("", payload=self.private("工作要求", message_id="om_p2"))
            self.wait_sent(2)
            self.assertIn("（无）", self.sent.pop()[3]["text"])
            approve, _ = self.pop_card()
            self.assertEqual(self.sent, [])
            post("", payload=self.click(approve))
            post("", payload=self.private("工作要求", message_id="om_p3"))
            self.wait_sent(1)
            self.assertIn("简短", self.sent.pop()[3]["text"])
        self.assertEqual(self.store.requirements.text(), "简短")

    def test_others_cannot_see_or_change(self):
        self.store.requirements.set("内部口径", "王经理")
        with self.running_server() as post:
            post("", payload=self.private("工作要求：随便写", sender="ou_li"))
            post("", payload=self.private("工作要求", sender="ou_li", message_id="om_p2"))
            self.wait_sent(2)
            post("", payload=self.private("工作要求", sender="ou_stranger", message_id="om_p3"))
        self.assertEqual({s[1] for s in self.sent}, {"ou_li"})
        self.assertNotIn("内部口径", json.dumps(self.sent, ensure_ascii=False))
        self.assertEqual(len(self.store.requirements.list()), 1)

    def test_undelivered_card(self):
        with self.running_server() as post, mock.patch.object(
                feishu.FeishuAdapter, "send_private_card", side_effect=OSError("x")):
            post("", payload=self.private("工作要求：简短"))
            self.wait_sent(1)
        self.assertIn("没能发出", self.sent[0][3]["text"])
        self.assertEqual(self.cli("requirements", "request-approval"), 0)


class DraftingTest(TempDirCase, FakeServerCase):
    def setUp(self):
        super().setUp()
        self.url, self.calls = self.serve(reply("好的"))
        patcher = mock.patch.dict(os.environ, {
            "COWORKER_MODEL_BASE_URL": self.url, "COWORKER_MODEL_API_KEY": "fake-key"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init("--force", "--external-groups", "g2", *MODEL, "--model-groups", "g1,g2")
        self.store = Store(str(self.dir))

    def generate(self, group="g1", **kwargs):
        result = generate_reply(
            self.store.load_onboarding, group, "什么时候发布？", ModelClient(self.url, "m"),
            Inbox(self.dir / "inbox.jsonl"), self.store.memory,
            UsageLog(self.dir / "usage.jsonl"), requirements=self.store.requirements, **kwargs)
        return result, json.loads(self.calls[-1][2])["messages"]

    def test_used_in_system_message(self):
        self.store.requirements.propose("还没批准", "admin")
        result, messages = self.generate()
        self.assertFalse(result.used_requirements)
        self.assertNotIn("工作要求", messages[0]["content"])
        self.store.requirements.set(TEXT, "王经理")
        for scheduled in (False, True):
            result, messages = self.generate(scheduled=scheduled)
            self.assertTrue(result.used_requirements)
            self.assertIn(f"直属上级的工作要求：\n{TEXT}\n", messages[0]["content"])
            self.assertEqual("以任务要求为准" in messages[0]["content"], scheduled)
            self.assertNotIn("先说结论", messages[1]["content"])
            self.assertEqual(json.loads(messages[0]["content"].rpartition("\n")[2]), [])

    def test_never_sent_for_external_group(self):
        self.store.requirements.set("底价八折", "王经理")
        result, messages = self.generate(group="g2")
        self.assertFalse(result.used_requirements)
        self.assertNotIn("工作要求", json.dumps(messages, ensure_ascii=False))
        self.assertNotIn("底价八折", json.dumps(messages, ensure_ascii=False))

    def test_changed_before_send(self):
        self.store.requirements.set("旧要求", "王经理")
        original = ModelClient.complete

        def complete(client, messages, before_send):
            self.store.requirements.set("新要求", "王经理")
            return original(client, messages, before_send=before_send)

        with mock.patch.object(ModelClient, "complete", complete):
            with self.assertRaisesRegex(ValueError, "工作要求已变化"):
                self.generate()
        self.assertEqual(self.calls, [])

    def test_model_try_and_schedule_try(self):
        self.store.requirements.set(TEXT, "王经理")
        task = self.store.schedules.add("晨报", "g1", "09:00", "1-7", "写晨报", "admin")
        for args in (("model", "try", "--group", "g1", "--content", "问题"),
                     ("schedule", "try", task["id"])):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.cli(*args), 0)
            self.assertIn("直属上级的工作要求", out.getvalue())
            self.assertIn("先说结论", json.loads(self.calls[-1][2])["messages"][0]["content"])


if __name__ == "__main__":
    unittest.main()
