"""指定的群互通记忆：默认隔离、只在同组内、收回后旧草稿作废。模型为本地模拟。"""
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import CoworkerProfile, Inbox, PermissionPolicy  # noqa: E402
from open_ai_coworker.approvals import _draft_digest, _draft_lines, _profile_lines, _proposal_lines  # noqa: E402
from open_ai_coworker.cli import Store, _auto_drafter  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_draft  # noqa: E402
from test_drafting import MODEL  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

GROUPS = ["g1", "g2", "g3", "g-secret", "g-out"]


def profile(*circles, **kwargs):
    base = {"group_allowlist": GROUPS, "sensitive_groups": ["g-secret"], "external_groups": ["g-out"],
            "model_host": "model.example.com", "model_name": "m", "model_groups": GROUPS,
            "allow_sensitive_model": True, "scopes": ["draft:reply"], "memory_circles": list(circles)}
    return CoworkerProfile("小同", "产品部", "王经理", **{**base, **kwargs})


class RuleTest(unittest.TestCase):
    def allowed(self, item, source, target):
        return PermissionPolicy(item).can_use_memory_across_groups(source, target).allowed

    def test_only_inside_a_circle(self):
        item = profile(["g1", "g2"], ["g2", "g3"])
        for source, target, expected in (
            ("g1", "g2", True), ("g2", "g1", True), ("g3", "g2", True),
            ("g1", "g3", False), ("g3", "g1", False),  # 不经 g2 传递
            ("g-secret", "g1", False), ("g1", "g-secret", False), ("g-out", "g1", False), ("g1", "g-out", False),
        ):
            with self.subTest(source=source, target=target):
                self.assertEqual(self.allowed(item, source, target), expected)
        self.assertFalse(self.allowed(profile(), "g1", "g2"))

    def test_isolation_wins_over_circle(self):
        """档案校验之外再挡一道：标记后来才加上的，也不互通。"""
        item = profile(["g1", "g2"])
        for field, value in (("sensitive_groups", ["g1"]), ("external_groups", ["g1"]), ("group_allowlist", ["g2"])):
            with self.subTest(field=field), mock.patch.object(item, field, value):
                self.assertFalse(self.allowed(item, "g1", "g2"))
        with mock.patch.object(item, "external_groups", ["g2"]):
            self.assertFalse(self.allowed(item, "g1", "g2"))

    def test_invalid(self):
        for circle in (["g1"], ["g1", "g1"], [], ["g1", "g9"], ["g1", "g-secret"], ["g1", "g-out"], "g1"):
            with self.subTest(circle=circle), self.assertRaises(ValueError):
                profile(circle)
        with self.assertRaisesRegex(ValueError, "先允许发给模型"):
            profile(["g1", "g2"], model_groups=["g1"])

    def test_round_trip(self):
        item = profile(["g1", "g2"], ["g2", "g1"])
        self.assertEqual(item.memory_circles, [["g1", "g2"]])
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(item.to_dict()))), item)
        self.assertNotIn("memory_circles", profile().to_dict())  # 旧的入职卡片不作废

    def test_cards(self):
        text = "\n".join(_profile_lines(profile(["g1", "g2"])))
        self.assertIn("互通记忆的一组群：g1、g2", text)
        self.assertIn("以前已经记下的", text)
        self.assertNotIn("互通", "\n".join(_profile_lines(profile())))
        proposal = {"group_id": "g1", "proposer": "李小明", "proposer_open_id": "ou_x",
                    "kind": "fact", "content": "内容"}
        self.assertIn("互通记忆的群 g2", _proposal_lines(proposal, profile(["g1", "g2"]))[5])
        self.assertIn("只在来源群使用", _proposal_lines({**proposal, "group_id": "g3"}, profile(["g1", "g2"]))[5])

    def test_draft_needs_current_circle(self):
        draft = {"group_id": "g2", "created_by": "小同", "content": "x"}
        shared = {**draft, "memory_groups": ["g1"]}
        for item, value, expected in (
            (profile(["g1", "g2"]), shared, True), (profile(), shared, False),
            (profile(["g2", "g3"]), shared, False), (profile(), draft, True),
        ):
            self.assertEqual(authorize_draft(Onboarding(item, status=ACTIVE), value).allowed, expected)
        self.assertIn("互通的群的记忆：g1", "\n".join(_draft_lines(shared)))
        self.assertNotEqual(_draft_digest(shared), _draft_digest(draft))


class FlowTest(TempDirCase, FakeServerCase):
    def setUp(self):
        super().setUp()
        url, self.calls = self.serve(reply("周四交"))
        patcher = mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init("--groups", "g1,g2,g3,g-secret", *MODEL, "--model-groups", "g1,g2,g3",
                  "--share-memory", "g1,g2")
        self.store = Store(str(self.dir))
        self.store.memory.add("rule", "周报周四交", "王经理", source_group="g1")
        self.store.memory.add("rule", "例会周二开", "王经理", source_group="g2")

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.cli(*args)
        return code, out.getvalue()

    def asked(self, group):
        """在这个群试问一次，返回发给模型的系统指令和命令输出。"""
        code, out = self.run_cli("model", "try", "--group", group, "--content", "周报哪天交？")
        self.assertEqual(code, 0, out)
        return json.loads(self.calls[-1][2])["messages"][0]["content"], out

    def test_reaches_model_only_in_circle(self):
        system, out = self.asked("g2")
        self.assertEqual(json.loads(system.rpartition("\n")[2]), [
            {"类型": mock.ANY, "内容": "周报周四交", "来源": "别的群"}, {"类型": mock.ANY, "内容": "例会周二开"}])
        self.assertIn("以本群的为准", system)
        self.assertNotIn("g1", system)
        self.assertIn("互通的群的记忆：g1", out)
        system, _ = self.asked("g3")
        self.assertNotIn("周报周四交", system)
        self.assertNotIn("别的群", system)

    def test_revoked_circle_blocks_old_draft(self):
        drafter = _auto_drafter(self.store, mock.Mock(), Inbox(self.dir / "inbox.jsonl"), mock.Mock(),
                                questions=True, schedule=False, only=[])
        job = {"group_id": "g2", "question": "周报哪天交？", "message_id": "om_1", "asked_at": 1767000000.0}
        text, extra = drafter._generate(job)
        self.assertEqual(extra["memory_groups"], ["g1"])
        draft = self.store.drafts.add(text, "g2", "小同", reply_to="om_1", question="周报哪天交？", **extra)
        code, out = self.run_cli("handover", "--share-memory", "")
        self.assertEqual(code, 0, out)
        self.assertIn("互通记忆的群：g1、g2 -> （无）", out)
        self.activate_again()
        code, out = self.run_cli("draft", "approve", draft["id"], "--by", "王经理")
        self.assertEqual(code, 1)
        self.assertIn("现在已不互通", out)
        self.assertNotIn("周报周四交", self.run_cli("memory", "list", "--group", "g2")[1])

    def activate_again(self):
        self.assertEqual(self.cli("onboard", "approve-supervisor", "--actor", "王经理"), 0)
        self.assertEqual(self.cli("onboard", "approve-department", "--actor", "部门负责人"), 0)

    def test_handover(self):
        for bad in ("g1", "g1,g-secret", "g1,g9", ","):
            code, out = self.run_cli("handover", "--share-memory", bad)
            self.assertEqual(code, 1, out)
        self.assertEqual(self.run_cli("handover", "--share-memory", "g1,g2")[0], 1)  # 没有变化
        code, out = self.run_cli("handover", "--share-memory", "g1,g2", "--share-memory", "g2,g3")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.store.load_onboarding().profile.memory_circles, [["g1", "g2"], ["g2", "g3"]])
        self.assertFalse(self.store.load_onboarding().is_active)  # 审批通过前不生效
        self.assertIn("memory_circles=g1,g2 -> g1,g2;g2,g3", self.store.audit.all()[-2]["detail"])
        self.activate_again()
        code, out = self.run_cli("handover", "--department", "市场部")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.store.load_onboarding().profile.memory_circles), 2)  # 改别的不影响


if __name__ == "__main__":
    unittest.main()
