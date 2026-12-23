"""卡片审批单测：点击人校验、一次性、过期、内容绑定、并发、端到端发送。"""
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_governance import FAKE_ENV, TempDirCase  # noqa: E402

from open_ai_coworker import feishu  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402


class ApprovalCase(TempDirCase):
    def setUp(self):
        super().setUp()
        self.init()
        self.store = Store(str(self.dir))
        self.bind("王经理", "ou_wang")
        self.bind("李小明", "ou_li")

    def bind(self, name, open_id):
        person, code = self.store.people.invite(name, "admin")
        check = self.store.people.bind(code, open_id)
        self.store.people.confirm(person["id"], check, "admin")
        return person["id"]

    def draft(self, content="收到，明天给结论", by="小同"):
        return self.store.drafts.add(content, "g1", by)["id"]

    def status(self, draft_id):
        return self.store.drafts.get(draft_id)["status"]


class DecideTest(ApprovalCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.approvals = self.store.approvals
        self.approvals._clock = lambda: self.now
        self.draft_id = self.draft()
        self.request = self.approvals.create(self.draft_id, "小同")[0]

    def click(self, decision="approve", open_id="ou_wang", request=None):
        return self.approvals.decide((request or self.request)["id"], decision, open_id, "ev_1")

    def assert_not_effective(self, outcome, status="pending"):
        self.assertFalse(outcome.decided)
        self.assertFalse(outcome.approved)
        self.assertEqual(self.status(self.draft_id), status)

    def test_approve_records_verified_identity(self):
        outcome = self.click()
        self.assertTrue(outcome.approved)
        self.assertEqual(self.status(self.draft_id), "sendable")
        entry = self.store.audit.tail(1)[0]
        self.assertEqual(entry["action"], "draft.approve")
        self.assertEqual(entry["actor"], "王经理")
        self.assertEqual((entry["via"], entry["auth"]), ("feishu_card", "verified"))
        self.assertEqual(entry["actor_id"], self.request["approver_id"])
        self.assertEqual((entry["request_id"], entry["event_id"]), (self.request["id"], "ev_1"))

    def test_reject(self):
        outcome = self.click("reject")
        self.assertTrue(outcome.decided)
        self.assertFalse(outcome.approved)
        self.assertEqual(self.status(self.draft_id), "rejected")

    def test_second_click_has_no_effect(self):
        self.click()
        self.assert_not_effective(self.click(), "sendable")
        self.assert_not_effective(self.click("reject"), "sendable")

    def test_wrong_person_denied_and_audited(self):
        for open_id in ("ou_li", "ou_stranger", ""):
            self.assert_not_effective(self.click(open_id=open_id))
            self.assertEqual(self.store.audit.tail(1)[0]["action"], "approval.denied")
        self.assertTrue(self.click().approved)  # 不影响本人之后审批

    def test_disabled_approver_denied(self):
        self.store.people.disable(self.request["approver_id"], "admin")
        self.assert_not_effective(self.click())

    def test_rebound_account_cannot_use_old_card(self):
        self.store.people.disable(self.request["approver_id"], "admin")
        self.bind("王经理", "ou_wang")
        self.assert_not_effective(self.click())

    def test_changed_supervisor_denied(self):
        self.assertEqual(self.cli(
            "init", "--force", "--name", "小同", "--department", "产品部",
            "--supervisor", "李小明", "--groups", "g1"), 0)
        self.cli("onboard", "submit", "--actor", "admin")
        self.cli("onboard", "approve-supervisor", "--actor", "李小明")
        self.cli("onboard", "approve-department", "--actor", "部门负责人")
        self.assert_not_effective(self.click())

    def test_expired(self):
        self.now += 24 * 3600
        self.assert_not_effective(self.click())

    def test_unknown_request_or_decision(self):
        self.assert_not_effective(self.click(request={"id": "nope"}))
        self.assert_not_effective(self.click("approve_all"))

    def test_changed_content_denied(self):
        path = self.dir / "drafts.json"
        for field, value in (("content", "别的内容"), ("group_id", "g2")):
            original = path.read_text(encoding="utf-8")
            data = json.loads(original)
            data[0][field] = value
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assert_not_effective(self.click())
            path.write_text(original, encoding="utf-8")

    def test_suspended_blocks_approve_but_not_reject(self):
        self.cli("onboard", "suspend", "--actor", "admin")
        self.assert_not_effective(self.click())
        self.assertTrue(self.click("reject").decided)

    def test_draft_decided_elsewhere(self):
        self.store.drafts.reject(self.draft_id, "王经理")
        self.assert_not_effective(self.click(), "rejected")

    def test_resend_voids_old_card(self):
        new = self.approvals.create(self.draft_id, "小同")[0]
        self.assert_not_effective(self.click())
        self.assertTrue(self.click(request=new).approved)

    def test_concurrent_approve_and_reject_only_one_wins(self):
        outcomes = []
        barrier = threading.Barrier(8)

        def run(decision):
            store = Store(str(self.dir))
            store.approvals._clock = lambda: self.now
            barrier.wait()
            outcomes.append(store.approvals.decide(self.request["id"], decision, "ou_wang"))

        threads = [threading.Thread(target=run, args=(d,)) for d in ("approve", "reject") * 4]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(len(outcomes), 8)
        winners = [o for o in outcomes if o.decided]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.status(self.draft_id), "sendable" if winners[0].approved else "rejected")


class CreateTest(ApprovalCase):
    def test_refused_cases(self):
        approvals = self.store.approvals
        own = self.draft(by="王经理")
        with self.assertRaisesRegex(ValueError, "自己的草稿"):
            approvals.create(own, "小同")
        done = self.draft()
        self.store.drafts.reject(done, "王经理")
        with self.assertRaisesRegex(ValueError, "无需审批"):
            approvals.create(done, "小同")
        outside = self.store.drafts.add("x", "gX", "小同")["id"]
        with self.assertRaisesRegex(ValueError, "白名单"):
            approvals.create(outside, "小同")
        supervisor = self.store.people.find_active(name="王经理")
        self.store.people.disable(supervisor["id"], "admin")
        with self.assertRaisesRegex(ValueError, "尚未绑定"):
            approvals.create(self.draft(), "小同")
        self.assertEqual(approvals.list(), [])


class CardTest(unittest.TestCase):
    DRAFT = {"group_id": "g1", "created_by": "小同", "content": "**[点我](x)**", "decided_by": "王经理"}

    def test_content_shown_literally_and_not_forwardable(self):
        card = feishu.approval_card(self.DRAFT, "req")
        self.assertFalse(card["config"]["enable_forward"])
        self.assertFalse(card["config"]["enable_forward_interaction"])
        texts = [e["text"] for e in card["body"]["elements"]]
        self.assertTrue(all(t["tag"] == "plain_text" for t in texts))
        self.assertIn(self.DRAFT["content"], [t["content"] for t in texts])

    def test_oversized_draft_refused_not_truncated(self):
        with self.assertRaises(ValueError):
            feishu.approval_card({**self.DRAFT, "content": "长" * 10000}, "req")

    def test_final_card_has_no_buttons(self):
        body = feishu.decision_response("已批准", self.DRAFT, True)
        self.assertNotIn('"button"', json.dumps(body))
        self.assertNotIn("card", feishu.decision_response("未生效", None, False))


class CallbackEndToEndTest(ApprovalCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.fail_types = set()

        def transport(method, url, headers, body):
            if "tenant_access_token" in url:
                return {"code": 0, "tenant_access_token": "t-fake", "expire": 7200}
            id_type = url.rpartition("=")[2]
            if id_type in self.fail_types:
                return {"code": 230013, "msg": "no availability"}
            self.sent.append((id_type, body["receive_id"], body["msg_type"], json.loads(body["content"])))
            return {"code": 0, "data": {}}

        for patcher in (
            mock.patch.dict(os.environ, FAKE_ENV),
            mock.patch.object(feishu, "urllib_transport", transport),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def request_card(self, draft_id):
        """发起审批，返回两个按钮的回传值。"""
        self.assertEqual(self.cli("feishu", "request-approval", draft_id), 0)
        id_type, receive_id, msg_type, card = self.sent.pop()
        self.assertEqual((id_type, receive_id, msg_type), ("open_id", "ou_wang", "interactive"))
        return [e["behaviors"][0]["value"] for e in card["body"]["elements"] if e["tag"] == "button"]

    @staticmethod
    def click(value, open_id="ou_wang", token="verify-me", app_id="cli_fake"):
        return {
            "schema": "2.0",
            "header": {"event_type": "card.action.trigger", "event_id": "ev_1",
                       "token": token, "app_id": app_id},
            "event": {"operator": {"open_id": open_id}, "action": {"tag": "button", "value": value}},
        }

    def test_approve_sends_once(self):
        draft_id = self.draft()
        approve, _ = self.request_card(draft_id)
        with self.running_server() as post:
            post("", payload=self.click(approve, open_id="ou_li"))
            self.assertEqual(post.body["toast"]["type"], "warning")
            self.assertNotIn("card", post.body)
            post("", payload=self.click(approve))
            self.assertEqual(post.body["toast"], {"type": "success", "content": "已批准"})
            self.assertEqual(post.body["card"]["type"], "raw")
            post("", payload=self.click(approve))
            self.assertNotIn("card", post.body)
        self.assertEqual(self.sent, [("chat_id", "g1", "text", {"text": "收到，明天给结论"})])
        self.assertEqual(self.status(draft_id), "sent")
        entry = self.store.audit.tail(1)[0]
        self.assertEqual((entry["action"], entry["auth"]), ("draft.send", "verified"))

    def test_reject_sends_nothing(self):
        draft_id = self.draft()
        _, reject = self.request_card(draft_id)
        with self.running_server() as post:
            post("", payload=self.click(reject))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.status(draft_id), "rejected")

    def test_forged_callbacks_rejected(self):
        draft_id = self.draft()
        approve, _ = self.request_card(draft_id)
        adapter = feishu.FeishuAdapter("cli_fake", "fake", "verify-me")
        on_card = mock.Mock()
        for payload in (self.click(approve, token="wrong"), self.click(approve, token=None),
                        self.click(approve, app_id="cli_other")):
            status, _ = feishu.process_webhook(payload, adapter, [], mock.Mock(), on_card=on_card)
            self.assertEqual(status, 403)
        on_card.assert_not_called()

    def test_malformed_value_is_harmless(self):
        with self.running_server() as post:
            for value in (None, "approve", {}, {"request_id": ["x"], "decision": {}}):
                self.assertEqual(post("", payload=self.click(value)), 200)
                self.assertEqual(post.body["toast"]["type"], "warning")

    def test_send_failure_keeps_draft_and_notifies_approver(self):
        draft_id = self.draft()
        approve, _ = self.request_card(draft_id)
        self.fail_types = {"chat_id"}
        with self.running_server() as post:
            post("", payload=self.click(approve))
        self.assertEqual(self.status(draft_id), "sendable")
        self.assertEqual([s[:3] for s in self.sent], [("open_id", "ou_wang", "text")])

    def test_undelivered_or_oversized_card_voids_request(self):
        self.fail_types = {"open_id"}
        self.assertEqual(self.cli("feishu", "request-approval", self.draft()), 1)
        self.fail_types = set()
        self.assertEqual(self.cli("feishu", "request-approval", self.draft("长" * 10000)), 1)
        self.assertEqual([r["status"] for r in self.store.approvals.list()], ["void", "void"])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
