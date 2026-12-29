"""卡片审批单测：点击人校验、一次性、过期、内容绑定、并发、端到端发送。"""
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_governance import FAKE_ENV, TempDirCase  # noqa: E402

from open_ai_coworker import CoworkerProfile, Decision, feishu, send_draft  # noqa: E402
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
        self.request = self.approvals.create_draft(self.draft_id, "小同").request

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
        self.assertEqual(entry["actor_id"], self.request["approver_ids"][0])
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
        self.store.people.disable(self.request["approver_ids"][0], "admin")
        self.assert_not_effective(self.click())

    def test_rebound_account_cannot_use_old_card(self):
        self.store.people.disable(self.request["approver_ids"][0], "admin")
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
        new = self.approvals.create_draft(self.draft_id, "小同").request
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
            approvals.create_draft(own, "小同")
        done = self.draft()
        self.store.drafts.reject(done, "王经理")
        with self.assertRaisesRegex(ValueError, "无需审批"):
            approvals.create_draft(done, "小同")
        outside = self.store.drafts.add("x", "gX", "小同")["id"]
        with self.assertRaisesRegex(ValueError, "白名单"):
            approvals.create_draft(outside, "小同")
        supervisor = self.store.people.find_active(name="王经理")
        self.store.people.disable(supervisor["id"], "admin")
        with self.assertRaisesRegex(ValueError, "尚未绑定"):
            approvals.create_draft(self.draft(), "小同")
        self.assertEqual(approvals.list(), [])


class CardTest(unittest.TestCase):
    def test_content_shown_literally_and_not_forwardable(self):
        card = feishu.approval_card("标题", ["**[点我](x)**"], "req", "批准")
        self.assertFalse(card["config"]["enable_forward"])
        self.assertFalse(card["config"]["enable_forward_interaction"])
        texts = [e["text"] for e in card["body"]["elements"]]
        self.assertTrue(all(t["tag"] == "plain_text" for t in texts))
        self.assertEqual(texts[0]["content"], "**[点我](x)**")

    def test_oversized_content_refused_not_truncated(self):
        with self.assertRaises(ValueError):
            feishu.approval_card("标题", ["长" * 10000], "req", "批准")

    def test_final_card_has_no_buttons(self):
        self.assertNotIn('"button"', json.dumps(feishu.decision_response("已批准", ["x"], True)))
        self.assertNotIn("card", feishu.toast_response("未生效"))


class FeishuCase(ApprovalCase):
    """模拟飞书接口，记录发出的消息。"""

    def setUp(self):
        super().setUp()
        self.sent = []
        self.fail_types = set()

        def transport(method, url, headers, body):
            if "tenant_access_token" in url:
                return {"code": 0, "tenant_access_token": "t-fake", "expire": 7200}
            if url.endswith("/reactions"):  # 收到提问时加的表情，见 test_responsive
                return {"code": 0, "data": {}}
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

    def pop_card(self, open_id="ou_wang"):
        """取出最近发出的卡片，返回两个按钮的回传值。"""
        id_type, receive_id, msg_type, card = self.sent.pop()
        self.assertEqual((id_type, receive_id, msg_type), ("open_id", open_id, "interactive"))
        return [e["behaviors"][0]["value"] for e in card["body"]["elements"] if e["tag"] == "button"]

    @staticmethod
    def click(value, open_id="ou_wang", token="verify-me", app_id="cli_fake"):
        return {
            "schema": "2.0",
            "header": {"event_type": "card.action.trigger", "event_id": "ev_1",
                       "token": token, "app_id": app_id},
            "event": {"operator": {"open_id": open_id}, "action": {"tag": "button", "value": value}},
        }


class DraftCallbackTest(FeishuCase):
    def request_card(self, draft_id):
        self.assertEqual(self.cli("feishu", "request-approval", draft_id), 0)
        return self.pop_card()

    def test_approve_sends_once(self):
        draft_id = self.draft()
        approve, _ = self.request_card(draft_id)
        with self.running_server() as post:
            post("", payload=self.click(approve, open_id="ou_li"))
            self.assertEqual(post.body["toast"]["type"], "warning")
            self.assertNotIn("card", post.body)
            post("", payload=self.click(approve))
            self.assertEqual(post.body["toast"], {"type": "success", "content": "已批准（王经理）"})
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


class FeishuModeTest(FeishuCase):
    """auth_mode=feishu：入职走卡片、CLI 审批关闭、切换时旧批准作废。"""

    PROFILE = ("init", "--force", "--name", "小同", "--department", "产品部",
               "--supervisor", "王经理", "--department-approver", "李小明", "--groups", "g1,g2")

    def setUp(self):
        super().setUp()
        self.assertEqual(self.cli(*self.PROFILE), 0)

    def enable(self):
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)

    def coworker(self):
        return self.store.load_onboarding()

    def submit(self):
        self.assertEqual(self.cli("onboard", "submit", "--actor", "admin"), 0)
        return self.pop_card()

    def onboard(self, post):
        approve, _ = self.submit()
        post("", payload=self.click(approve))
        self.wait_for(lambda: self.sent)
        approve, _ = self.pop_card("ou_li")
        post("", payload=self.click(approve, open_id="ou_li"))
        self.assertEqual(self.coworker().status, "active")

    def wait_for(self, condition):
        """响应先于后续发送返回，等后台动作完成。"""
        deadline = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), deadline, "等待超时")
            time.sleep(0.01)

    def test_full_onboarding_by_cards(self):
        self.enable()
        with self.running_server() as post:
            approve, _ = self.submit()
            post("", payload=self.click(approve, open_id="ou_li"))  # 部门审批人不能代替上级
            self.assertEqual(self.coworker().status, "pending_supervisor")
            post("", payload=self.click(approve))
            self.assertEqual(self.coworker().status, "pending_department")
            self.wait_for(lambda: self.sent)
            approve, _ = self.pop_card("ou_li")
            post("", payload=self.click(approve))  # 上级不能代替部门审批人
            self.assertEqual(self.coworker().status, "pending_department")
            post("", payload=self.click(approve, open_id="ou_li"))
        self.assertEqual(self.coworker().status, "active")
        entries = {e["action"]: e for e in self.store.audit.all()}
        for action in ("onboard.approve_supervisor", "onboard.approve_department"):
            self.assertEqual(entries[action]["auth"], "verified")

    def test_cli_approvals_closed(self):
        self.enable()
        self.submit()
        self.assertEqual(self.cli("onboard", "approve-supervisor", "--actor", "王经理"), 1)
        self.assertEqual(self.coworker().status, "pending_supervisor")
        draft_id = self.draft()
        for verb in ("approve", "reject"):
            self.assertEqual(self.cli("draft", verb, draft_id, "--by", "王经理"), 1)
        self.assertEqual(self.status(draft_id), "pending")
        self.assertEqual(self.cli("onboard", "suspend", "--actor", "admin"), 0)  # 停用仍可用

    def test_recreating_profile_keeps_auth_mode(self):
        self.enable()
        self.assertEqual(self.cli(*self.PROFILE), 0)
        self.assertEqual(self.coworker().auth_mode, "feishu")
        self.submit()
        self.assertEqual(self.cli("onboard", "approve-supervisor", "--actor", "王经理"), 1)
        # 新审批人未绑定时不能重建
        self.assertEqual(self.cli(*self.PROFILE, "--supervisor", "赵经理"), 1)
        self.assertEqual(self.coworker().profile.supervisor, "王经理")

    def test_switch_voids_earlier_approvals(self):
        self.activate_locally()
        draft_id = self.draft()
        self.store.drafts.approve(draft_id, "王经理")
        self.enable()
        self.assertEqual(self.coworker().status, "draft")
        self.assertEqual(self.status(draft_id), "pending")
        self.assertEqual(self.cli("feishu", "send-draft", draft_id), 1)
        with self.running_server() as post:
            self.onboard(post)
        self.assertEqual(self.cli("auth", "set", "local"), 0)  # 切回同样作废
        self.assertEqual(self.coworker().status, "draft")
        self.assertEqual(self.coworker().profile.approver_ids, {})
        self.assertEqual(self.cli("auth", "set", "local"), 1)

    def activate_locally(self):
        self.cli("onboard", "submit", "--actor", "admin")
        self.cli("onboard", "approve-supervisor", "--actor", "王经理")
        self.assertEqual(self.cli("onboard", "approve-department", "--actor", "别人"), 1)
        self.assertEqual(self.cli("onboard", "approve-department", "--actor", "李小明"), 0)

    def test_switch_waits_for_send_in_progress(self):
        self.activate_locally()
        draft_id = self.draft()
        self.store.drafts.approve(draft_id, "王经理")
        sending, release = threading.Event(), threading.Event()

        class SlowAdapter:
            name = "fake"

            def send_text(self, chat_id, content, dedup_key=""):
                sending.set()
                release.wait(10)

        sender = threading.Thread(target=send_draft, args=(
            self.store.drafts, draft_id, SlowAdapter(), lambda d: Decision(True, "")))
        sender.start()
        self.assertTrue(sending.wait(10))
        switcher = threading.Thread(target=self.enable)
        switcher.start()
        time.sleep(0.1)
        self.assertTrue(switcher.is_alive())
        release.set()
        sender.join(10)
        switcher.join(10)
        self.assertEqual(self.status(draft_id), "sent")  # 已发出的不会退回再发一次

    def test_reject_returns_to_draft(self):
        self.enable()
        with self.running_server() as post:
            _, reject = self.submit()
            post("", payload=self.click(reject))
        self.assertEqual(self.coworker().status, "draft")
        self.assertEqual(self.sent, [])

    def test_card_from_previous_round_is_void(self):
        self.enable()
        old, _ = self.submit()
        self.cli("onboard", "suspend", "--actor", "admin")
        self.cli("onboard", "reinstate", "--actor", "admin")
        self.fail_types = {"open_id"}  # 新一轮的卡片没发出去，旧卡片也不能用
        self.assertEqual(self.cli("onboard", "submit", "--actor", "admin"), 1)
        outcome = self.store.approvals.decide(old["request_id"], "approve", "ou_wang")
        self.assertFalse(outcome.decided)
        self.assertEqual(self.coworker().status, "pending_supervisor")
        self.fail_types = set()
        self.assertEqual(self.cli("onboard", "request-approval", "--actor", "admin"), 0)
        approve, _ = self.pop_card()
        self.assertTrue(self.store.approvals.decide(approve["request_id"], "approve", "ou_wang").approved)

    def test_round_id_alone_invalidates_card(self):
        self.enable()
        old, _ = self.submit()
        for action in ("suspend", "reinstate", "submit"):  # 不建新请求，只推进状态
            onboarding = self.coworker()
            getattr(onboarding, action)("admin")
            self.store.coworker.save(onboarding)
        self.assertFalse(self.store.approvals.decide(old["request_id"], "approve", "ou_wang").decided)
        self.assertEqual(self.coworker().status, "pending_supervisor")

    def test_undelivered_department_card_notifies_supervisor(self):
        self.enable()
        approve, _ = self.submit()
        department = self.store.people.find_active(name="李小明")
        self.store.people.disable(department["id"], "admin")
        with self.running_server() as post:
            post("", payload=self.click(approve))
        self.assertEqual(self.coworker().status, "pending_department")
        self.assertEqual([s[:3] for s in self.sent], [("open_id", "ou_wang", "text")])

    def test_rebinding_same_name_needs_new_onboarding(self):
        self.enable()
        old = self.store.people.find_active(name="王经理")
        self.store.people.disable(old["id"], "admin")
        self.bind("王经理", "ou_new")
        self.assertEqual(self.cli("onboard", "submit", "--actor", "admin"), 1)
        self.assertEqual(self.sent, [])
        self.enable()  # 重新固定审批人
        self.assertEqual(self.coworker().status, "draft")
        self.cli("onboard", "submit", "--actor", "admin")
        self.pop_card("ou_new")

    def test_extra_draft_approver(self):
        self.bind("赵小红", "ou_zhao")
        self.assertEqual(self.cli(*self.PROFILE, "--draft-approvers", "赵小红"), 0)
        self.enable()
        with self.running_server() as post:
            self.onboard(post)
            draft_id = self.draft()
            self.assertEqual(self.cli("feishu", "request-approval", draft_id), 0)
            self.assertEqual([s[1] for s in self.sent], ["ou_wang", "ou_zhao"])
            approve, _ = self.pop_card("ou_zhao")
            self.sent.clear()
            post("", payload=self.click(approve, open_id="ou_zhao"))
            post("", payload=self.click(approve))  # 另一位再点不会重复发送
        self.assertEqual([s[:2] for s in self.sent], [("chat_id", "g1")])
        own = self.draft(by="赵小红")
        self.sent.clear()
        self.assertEqual(self.cli("feishu", "request-approval", own), 0)
        self.assertEqual([s[1] for s in self.sent], ["ou_wang"])  # 起草人收不到自己的审批

    def test_enable_requires_bound_distinct_approvers(self):
        self.assertEqual(self.cli(*self.PROFILE, "--department-approver", "没绑定"), 0)
        self.assertEqual(self.cli("auth", "set", "feishu"), 1)
        self.assertEqual(self.cli(*self.PROFILE, "--department-approver", ""), 0)
        self.assertEqual(self.cli("auth", "set", "feishu"), 1)
        same = (*self.PROFILE, "--department-approver", "王经理")
        self.assertEqual(self.cli(*same), 1)
        self.assertEqual(self.cli(*same, "--allow-same-approver"), 0)
        self.enable()
        self.assertEqual(self.coworker().auth_mode, "feishu")

    def test_onboarding_card_needs_feishu_mode(self):
        self.cli("onboard", "submit", "--actor", "admin")
        self.assertEqual(self.cli("onboard", "request-approval", "--actor", "admin"), 1)
        self.assertEqual(self.sent, [])


class CompatibilityTest(ApprovalCase):
    def test_old_files_still_load(self):
        path = self.dir / "coworker.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data = {"status": "active", "profile": {
            k: v for k, v in data["profile"].items()
            if k not in ("department_approver", "draft_approvers", "allow_same_approver", "approver_ids")
        }}
        path.write_text(json.dumps(data), encoding="utf-8")
        onboarding = self.store.load_onboarding()
        self.assertEqual((onboarding.auth_mode, onboarding.status), ("local", "active"))

        draft_id = self.draft()
        request = self.store.approvals.create_draft(draft_id, "小同").request
        old = {k: v for k, v in request.items() if k not in ("kind", "target", "approver_ids")}
        old.update(draft_id=draft_id, approver_id=request["approver_ids"][0])
        (self.dir / "approvals.json").write_text(json.dumps([old]), encoding="utf-8")
        self.assertEqual(self.store.approvals.list()[0]["target"], draft_id)
        self.assertFalse(self.store.approvals.decide(old["id"], "approve", "ou_li").decided)

    def test_profile_round_trip(self):
        profile = CoworkerProfile("小同", "产品部", "王经理", department_approver="李小明",
                                  draft_approvers=["赵小红"], approver_ids={"王经理": "p1"})
        self.assertEqual(CoworkerProfile.from_dict(profile.to_dict()), profile)


if __name__ == "__main__":
    unittest.main()
