"""@ 标签处理与发送去重。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import send_draft  # noqa: E402
from open_ai_coworker.im import has_mentions, strip_mentions  # noqa: E402
from test_approvals import ApprovalCase  # noqa: E402
from test_feishu import FakeTransport, allow, make_adapter, token_resp  # noqa: E402

AT_ALL = '<at user_id="all">所有人</at> 开会'


class StripMentionsTest(unittest.TestCase):
    def test_tags_removed(self):
        for text, expected in {
            AT_ALL: "所有人 开会",
            "<AT user_id=all></AT>x": "x",
            "< at\nuser_id='all' >x< / at >": "x",
            "<at/>x": "x",
            '<a<at>t user_id="all">x</at>': "x",
            '<at <at user_id="all">>x': "x",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(strip_mentions(text), expected)

    def test_broken_tag_neutralised(self):
        result = strip_mentions('<at user_id="all"')
        self.assertFalse(has_mentions(result))
        self.assertIn("user_id", result)

    def test_other_text_unchanged(self):
        for text in ("a < b > c", "<attr>", "<at-x>", "<b>粗体</b>", "@所有人", "1 <atlas> 2"):
            self.assertEqual(strip_mentions(text), text)


class DraftMentionTest(ApprovalCase):
    def test_stripped_unless_allowed(self):
        self.assertEqual(self.cli("draft", "add", "--group", "g1", "--content", AT_ALL,
                                  "--by", "小同"), 0)
        draft = self.store.drafts.list()[-1]
        self.assertEqual((draft["content"], draft["allow_mentions"]), ("所有人 开会", False))
        self.assertEqual(self.cli("draft", "add", "--group", "g1", "--content", AT_ALL,
                                  "--by", "小同", "--allow-mentions"), 0)
        draft = self.store.drafts.list()[-1]
        self.assertEqual((draft["content"], draft["allow_mentions"]), (AT_ALL, True))
        lines = self.store.approvals.create_draft(draft["id"], "小同").lines
        self.assertIn("@所有人", lines[0])

    def test_only_a_tag_is_empty(self):
        with self.assertRaises(ValueError):
            self.store.drafts.add('<at user_id="all"></at>', "g1", "小同")

    def test_old_draft_with_tag_not_sent(self):
        draft_id = self.store.drafts.add("旧草稿", "g1", "小同")["id"]
        self.store.drafts.approve(draft_id, "王经理")
        path = self.dir / "drafts.json"
        drafts = json.loads(path.read_text(encoding="utf-8"))
        drafts[-1]["content"] = AT_ALL
        del drafts[-1]["allow_mentions"]
        path.write_text(json.dumps(drafts), encoding="utf-8")
        transport = FakeTransport([])
        with self.assertRaises(ValueError):
            send_draft(self.store.drafts, draft_id, make_adapter(transport), allow)
        self.assertEqual(transport.calls, [])

    def test_retry_reuses_dedup_key(self):
        ok = {"code": 0, "data": {}}
        transport = FakeTransport([token_resp(), {"code": 1, "msg": "x"}, ok, ok])
        adapter, keys = make_adapter(transport), []
        for content in ("第一条", "第二条"):
            draft_id = self.store.drafts.add(content, "g1", "小同")["id"]
            self.store.drafts.approve(draft_id, "王经理")
            try:
                send_draft(self.store.drafts, draft_id, adapter, allow)
            except RuntimeError:
                send_draft(self.store.drafts, draft_id, adapter, allow)
        keys = [call[3]["uuid"] for call in transport.calls[1:]]
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])
        self.assertTrue(all(len(key) <= 50 for key in keys))


if __name__ == "__main__":
    unittest.main()
