"""可复用的做法：识别固定格式、上级审批、版本、按群隔离、停用。飞书为本地模拟。"""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import InboundMessage  # noqa: E402
from open_ai_coworker.approvals import APPROVE  # noqa: E402
from open_ai_coworker.practices import (  # noqa: E402
    MAX_PENDING_PER_DAY,
    MAX_PER_GROUP,
    TEMPLATE,
    parse_practice,
)
from test_approvals import ApprovalCase  # noqa: E402
from test_proposals import TeachCase  # noqa: E402

NAME, WHEN, STEPS = "客诉回复", "有人转来客户投诉，问怎么回", "1. 先复述问题\n2. 没有订单号就请对方补充"
TEXT = f"记住做法：{NAME}\n什么时候用：{WHEN}\n步骤：\n{STEPS}"


class ParseTest(unittest.TestCase):
    def test_format(self):
        for text in (TEXT, "请" + TEXT, TEXT.replace("：", ":"), TEXT.replace("\n", "\n\n"),
                     TEXT.replace("记住做法", "帮我记住一下做法")):
            with self.subTest(text=text):
                name, when, steps = parse_practice(text)
                self.assertEqual((name, when), (NAME, WHEN))
                self.assertEqual(steps.replace("\n\n", "\n"), STEPS)

    def test_other_text_left_alone(self):
        for text in ("记住方法：先看日志", "记住周五发布", "做法：x", "记住做法了吗", "你记住了吗"):
            self.assertIsNone(parse_practice(text))

    def test_incomplete_gets_template(self):
        for text in ("记住做法：", f"记住做法：{NAME}", f"记住做法：{NAME}\n步骤：{STEPS}",
                     f"记住做法：{NAME}\n什么时候用：{WHEN}", f"记住做法：\n什么时候用：{WHEN}\n步骤：x",
                     f"记住做法：{NAME}\n什么时候用：\n步骤：x", f"记住做法：{NAME}\n什么时候用：x\n步骤： "):
            with self.subTest(text=text), self.assertRaises(ValueError) as ctx:
                parse_practice(text)
            self.assertIn(TEMPLATE, str(ctx.exception))
        self.assertEqual(len(parse_practice(TEMPLATE)), 3)  # 模板照抄能通过


class PracticeCase(ApprovalCase):
    """g1、g2 是普通群，g-secret 是敏感群。"""

    def setUp(self):
        super().setUp()
        self.practices = self.store.practices
        self.count = 0

    def profile(self):
        return self.store.load_onboarding().profile

    def teach(self, group="g1", name=NAME, when=WHEN, steps=STEPS):
        self.count += 1
        message = InboundMessage("feishu", group, "ou_a", "", f"om_{self.count}")
        return self.practices.add(message, name, when, steps, self.profile(), "周小明")

    def approve(self, item):
        return self.practices.decide(item["id"], True, "王经理", self.profile())

    def usable(self, group):
        return [(p["name"], p["version"]) for p in self.practices.for_group(group, self.profile())]


class StoreTest(PracticeCase):
    def test_only_approved_and_kept_by_version(self):
        first = self.teach()
        self.assertEqual(self.usable("g1"), [])
        self.approve(first)
        second = self.teach(steps="新步骤")
        self.assertEqual(self.usable("g1"), [(NAME, 1)])  # 待审批时旧版继续有效
        self.approve(second)
        self.assertEqual(self.usable("g1"), [(NAME, 2)])
        self.assertEqual([p["status"] for p in self.practices.list()], ["superseded", "active"])
        rejected = self.practices.decide(self.teach()["id"], False, "王经理", self.profile())
        self.assertEqual((rejected["status"], rejected["version"]), ("rejected", None))
        with self.assertRaisesRegex(ValueError, "不能再次裁决"):
            self.approve(first)

    def test_repeated_push_saved_once(self):
        message = InboundMessage("feishu", "g1", "ou_a", "", "om_same")
        items = [self.practices.add(message, NAME, WHEN, STEPS, self.profile()) for _ in range(2)]
        self.assertEqual(items[0], items[1])
        self.assertEqual(len(self.practices.list()), 1)

    def test_isolation(self):
        self.approve(self.teach("g1"))
        self.approve(self.teach("g-secret", name="保密流程"))
        self.assertEqual(self.usable("g2"), [(NAME, 1)])
        self.assertEqual(self.usable("g-secret"), [("保密流程", 1)])  # 敏感群只用自己的
        self.assertEqual(self.usable("g-unknown"), [])

    def test_external_groups_neither_teach_nor_use(self):
        self.approve(self.teach("g1"))
        self.init("--force", "--external-groups", "g2")
        self.assertEqual(self.usable("g2"), [])
        with self.assertRaisesRegex(ValueError, "外部人员"):
            self.teach("g2")
        pending = self.teach("g1", name="另一套")
        self.init("--force", "--external-groups", "g1")  # 送审后、已批准后才标为外部群
        with self.assertRaisesRegex(ValueError, "外部人员"):
            self.approve(pending)
        self.assertEqual(self.usable("g1") + self.usable("g2"), [])

    def test_same_name(self):
        self.approve(self.teach("g1"))
        with self.assertRaisesRegex(ValueError, "换个名称"):
            self.teach("g2")
        self.approve(self.teach("g-secret", steps="保密步骤"))
        secret = self.practices.for_group("g-secret", self.profile())
        self.assertEqual([p["steps"] for p in secret], ["保密步骤"])
        self.approve(self.teach("g-secret", name="保密流程"))
        self.approve(self.teach("g2", name="保密流程"))  # 不透露敏感群里有同名的
        self.assertEqual([p["group_id"] for p in self.practices.for_group("g1", self.profile())],
                         ["g1", "g2"])

    def test_same_name_checked_again_on_approval(self):
        first, second = self.teach("g1"), self.teach("g2")
        self.approve(first)
        with self.assertRaisesRegex(ValueError, "换个名称"):
            self.approve(second)

    def test_external_group_does_not_hold_name(self):
        self.approve(self.teach("g1"))
        self.init("--force", "--external-groups", "g1")
        self.approve(self.teach("g2"))
        self.assertEqual(self.usable("g2"), [(NAME, 1)])

    def test_limit_per_group(self):
        for number in range(MAX_PER_GROUP):  # 两个普通群合计
            self.approve(self.teach("g1" if number % 2 else "g2", name=f"做法{number}"))
        self.approve(self.teach("g-secret", name="保密流程"))  # 敏感群单独计数
        extra = self.teach(name="多一套")
        with self.assertRaisesRegex(ValueError, "先停用"):
            self.approve(extra)
        self.approve(self.teach("g2", name="做法0", steps="更新不占名额"))
        self.practices.remove("做法1", "admin")
        self.approve(extra)
        self.assertEqual(len(self.usable("g1")), MAX_PER_GROUP)

    def test_own_version_wins_after_group_no_longer_sensitive(self):
        self.approve(self.teach("g1"))
        self.approve(self.teach("g-secret", steps="保密步骤"))
        self.init("--force", "--sensitive-groups", "")
        for group, steps in (("g1", STEPS), ("g-secret", "保密步骤")):
            self.assertEqual([p["steps"] for p in self.practices.for_group(group, self.profile())],
                             [steps])

    def test_remove_and_teach_again(self):
        self.approve(self.teach())
        self.practices.remove(NAME, "admin")
        self.assertEqual(self.usable("g1"), [])
        with self.assertRaises(KeyError):
            self.practices.remove(NAME, "admin")
        self.approve(self.teach())
        self.assertEqual(self.usable("g1"), [(NAME, 2)])

    def test_remove_needs_group_when_ambiguous(self):
        self.approve(self.teach("g1"))
        self.approve(self.teach("g-secret"))
        with self.assertRaisesRegex(ValueError, "--group"):
            self.practices.remove(NAME, "admin")
        self.practices.remove(NAME, "admin", "g-secret")
        self.assertEqual([p["group_id"] for p in self.practices.list("active")], ["g1"])

    def test_validation(self):
        for change in ({"name": "长" * 21}, {"when": "长" * 81}, {"steps": "长" * 601},
                       {"name": "「x」"}, {"name": "a\nb"}, {"name": '<at user_id="all"></at>'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.teach(**change)
        cleaned = self.teach(steps='<at user_id="all">所有人</at>看')
        self.assertEqual(cleaned["steps"], "所有人看")

    def test_pending_limit(self):
        for number in range(MAX_PENDING_PER_DAY):
            self.teach(name=f"做法{number}")
        with self.assertRaisesRegex(ValueError, "太多"):
            self.teach()

    def test_audit_without_content(self):
        self.approve(self.teach())
        self.practices.remove(NAME, "admin")
        actions = [e["action"] for e in self.store.audit.all() if e["action"].startswith("practice")]
        self.assertEqual(actions, ["practice.propose", "practice.approve", "practice.remove"])
        self.assertNotIn("复述", self.store.audit.path.read_text(encoding="utf-8"))


class ApprovalTest(PracticeCase):
    def test_card_content(self):
        ticket = self.store.approvals.create_practice(self.teach()["id"], "周小明")
        text = "\n".join(ticket.lines)
        for part in (NAME, WHEN, STEPS, "周小明", "g1", "其他非敏感的内部群也可使用"):
            self.assertIn(part, text)
        self.assertEqual(([p["name"] for p in ticket.approvers], ticket.person_open_id),
                         (["王经理"], "ou_a"))
        self.assertIn("只在该群使用", "\n".join(
            self.store.approvals.create_practice(self.teach("g-secret")["id"], "x").lines))

    def test_card_discloses_model(self):
        self.init("--force", "--model-groups", "g1", "--model-host", "model.example",
                  "--model-name", "m")
        lines = self.store.approvals.create_practice(self.teach()["id"], "x").lines
        self.assertIn("model.example", lines[-1])
        lines = self.store.approvals.create_practice(self.teach("g2", name="另一套")["id"], "x").lines
        self.assertIn("起草时不会使用", lines[-1])

    def test_update_shows_old_and_new(self):
        self.approve(self.teach())
        ticket = self.store.approvals.create_practice(self.teach(steps="新步骤")["id"], "周小明")
        text = "\n".join(ticket.lines)
        self.assertIn("新步骤", text)
        self.assertIn(STEPS, text)
        self.assertIn("第 1 版", text)

    def test_stale_card_after_current_changed(self):
        self.approve(self.teach())
        ticket = self.store.approvals.create_practice(self.teach(steps="甲")["id"], "x")
        self.approve(self.teach(steps="乙"))
        outcome = self.store.approvals.decide(ticket.request["id"], APPROVE, "ou_wang")
        self.assertFalse(outcome.decided)
        self.assertIn("作废", outcome.message)
        self.assertEqual([p["steps"] for p in self.practices.list("active")], ["乙"])

    def test_current_removed_while_approving(self):
        """核对卡片之后、写入之前旧版被停用：不能照旧批准。"""
        self.approve(self.teach())
        ticket = self.store.approvals.create_practice(self.teach(steps="新步骤")["id"], "x")
        decide = self.practices.decide

        def removed_first(*args, **kwargs):
            self.practices.remove(NAME, "admin")
            return decide(*args, **kwargs)

        with mock.patch.object(self.practices, "decide", removed_first):
            outcome = self.store.approvals.decide(ticket.request["id"], APPROVE, "ou_wang")
        self.assertFalse(outcome.decided)
        self.assertIn("作废", outcome.message)
        self.assertEqual(self.usable("g1"), [])

    def test_only_supervisor(self):
        ticket = self.store.approvals.create_practice(self.teach()["id"], "x")
        self.assertFalse(self.store.approvals.decide(ticket.request["id"], APPROVE, "ou_li").decided)
        self.assertTrue(self.store.approvals.decide(ticket.request["id"], APPROVE, "ou_wang").decided)
        self.assertEqual(self.usable("g1"), [(NAME, 1)])


class EndToEndTest(TeachCase):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli(*args)
        return code, out.getvalue() + err.getvalue()

    def test_teach_approve_list_and_remove(self):
        event = self.event("@_user_1 " + TEXT)
        with self.running_server("--teach") as post:
            post("", payload=event)
            self.wait_sent(2)
            post("", payload=event)  # 平台重复推送，不再发卡片
            [(to, text)] = self.texts()
            self.assertEqual((to, len(self.sent)), ("ou_a", 2))
            self.assertIn(f"做法「{NAME}」", text)
            self.sent.pop()
            approve, _ = self.pop_card()
            post("", payload=self.click(approve))
            self.assertIn("已启用", json.dumps(post.body, ensure_ascii=False))
            self.wait_sent(1)
        self.assertIn("已获批准", self.texts()[0][1])
        self.assertEqual(self.store.memory.list(), [])  # 不进团队记忆
        self.assertIn(NAME, self.run_cli("practice", "list")[1])
        self.assertIn(STEPS, self.run_cli("practice", "show", NAME)[1])
        self.assertEqual(self.run_cli("practice", "remove", NAME)[0], 0)
        self.assertIn("没有", self.run_cli("practice", "list")[1])
        self.assertIn("removed", self.run_cli("practice", "history", NAME)[1])
        self.assertEqual(self.run_cli("practice", "remove", NAME)[0], 1)

    def test_bad_format_gets_template(self):
        with self.running_server("--teach") as post:
            post("", payload=self.event("@_user_1 记住做法：客诉回复"))
            self.wait_sent(1)
        self.assertTrue(self.texts()[0][1].endswith(TEMPLATE))
        self.assertEqual((self.store.practices.list(), self.store.proposals.list()), ([], []))

    def test_resend(self):
        with self.running_server("--teach") as post:
            post("", payload=self.event("@_user_1 " + TEXT))
            self.wait_sent(2)
        [item] = self.store.practices.list("pending")
        self.sent.clear()
        self.assertEqual(self.run_cli("practice", "request-approval", item["id"])[0], 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.run_cli("handover", "--resend")[0], 0)
        self.assertEqual(len(self.sent), 2)


if __name__ == "__main__":
    unittest.main()
