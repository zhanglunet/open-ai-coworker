"""交接：换上级或部门后，档案、旧批准、积压事项和卡片各怎么处理。飞书为本地模拟。"""
import contextlib
import io
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import InboundMessage  # noqa: E402
from test_approvals import ApprovalCase, FeishuCase  # noqa: E402

FULL = ("--force", "--external-groups", "g2", "--scopes", "read:group,draft:reply,x:y",
        "--collaborators", "赵小红", "--model-host", "127.0.0.1", "--model-name", "m",
        "--model-groups", "g1")


class HandoverCase(ApprovalCase):
    def handover(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(self.cli("handover", *args), code, out.getvalue())
        return out.getvalue()

    def coworker(self):
        return self.store.load_onboarding()

    def propose_memory(self):
        message = InboundMessage(
            platform="feishu", chat_id="g1", sender_id="ou_li", text="x", message_id="om_m")
        return self.store.proposals.add(message, "fact", "周四发版", "李小明")["id"]


class LocalTest(HandoverCase):
    def test_changes_people_and_keeps_the_rest(self):
        self.init(*FULL)
        self.store.memory.add("rule", "周报周四交", "王经理")
        self.store.requirements.set("先说结论", "王经理")
        self.store.schedules.add("晨报", "g1", "09:00", "1-7", "写晨报", "admin")
        before = self.coworker().profile.to_dict()
        out = self.handover("--supervisor", "李小明", "--department", "市场部")
        self.assertIn("王经理 -> 李小明", out)
        after = self.coworker()
        self.assertEqual(after.status, "pending_supervisor")
        self.assertEqual(after.profile.to_dict(),
                         {**before, "supervisor": "李小明", "department": "市场部"})
        self.assertEqual(len(self.store.memory.list()), 1)
        self.assertEqual(self.store.requirements.text(), "先说结论")
        self.assertTrue(self.store.schedules.list()[0]["enabled"])
        self.assertEqual(self.cli("onboard", "approve-supervisor", "--actor", "王经理"), 1)
        self.assertEqual(self.cli("onboard", "approve-supervisor", "--actor", "李小明"), 0)
        self.assertEqual(self.cli("onboard", "approve-department", "--actor", "部门负责人"), 0)
        self.assertTrue(self.coworker().is_active)
        entry = next(e for e in self.store.audit.all() if e["action"] == "coworker.handover")
        self.assertIn("supervisor=王经理 -> 李小明", entry["detail"])

    def test_approved_drafts_go_back_and_nothing_is_lost(self):
        approved, waiting, sent, rejected = (self.draft(f"第 {i} 条") for i in range(4))
        for draft_id in (approved, sent):
            self.store.drafts.approve(draft_id, "王经理")
        self.store.drafts.mark_sent(sent, "王经理")
        self.store.drafts.reject(rejected, "王经理")
        proposal = self.propose_memory()
        self.store.requirements.set("旧要求", "王经理")
        self.store.requirements.propose("新要求", "王经理")
        self.assertIn("1 条已批准未发送", self.handover("--supervisor", "李小明"))
        self.assertEqual([self.status(d) for d in (approved, waiting, sent, rejected)],
                         ["pending", "pending", "sent", "rejected"])
        self.assertEqual(self.store.proposals.get(proposal)["status"], "pending")
        self.assertEqual(self.store.requirements.text(), "旧要求")
        self.assertEqual(self.store.requirements.pending()["content"], "新要求")

    def test_refused_cases_change_nothing(self):
        self.init("--force", "--department-approver", "部门负责人")
        draft_id = self.draft()
        self.store.drafts.approve(draft_id, "王经理")
        path = self.dir / "coworker.json"
        original = path.read_text(encoding="utf-8")
        for args, reason in (
            ((), "没有要交接的"), (("--supervisor", " 王经理 "), "没有要交接的"),
            (("--supervisor", " "), "不能为空"), (("--supervisor", "小同"), "不能担任审批人"),
            (("--supervisor", "部门负责人"), "同一人"),
            (("--department", "市场部"), "--department-approver"),
            (("--department-approver", ""), "不能清空"),
            (("--supervisor", "李小明", "--actor", " "), "操作人"),
            (("--supervisor", "李小明", "--resend"), "不能与其他"),
        ):
            self.assertIn(reason, self.handover(*args, code=1), args)
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        self.assertEqual(self.status(draft_id), "sendable")

    def test_same_approver_must_be_allowed_again(self):
        self.init("--force", "--supervisor", "王经理", "--department-approver", "王经理",
                  "--allow-same-approver", active=False)
        args = ("--department", "市场部", "--department-approver", "王经理")
        self.assertIn("同一人", self.handover(*args, code=1))
        self.handover(*args, "--allow-same-approver")
        self.assertTrue(self.coworker().profile.allow_same_approver)
        self.handover("--supervisor", "李小明")
        self.assertFalse(self.coworker().profile.allow_same_approver)

    def test_draft_approvers(self):
        self.init("--force", "--draft-approvers", "王经理,李小明,赵小红")
        self.handover("--supervisor", "李小明")
        self.assertEqual(self.coworker().profile.draft_approvers, ["赵小红"])
        self.handover("--draft-approvers", "")
        self.assertEqual(self.coworker().profile.draft_approvers, [])
        self.handover("--supervisor", "钱经理", "--draft-approvers", "李小明")  # 写明了才保留
        self.assertEqual(self.coworker().profile.draft_approvers, ["李小明"])

    def test_suspended_stays_suspended(self):
        self.assertEqual(self.cli("onboard", "suspend", "--actor", "admin"), 0)
        self.assertIn("停用状态", self.handover("--supervisor", "李小明"))
        self.assertEqual(self.coworker().status, "suspended")
        self.assertEqual(self.coworker().profile.supervisor, "李小明")

    def test_before_init(self):
        (self.dir / "coworker.json").unlink()
        with self.assertRaises(SystemExit):
            self.cli("handover", "--supervisor", "李小明")


class CardTest(HandoverCase, FeishuCase):
    def setUp(self):
        super().setUp()
        self.bind("部门负责人", "ou_dept")
        self.init("--force", "--department-approver", "部门负责人", active=False)
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)
        self.assertEqual(self.cli("onboard", "submit", "--actor", "admin"), 0)
        self.approve_onboarding("ou_wang")

    def approve_onboarding(self, supervisor):
        with self.running_server() as post:
            approve, _ = self.pop_card(supervisor)
            post("", payload=self.click(approve, open_id=supervisor))
            deadline = time.monotonic() + 30
            while not self.sent and time.monotonic() < deadline:
                time.sleep(0.01)
            approve, _ = self.pop_card("ou_dept")
            post("", payload=self.click(approve, open_id="ou_dept"))
        self.assertTrue(self.coworker().is_active)

    def decide(self, value, open_id):
        return self.store.approvals.decide(value["request_id"], "approve", open_id)

    def test_unbound_supervisor_changes_nothing(self):
        original = (self.dir / "coworker.json").read_text(encoding="utf-8")
        self.assertIn("尚未绑定", self.handover("--supervisor", "钱经理", code=1))
        self.assertEqual((self.dir / "coworker.json").read_text(encoding="utf-8"), original)
        self.assertEqual(self.sent, [])

    def test_full_handover(self):
        draft_id, proposal = self.draft(), self.propose_memory()
        self.store.requirements.propose("简短", "王经理")
        old_cards = []
        for args in (("feishu", "request-approval", draft_id),
                     ("memory", "request-approval", proposal),
                     ("requirements", "request-approval")):
            self.assertEqual(self.cli(*args), 0)
            old_cards.append(self.pop_card()[0])
        self.handover("--supervisor", "李小明")
        self.assertEqual(self.coworker().auth_mode, "feishu")
        self.assertIn("入职审批通过后再", self.handover("--resend", code=1))
        self.assertEqual(len(self.sent), 1)
        self.approve_onboarding("ou_li")
        for value in old_cards:  # 原上级不能再批，新上级也不能用发给别人的卡片
            for open_id in ("ou_wang", "ou_li"):
                self.assertFalse(self.decide(value, open_id).decided)
        self.handover("--resend")
        self.assertEqual({s[1] for s in self.sent}, {"ou_li"})
        self.assertEqual(len(self.sent), 3)
        while self.sent:
            approve, _ = self.pop_card("ou_li")
            self.assertFalse(self.decide(approve, "ou_wang").decided)
            self.assertTrue(self.decide(approve, "ou_li").approved)
        self.assertEqual(self.status(draft_id), "sendable")
        self.assertEqual(self.store.proposals.get(proposal)["decided_by"], "李小明")
        self.assertEqual(self.store.requirements.text(), "简短")
        self.assertIn("没有要补发", self.handover("--resend"))

    def test_old_cards_stay_void_after_switching_back(self):
        draft_id, proposal = self.draft(), self.propose_memory()
        self.store.requirements.propose("简短", "王经理")
        old_cards = []
        for args in (("feishu", "request-approval", draft_id),
                     ("memory", "request-approval", proposal),
                     ("requirements", "request-approval")):
            self.assertEqual(self.cli(*args), 0)
            old_cards.append(self.pop_card()[0])
        self.assertIn("尚未绑定", self.handover("--supervisor", "钱经理", code=1))
        self.assertEqual([r["status"] for r in self.store.approvals.list()][-3:],
                         ["pending"] * 3)  # 交接失败不影响卡片
        self.handover("--supervisor", "李小明")
        self.sent.clear()
        self.handover("--supervisor", "王经理")
        self.approve_onboarding("ou_wang")
        for value in old_cards:
            self.assertIn("已作废", self.decide(value, "ou_wang").message)
        self.assertEqual(self.status(draft_id), "pending")

    def test_handover_during_onboarding_voids_old_card(self):
        self.handover("--supervisor", "李小明")
        old, _ = self.pop_card("ou_li")
        self.handover("--supervisor", "王经理")
        self.assertFalse(self.decide(old, "ou_li").decided)
        self.assertEqual(self.coworker().status, "pending_supervisor")
        self.approve_onboarding("ou_wang")

    def test_undelivered_card_can_be_resent(self):
        self.fail_types = {"open_id"}
        self.assertIn("onboard request-approval", self.handover("--supervisor", "李小明", code=1))
        self.assertEqual(self.coworker().status, "pending_supervisor")
        self.fail_types = set()
        self.assertEqual(self.cli("onboard", "request-approval", "--actor", "admin"), 0)
        self.approve_onboarding("ou_li")

    def test_new_supervisor_told_about_requirements(self):
        self.store.requirements.propose("底价八折", "王经理")
        self.store.requirements.decide(
            self.store.requirements.pending()["id"], True, "王经理", auth="verified")
        self.handover("--supervisor", "李小明")
        card = json.dumps(self.sent[-1][3], ensure_ascii=False)
        self.assertIn("沿用现有的工作要求", card)
        self.assertNotIn("底价八折", card)

    def test_resend_skips_old_and_tasknet_drafts_and_continues_after_failure(self):
        old, _ = self.draft("旧"), self.draft("新")
        self.store.drafts.add("任务结果", "tasknet", "小同", reply_to="task:1")
        self.store.drafts.add("不在白名单", "gX", "小同")
        path = self.dir / "drafts.json"
        drafts = json.loads(path.read_text(encoding="utf-8"))
        next(d for d in drafts if d["id"] == old)["created_at"] = "2020-01-01T00:00:00+00:00"
        path.write_text(json.dumps(drafts), encoding="utf-8")
        self.propose_memory()
        out = self.handover("--resend", code=1)
        self.assertIn("另有 1 条", out)
        self.assertIn("不在白名单内", out)
        self.assertEqual(len(self.sent), 2)


if __name__ == "__main__":
    unittest.main()
