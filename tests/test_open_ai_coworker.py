"""unittest：状态机、权限、记忆 supersede、草稿审批、审计追加、CLI 冒烟。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker import (  # noqa: E402
    AuditLog,
    CoworkerProfile,
    DraftQueue,
    FeishuAdapter,
    InvalidTransition,
    MemoryStore,
    Onboarding,
    PermissionPolicy,
)
from open_ai_coworker.cli import main as cli_main  # noqa: E402


def make_profile(**overrides) -> CoworkerProfile:
    kwargs = dict(
        name="小同",
        department="产品部",
        supervisor="王经理",
        collaborators=["李小明"],
        scopes=["read:group", "draft:reply"],
        group_allowlist=["g1", "g-secret"],
        sensitive_groups=["g-secret"],
    )
    kwargs.update(overrides)
    return CoworkerProfile(**kwargs)


class ProfileTest(unittest.TestCase):
    def test_valid_profile_roundtrip(self):
        profile = make_profile()
        self.assertEqual(CoworkerProfile.from_dict(profile.to_dict()), profile)

    def test_empty_name_rejected(self):
        with self.assertRaises(ValueError):
            make_profile(name="  ")

    def test_sensitive_group_must_be_allowlisted(self):
        with self.assertRaises(ValueError):
            make_profile(sensitive_groups=["g-outside"])


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = AuditLog(Path(self.tmp.name) / "audit.jsonl")
        self.flow = Onboarding(make_profile(), audit=self.audit)

    def tearDown(self):
        self.tmp.cleanup()

    def test_happy_path_two_approvals(self):
        self.assertEqual(self.flow.submit("admin"), "pending_supervisor")
        self.assertEqual(self.flow.approve_supervisor("王经理"), "pending_department")
        self.assertEqual(self.flow.approve_department("部门负责人"), "active")
        self.assertTrue(self.flow.is_active)
        actions = [e["action"] for e in self.audit.all()]
        self.assertEqual(
            actions,
            ["onboard.submit", "onboard.approve_supervisor", "onboard.approve_department"],
        )

    def test_illegal_transition_raises(self):
        with self.assertRaises(InvalidTransition):
            self.flow.approve_department("部门负责人")  # draft 不能跳过两道审批
        with self.assertRaises(InvalidTransition):
            self.flow.suspend("admin")  # draft 不能停用

    def test_supervisor_approval_only_by_supervisor(self):
        self.flow.submit("admin")
        with self.assertRaises(InvalidTransition):
            self.flow.approve_supervisor("李小明")

    def test_suspend_and_reinstate_requires_reonboarding(self):
        self.flow.submit("admin")
        self.flow.approve_supervisor("王经理")
        self.flow.approve_department("部门负责人")
        self.assertEqual(self.flow.suspend("admin"), "suspended")
        self.assertEqual(self.flow.reinstate("admin"), "draft")


class PermissionsTest(unittest.TestCase):
    def setUp(self):
        self.policy = PermissionPolicy(make_profile())

    def test_group_allowlist(self):
        self.assertTrue(self.policy.can_read_group("g1").allowed)
        self.assertFalse(self.policy.can_read_group("g-other").allowed)

    def test_sensitive_group_memory_isolated(self):
        self.assertFalse(self.policy.can_use_memory_across_groups("g-secret", "g1").allowed)
        self.assertFalse(self.policy.can_use_memory_across_groups("g1", "g-secret").allowed)
        self.assertTrue(self.policy.can_use_memory_across_groups("g-secret", "g-secret").allowed)
        self.assertTrue(self.policy.can_use_memory_across_groups(None, "g2").allowed)
        # 提问人不一定在来源群里，普通群的记忆也不跨群；上级批准过的做法可以
        self.assertFalse(self.policy.can_use_memory_across_groups("g1", "g2").allowed)
        self.assertTrue(self.policy.can_share_across_groups("g1", "g2").allowed)

    def test_write_requires_approval_by_default(self):
        decision = self.policy.check_write("send_message", scope="draft:reply")
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.requires_approval)

    def test_write_auto_scope_skips_approval(self):
        policy = PermissionPolicy(make_profile(scopes=["draft:reply", "write:auto"]))
        self.assertFalse(policy.check_write("send_message").requires_approval)

    def test_undeclared_scope_denied(self):
        self.assertFalse(self.policy.check_write("delete", scope="admin:all").allowed)


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(Path(self.tmp.name) / "memory.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_and_list_by_kind(self):
        self.store.add("rule", "周报周五 17 点前交", source="王经理纠正")
        self.store.add("fact", "上线窗口是周二", source="群公告")
        self.assertEqual(len(self.store.list()), 2)
        self.assertEqual(len(self.store.list(kind="rule")), 1)

    def test_correct_supersedes_without_deleting(self):
        old = self.store.add("rule", "周报周五交", source="王经理")
        new = self.store.correct(old["id"], "周报周四 17 点前交", source="王经理纠正")
        self.assertEqual(new["version"], 2)
        active = self.store.list(kind="rule")
        self.assertEqual([e["id"] for e in active], [new["id"]])
        everything = self.store.list(kind="rule", include_superseded=True)
        self.assertEqual(len(everything), 2)
        superseded = [e for e in everything if e["id"] == old["id"]][0]
        self.assertEqual(superseded["status"], "superseded")
        self.assertEqual(superseded["superseded_by"], new["id"])

    def test_invalid_kind_and_double_supersede_rejected(self):
        with self.assertRaises(ValueError):
            self.store.add("opinion", "x", source="y")
        old = self.store.add("fact", "a", source="s")
        self.store.correct(old["id"], "b", source="s")
        with self.assertRaises(ValueError):
            self.store.correct(old["id"], "c", source="s")


class DraftsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = AuditLog(Path(self.tmp.name) / "audit.jsonl")
        self.queue = DraftQueue(Path(self.tmp.name) / "drafts.json", audit=self.audit)

    def tearDown(self):
        self.tmp.cleanup()

    def test_approve_marks_sendable(self):
        draft = self.queue.add("收到，明天给结论", group_id="g1", created_by="小同")
        self.assertEqual(draft["status"], "pending")
        approved = self.queue.approve(draft["id"], actor="王经理")
        self.assertEqual(approved["status"], "sendable")
        self.assertEqual(approved["decided_by"], "王经理")

    def test_reject_and_no_double_decision(self):
        draft = self.queue.add("草稿", group_id="g1", created_by="小同")
        self.queue.reject(draft["id"], actor="王经理")
        with self.assertRaises(ValueError):
            self.queue.approve(draft["id"], actor="王经理")

    def test_feishu_adapter_requires_env_config(self):
        # 飞书已真接入（见 tests/test_feishu.py）；无凭据时明确报错
        from open_ai_coworker import FeishuConfigError

        with self.assertRaises(FeishuConfigError):
            FeishuAdapter.from_env({})


class AuditTest(unittest.TestCase):
    def test_append_only_and_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = AuditLog(Path(tmp) / "audit.jsonl")
            log.append("admin", "coworker.init", "小同")
            log.append("王经理", "draft.approve", "d1")
            entries = log.tail(1)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["action"], "draft.approve")
            self.assertEqual(len(log.all()), 2)


class CliSmokeTest(unittest.TestCase):
    def test_full_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = ["--data-dir", tmp]
            self.assertEqual(cli_main(base + [
                "init", "--name", "小同", "--department", "产品部",
                "--supervisor", "王经理", "--groups", "g1,g-secret",
                "--sensitive-groups", "g-secret",
            ]), 0)
            self.assertEqual(cli_main(base + ["onboard", "submit", "--actor", "admin"]), 0)
            self.assertEqual(cli_main(base + ["onboard", "approve-supervisor", "--actor", "王经理"]), 0)
            self.assertEqual(cli_main(base + ["onboard", "approve-department", "--actor", "部门负责人"]), 0)
            self.assertEqual(cli_main(base + [
                "memory", "add", "--kind", "rule",
                "--content", "周报周四交", "--source", "王经理纠正",
            ]), 0)
            self.assertEqual(cli_main(base + [
                "draft", "add", "--group", "g1",
                "--content", "收到", "--by", "小同",
            ]), 0)
            drafts = DraftQueue(Path(tmp) / "drafts.json").list()
            self.assertEqual(cli_main(base + ["draft", "approve", drafts[0]["id"], "--by", "王经理"]), 0)
            self.assertEqual(cli_main(base + ["audit", "tail", "-n", "5"]), 0)


if __name__ == "__main__":
    unittest.main()
