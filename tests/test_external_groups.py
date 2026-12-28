"""外部群：只用本群记忆、起草与审批提醒、标记变更后旧草稿作废。"""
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

from open_ai_coworker import CoworkerProfile, InboundMessage, PermissionPolicy  # noqa: E402
from open_ai_coworker.approvals import _profile_lines, _proposal_lines  # noqa: E402
from open_ai_coworker.autodraft import AutoDrafter, JobQueue  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from test_approvals import ApprovalCase  # noqa: E402
from test_drafting import MODEL  # noqa: E402
from test_governance import FAKE_ENV, TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

GROUPS = ("--groups", "g1,g-secret,g-out,g-out2")
MARKED = (*GROUPS, "--external-groups", "g-out,g-out2")


def profile(**kwargs):
    base = {"group_allowlist": ["g1", "g-secret", "g-out", "g-out2"],
            "sensitive_groups": ["g-secret"], "external_groups": ["g-out", "g-out2"]}
    return CoworkerProfile("小同", "产品部", "王经理", **{**base, **kwargs})


class RuleTest(unittest.TestCase):
    def test_profile(self):
        item = profile()
        self.assertEqual(CoworkerProfile.from_dict(item.to_dict()), item)
        old = item.to_dict()
        del old["external_groups"]  # 旧档案没有这一项
        self.assertEqual(CoworkerProfile.from_dict(old).external_groups, [])
        with self.assertRaisesRegex(ValueError, "外部群必须先在白名单内"):
            profile(external_groups=["g9"])
        self.assertIn("其中有外部人员的群：g-out、g-out2", _profile_lines(item))

    def test_memory_flow(self):
        policy = PermissionPolicy(profile())
        for source, target, allowed in (
            ("g-out", "g-out", True),
            ("g1", "g-out", False), (None, "g-out", False),
            ("g-secret", "g-out", False), ("g-out2", "g-out", False),
            ("g-out", "g1", False), (None, "g1", True), ("g-out", "g-secret", False),
        ):
            with self.subTest(source=source, target=target):
                self.assertEqual(
                    policy.can_use_memory_across_groups(source, target).allowed, allowed)

    def test_sensitive_and_external(self):
        policy = PermissionPolicy(profile(sensitive_groups=["g-out"]))
        self.assertFalse(policy.can_use_memory_across_groups("g-out", "g1").allowed)
        self.assertFalse(policy.can_use_memory_across_groups("g1", "g-out").allowed)

    def test_proposal_card(self):
        proposal = {"group_id": "g-out", "proposer": "", "proposer_open_id": "ou_x",
                    "kind": "fact", "content": "内容"}
        self.assertIn("来自外部群", _proposal_lines(proposal, profile())[0])
        lines = _proposal_lines({**proposal, "group_id": "g1"}, profile())
        self.assertNotIn("外部群", "".join(lines))
        self.assertTrue(any("只在来源群使用" in line for line in lines))


class FlowTest(TempDirCase, FakeServerCase):
    def setUp(self):
        super().setUp()
        url, self.calls = self.serve(reply("好的"))
        env = {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key", **FAKE_ENV}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init(*MARKED, *MODEL, "--model-groups", "g1,g-out")
        self.store = Store(str(self.dir))

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli(*args)
        return code, out.getvalue(), err.getvalue()

    def run_try(self, group):
        return self.run_cli("model", "try", "--group", group, "--content", "最低几折？")

    def test_only_own_memories_reach_model(self):
        add = self.store.memory.add
        add("rule", "通用底价", "李小明")
        add("fact", "内部群事实", "李小明", source_group="g1")
        add("fact", "客户群约定", "李小明", source_group="g-out")
        code, _, _ = self.run_try(group="g-out")
        self.assertEqual(code, 0)
        system = json.loads(self.calls[-1][2])["messages"][0]["content"]
        self.assertEqual(
            [m["内容"] for m in json.loads(system.rpartition("\n")[2])], ["客户群约定"])
        self.assertIn("公司以外的人员", system)
        self.run_try(group="g1")
        system = json.loads(self.calls[-1][2])["messages"][0]["content"]
        for text in ("通用底价", "内部群事实"):
            self.assertIn(text, system)
        self.assertNotIn("客户群约定", system)
        self.assertNotIn("公司以外的人员", system)

    def test_old_version_of_general_memory_stays_hidden(self):
        """通用记忆改归外部群后，旧版本不能在外部群里看到。"""
        old = self.store.memory.add("fact", "内部底价八折", "李小明")
        new = self.store.memory.add("fact", "以报价单为准", "李小明",
                                    supersedes=old["id"], source_group="g-out")
        visible, withheld = self.store.memory.split_for_group(
            self.store.memory.history(new["id"]), "g-out", PermissionPolicy(profile()))
        self.assertEqual([e["content"] for e in visible], ["以报价单为准"])
        self.assertEqual(withheld, 1)

    def test_manual_draft_is_marked(self):
        code, out, _ = self.run_cli(
            "draft", "add", "--group", "g-out", "--content", "收到", "--by", "小同")
        self.assertEqual(code, 0)
        self.assertIn("有外部人员", out)
        draft = self.store.drafts.list()[0]
        self.assertTrue(draft["external"])
        self.assertEqual(self.run_cli("draft", "approve", draft["id"], "--by", "王经理")[0], 0)

    def test_draft_made_before_marking_is_refused(self):
        self.init("--force", *GROUPS)
        ids = []
        for text in ("待审批的", "已批准的"):
            self.run_cli("draft", "add", "--group", "g-out", "--content", text, "--by", "小同")
            ids.append(self.store.drafts.list()[-1]["id"])
        self.assertEqual(self.run_cli("draft", "approve", ids[1], "--by", "王经理")[0], 0)
        self.init("--force", *MARKED)
        code, _, err = self.run_cli("draft", "approve", ids[0], "--by", "王经理")
        self.assertEqual(code, 1)
        self.assertIn("请重新起草", err)
        with self.assertRaisesRegex(ValueError, "请重新起草"):
            self.store.approvals.create_draft(ids[0], "小同")
        code, _, err = self.run_cli("feishu", "send-draft", ids[1], "--by", "王经理")
        self.assertEqual(code, 1)
        self.assertIn("请重新起草", err)

    def test_warns_when_rebuild_drops_mark(self):
        args = ("init", "--force", "--name", "小同", "--department", "产品部",
                "--supervisor", "王经理")
        self.assertIn("g-out 原来标为外部群", self.run_cli(
            *args, *GROUPS, "--external-groups", "g-out2")[1])
        self.assertNotIn("原来标为外部群", self.run_cli(*args, "--groups", "g1")[1])

    def test_marked_while_generating(self):
        """生成期间才标为外部群：草稿不带标记，不能送审。"""
        self.init("--force", *GROUPS, *MODEL, "--model-groups", "g-out")
        queue = JobQueue(self.dir / "jobs.json")
        delivered = []

        def generate(job):
            self.init("--force", *MARKED, *MODEL, "--model-groups", "g-out")
            return "内部信息", {}

        def deliver(draft_id, actor):
            self.store.approvals.create_draft(draft_id, actor)
            delivered.append(draft_id)

        worker = AutoDrafter(queue, self.store.coworker, self.store.drafts, self.store.audit,
                             generate, deliver, lambda text: True)
        queue.add(InboundMessage("feishu", "g-out", "ou_x", "", "om_1"), "几折？")
        with contextlib.redirect_stderr(io.StringIO()):
            worker.process(queue.claim())
        self.assertEqual(delivered, [])
        self.assertIn("请重新起草", queue.list()[0]["reason"])


class CardTest(ApprovalCase):
    def test_warning_and_old_card(self):
        self.init("--force", *GROUPS)
        old = self.store.drafts.add("内部信息", "g-out", "小同")["id"]
        ticket = self.store.approvals.create_draft(old, "小同")
        self.assertNotIn("外部人员", "".join(ticket.lines))
        self.init("--force", *MARKED)
        outcome = self.store.approvals.decide(ticket.request["id"], "approve", "ou_wang")
        self.assertFalse(outcome.decided)
        self.assertIn("请重新起草", outcome.message)
        new = self.store.drafts.add("收到", "g-out", "小同", external=True)["id"]
        ticket = self.store.approvals.create_draft(new, "小同")
        self.assertIn("目标群有外部人员", ticket.lines[0])
        self.assertTrue(self.store.approvals.decide(
            ticket.request["id"], "approve", "ou_wang").approved)


if __name__ == "__main__":
    unittest.main()
