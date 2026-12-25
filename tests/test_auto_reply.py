"""按群授权直接回复：谁能免逐条审批、中断恢复、授权收回。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.autodraft import JobQueue  # noqa: E402
from open_ai_coworker.feishu import FeishuError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_auto_reply  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from test_autodraft import EndToEndTest as AutoDraftEndToEnd  # noqa: E402
from test_autodraft import WorkerTest as AutoDraftWorker  # noqa: E402
from test_autodraft import message  # noqa: E402

MODEL = ("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1", "--force")
GRANT = ("--auto-reply-groups", "g1")


def profile(**kwargs):
    base = {
        "name": "小同", "department": "产品部", "supervisor": "王经理",
        "scopes": ["read:group", "draft:reply"],
        "group_allowlist": ["g1", "g2", "g-secret", "g-out", "g-read"],
        "sensitive_groups": ["g-secret"], "external_groups": ["g-out"],
        "model_host": "m.example.com", "model_name": "m", "allow_sensitive_model": True,
        "model_groups": ["g1", "g2", "g-secret", "g-out"], "auto_reply_groups": ["g1"],
    }
    return CoworkerProfile(**{**base, **kwargs})


def draft(**kwargs):
    return {"group_id": "g1", "created_by": "小同", "reply_to": "om_1", **kwargs}


class PolicyTest(unittest.TestCase):
    def test_profile_limits(self):
        self.assertEqual(CoworkerProfile.from_dict(profile().to_dict()), profile())
        old = profile().to_dict()
        del old["auto_reply_groups"]  # 旧档案没有这一项，仍逐条审批
        self.assertEqual(CoworkerProfile.from_dict(old).auto_reply_groups, [])
        for group in ("g-secret", "g-out", "g-read"):
            with self.assertRaises(ValueError):
                profile(auto_reply_groups=[group])

    def test_shown_on_onboarding_card(self):
        card = "\n".join(_profile_lines(profile()))
        self.assertIn("发出前没有人检查", card)
        self.assertIn("外部人员：g1", card)
        self.assertIn("逐条批准", "\n".join(_profile_lines(profile(auto_reply_groups=[]))))

    def test_only_replies_to_questions_in_granted_group(self):
        active = Onboarding(profile(), status=ACTIVE)
        self.assertTrue(authorize_auto_reply(active, draft()).allowed)
        for item in (
            draft(group_id="g2"), draft(reply_to=""), draft(reply_to="", run_id="r1"),
            draft(reply_to="task:1"), draft(created_by="王经理"), draft(allow_mentions=True),
        ):
            self.assertFalse(authorize_auto_reply(active, item).allowed, item)
        self.assertFalse(authorize_auto_reply(Onboarding(profile()), draft()).allowed)


class WorkerTest(AutoDraftWorker):
    """获授权后，原有的排队、去重、过时等规则照旧（继承的用例默认未授权）。"""

    def setUp(self):
        super().setUp()
        self.posted = []
        self.post = lambda draft_id: self.store.drafts.mark_sent(draft_id, "auto_reply")

        def send(draft_id):
            self.posted.append(draft_id)
            self.post(draft_id)

        self.worker._send = send

    def grant(self):
        self.init(*MODEL, *GRANT)

    def process(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.process(self.queue.claim())
        return self.queue.list()[-1]

    def test_replies_without_card(self):
        self.grant()
        job = self.run_one()
        self.assertEqual((job["status"], self.posted, self.delivered),
                         ("done", [job["draft_id"]], []))
        saved = self.store.drafts.get(job["draft_id"])
        self.assertEqual((saved["status"], saved["decided_by"]), ("sent", "auto_reply"))
        entry = next(e for e in self.store.audit.tail(10) if e["action"] == "draft.auto_approve")
        self.assertEqual((entry["actor"], entry["via"]), ("auto_reply", "auto"))
        self.assertIn("supervisor=王经理", entry["detail"])

    def test_not_granted_goes_to_approval(self):
        job = self.run_one()
        self.assertEqual((self.posted, self.delivered), ([], [job["draft_id"]]))

    def test_grant_withdrawn_while_generating(self):
        self.grant()

        def answer(job):
            self.init(*MODEL)
            return "下周三"

        self.answer = answer
        job = self.run_one()
        self.assertEqual((self.posted, self.delivered), ([], [job["draft_id"]]))
        self.assertEqual(self.status(job["draft_id"]), "pending")

    def test_scheduled_still_needs_approval(self):
        self.grant()
        self.queue.add_scheduled({"id": "t1", "group_id": "g1", "prompt": "写晨报", "name": "晨报"},
                                 self.now)
        job = self.process()
        self.assertEqual((job["status"], self.posted, self.delivered),
                         ("done", [], [job["draft_id"]]))

    def interrupted(self):
        self.grant()
        self.queue.add(message(), "问题")
        self.queue.claim()
        saved = self.store.drafts.add("已存", "g1", "小同", reply_to="om_1", question="问题")
        self.store.drafts.approve_auto(saved["id"], "")
        self.queue.recover()
        return saved["id"]

    def test_interrupted_before_sending_resumes(self):
        draft_id = self.interrupted()
        self.assertEqual(self.process()["status"], "done")
        self.assertEqual((self.generated, self.posted), ([], [draft_id]))

    def test_interrupted_too_long_ago_not_sent(self):
        self.interrupted()
        self.now += 31 * 60
        self.assertEqual(self.process()["status"], "skipped")
        self.assertEqual(self.posted, [])

    def test_send_failure_reported(self):
        self.grant()

        def fail(draft_id):
            raise FeishuError("HTTP 500")

        self.post = fail
        job = self.run_one()
        self.assertEqual(job["status"], "failed")
        self.assertIn("feishu send-draft", job["reason"])
        self.assertEqual((self.status(job["draft_id"]), self.delivered), ("sendable", []))


class EndToEndTest(AutoDraftEndToEnd):
    """继承的用例默认未授权，确认原有流程不变。"""

    def test_direct_reply(self):
        self.init(*MODEL, *GRANT)
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            post("", payload=self.event())  # 平台重复推送
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "done")
        self.assertEqual(self.replies, [("om_q", "下周三发布")])
        self.assertEqual(self.sent, [])  # 没有审批卡片
        system = json.loads(self.calls[0][2])["messages"][0]["content"]
        self.assertIn("不经人逐条审批", system)
        self.assertNotIn("获批", system)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli("model", "usage")
        self.assertIn("累计 1 条：批准 0、拒绝 0、待审批 0、直接回复 1", out.getvalue())

    def test_reviewed_prompt_says_so(self):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "done")
        system = json.loads(self.calls[0][2])["messages"][0]["content"]
        self.assertIn("由人审批后才会发出", system)
        self.assertNotIn("不经人逐条审批", system)

    def test_grant_with_handover_keeps_the_rest(self):
        before = self.store.load_onboarding().profile
        self.assertEqual(self.cli("handover", *GRANT), 0)
        after = self.store.load_onboarding()
        self.assertEqual(after.status, "pending_supervisor")  # 重新批准前不生效
        self.assertEqual(after.profile, CoworkerProfile.from_dict(
            {**before.to_dict(), "auto_reply_groups": ["g1"]}))
        self.assertEqual(self.cli("handover", "--auto-reply-groups", "g2"), 1)  # 未允许发给模型
        self.assertEqual(self.cli("handover", "--auto-reply-groups", ""), 0)
        self.assertEqual(self.store.load_onboarding().profile, before)


del AutoDraftWorker, AutoDraftEndToEnd  # 避免在本文件里重复运行原用例类

if __name__ == "__main__":
    unittest.main()
