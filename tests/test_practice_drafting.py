"""起草时使用做法：选用、点名、外发边界、草稿标注和统计。用本地假服务。"""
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

from open_ai_coworker import InboundMessage, ModelClient  # noqa: E402
from open_ai_coworker.approvals import _draft_lines  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from open_ai_coworker.drafting import generate_reply, split_practice  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from test_drafting import MODEL  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

NAME, STEPS = "客诉回复", "1. 先复述问题\n2. 请对方补充订单号"


class SplitTest(unittest.TestCase):
    def test_first_line(self):
        for text, expected in {
            "参考做法：客诉回复\n您好": ("客诉回复", "您好"),
            "参考做法:「客诉回复」\n\n您好\n再见": ("客诉回复", "您好\n再见"),
            "**参考做法：客诉回复**\n您好": ("客诉回复", "您好"),
            "参考做法：无\n您好": ("", "您好"),
            "参考做法：没听过的\n您好": (None, "您好"),
            "参考做法：\n您好": (None, "您好"),
            "您好": (None, "您好"),
            "您好\n参考做法：客诉回复": (None, "您好\n参考做法：客诉回复"),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(split_practice(text, [NAME]), expected)

    def test_nothing_but_the_line(self):
        with self.assertRaises(ModelError):
            split_practice("参考做法：客诉回复", [NAME])


class DraftingTest(TempDirCase, FakeServerCase):
    def setUp(self):
        super().setUp()
        self.url, self.calls = self.serve(reply("参考做法：客诉回复\n您好"))
        patcher = mock.patch.dict(os.environ, {
            "COWORKER_MODEL_BASE_URL": self.url, "COWORKER_MODEL_API_KEY": "fake-key"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.setup_groups("--model-groups", "g1,g2")
        self.count = 0

    def setup_groups(self, *args):
        self.init("--force", *MODEL, *args)
        self.store = Store(str(self.dir))

    def teach(self, name=NAME, group="g1", steps=STEPS):
        self.count += 1
        profile = self.store.load_onboarding().profile
        item = self.store.practices.add(
            InboundMessage("feishu", group, "ou_a", "", f"om_{self.count}"),
            name, f"{name}的场景", steps, profile)
        return self.store.practices.decide(item["id"], True, "王经理", profile)

    def generate(self, question="客户投诉怎么回？", group="g1", url="", **kwargs):
        result = generate_reply(
            self.store.load_onboarding, group, question, ModelClient(url or self.url, "m"),
            Inbox(self.dir / "inbox.jsonl"), self.store.memory,
            UsageLog(self.dir / "usage.jsonl"), requirements=self.store.requirements,
            practices=self.store.practices, **kwargs)
        return result, json.loads(self.calls[-1][2])["messages"] if self.calls else []

    def test_chosen_by_model(self):
        item = self.teach()
        self.teach("进度同步")
        result, messages = self.generate()
        self.assertEqual(result.completion.text, "您好")
        self.assertEqual((result.practice_ids, result.practice_note),
                         ([item["id"]], "客诉回复（第 1 版，模型自选）"))
        system = messages[0]["content"]
        for part in (NAME, "进度同步的场景", "先复述问题", "参考做法："):
            self.assertIn(part, system)
        self.assertEqual(json.loads(system.rpartition("\n")[2]), [])  # 末行仍是团队记忆

    def test_none_and_unreported(self):
        self.teach()
        for text, note in (("参考做法：无\n您好", "无"), ("您好", "未说明"),
                           ("参考做法：瞎写的\n您好", "未说明")):
            with self.subTest(text=text):
                url, _ = self.serve(reply(text))
                result, _ = self.generate(url=url)
                self.assertEqual((result.completion.text, result.practice_ids, result.practice_note),
                                 ("您好", [], note))

    def test_named(self):
        item = self.teach()
        self.teach("进度同步")
        url, calls = self.serve(reply("您好"))
        for scheduled in (False, True):
            result, _ = self.generate("按「客诉回复」写一条", url=url, scheduled=scheduled)
            system = json.loads(calls[-1][2])["messages"][0]["content"]
            self.assertNotIn("进度同步", system)  # 只发点名的
            self.assertIn("先复述问题", system)
            self.assertEqual((result.practice_ids, result.practice_note),
                             ([item["id"]], "客诉回复（第 1 版，点名）"))

    def test_nothing_available_changes_nothing(self):
        url, calls = self.serve(reply("参考做法：客诉回复\n您好"))
        result, _ = self.generate(url=url)
        self.assertEqual((result.completion.text, result.practice_note),
                         ("参考做法：客诉回复\n您好", ""))
        self.assertNotIn("做法", json.loads(calls[-1][2])["messages"][0]["content"])

    def test_boundaries(self):
        """外部群、敏感群和来源群未获准外发的，都不发。"""
        self.teach()
        self.setup_groups("--model-groups", "g1,g2", "--external-groups", "g2")
        self.assertNotIn("先复述问题", json.dumps(self.generate(group="g2")[1], ensure_ascii=False))
        self.setup_groups("--model-groups", "g2")
        result, messages = self.generate("按「客诉回复」写", group="g2")
        self.assertNotIn("先复述问题", json.dumps(messages, ensure_ascii=False))
        self.assertEqual(result.practice_note, "")

    def test_priority_stated(self):
        self.teach()
        self.store.requirements.set("先说结论", "王经理")
        system = self.generate(scheduled=True)[1][0]["content"]
        self.assertIn("以任务要求和工作要求为准", system)
        self.assertLess(system.index("先说结论"), system.index("先复述问题"))

    def test_changed_before_send(self):
        self.teach()
        original = ModelClient.complete

        def complete(client, messages, before_send):
            self.store.practices.remove(NAME, "admin")
            return original(client, messages, before_send)

        with mock.patch.object(ModelClient, "complete", complete), \
                self.assertRaisesRegex(ValueError, "做法已变化"):
            self.generate()
        self.assertEqual(self.calls, [])

    def test_empty_body_counts_as_error(self):
        self.teach()
        url, _ = self.serve(reply("参考做法：客诉回复"))
        with self.assertRaises(ModelError):
            self.generate(url=url)
        self.assertIn('"error"', (self.dir / "usage.jsonl").read_text(encoding="utf-8"))

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli(*args), 0)
        return out.getvalue()

    def test_try_shows_practice(self):
        self.teach()
        out = self.run_cli("model", "try", "--group", "g1", "--content", "客户投诉怎么回？")
        self.assertIn("1 套做法", out)
        self.assertIn("参考做法：客诉回复（第 1 版，模型自选）", out)

    def test_draft_card_and_counts(self):
        item = self.teach()
        for number, status in enumerate(("approve", "reject", "")):
            draft = self.store.drafts.add(
                f"回复{number}", "g1", "小同", reply_to=f"om_q{number}", question="怎么回",
                practice_ids=[item["id"]], practice_note="客诉回复（第 1 版，点名）")
            if status:
                getattr(self.store.drafts, status)(draft["id"], "王经理")
        self.assertIn("参考做法：客诉回复（第 1 版，点名）", _draft_lines(draft))
        self.assertIn("参考 3 次（批准 1、拒绝 1、待审批 1）", self.run_cli("practice", "list"))
        old = {k: v for k, v in draft.items() if not k.startswith("practice")}  # 升级前的草稿
        self.assertNotIn("参考做法", "\n".join(_draft_lines(old)))


if __name__ == "__main__":
    unittest.main()
