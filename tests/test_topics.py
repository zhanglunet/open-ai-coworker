"""要先确认的话题：登记、判断、送确认人、批准后才发、判断不成不放行。飞书与模型均为本地模拟，不评价模型判断得准不准。"""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import try_topics  # noqa: E402
from open_ai_coworker import feishu  # noqa: E402
from open_ai_coworker.abilities import abilities  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.autodraft import WAITING_NOTE  # noqa: E402
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_auto_reply, authorize_private_auto  # noqa: E402
from open_ai_coworker.private_chat import CONFIRM_NOTE  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.screening import find_hits, judge  # noqa: E402
from open_ai_coworker.topics import (  # noqa: E402
    MAX_TOPICS, Topic, confirmation_lines, confirmers, edit_topics, keyword_hits, needs_confirmation, rules_digest,
)
from open_ai_coworker.usage import TOPIC, RateLimited, UsageLog  # noqa: E402
from test_autodraft import EndToEndTest as AutoDraftEndToEnd  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

DATA = Topic.create("经营数据", "收入、利润和预算", "李小明", ["营业额"])
WHALE = Topic.create("蓝鲸项目", "还没公布的新产品", "王经理")
CHAT = "oc_p2p"


def profile(**kwargs):
    return CoworkerProfile(**{
        "name": "小同", "department": "产品部", "supervisor": "王经理", "scopes": ["read:group", "draft:reply"],
        "group_allowlist": ["g1"], "model_host": "m.example.com", "model_name": "m", "model_groups": ["g1"],
        "auto_reply_groups": ["g1"], "private_chat_users": ["李小明"], "confirm_topics": [DATA, WHALE], **kwargs})


def check(*names, problem="", topics=(DATA, WHALE)):
    return {"rules": rules_digest(list(topics)), "hits": [{"topic": n, "why": "模型判断涉及"} for n in names],
            "asker": "李小明", "asker_open_id": "ou_li", **({"problem": problem} if problem else {})}


def verdicts(*items):
    return json.dumps({"结果": [{"编号": n, "结论": v, "理由": "问了营收"} for n, v in enumerate(items, 1)]},
                      ensure_ascii=False)


class TopicTest(unittest.TestCase):
    def test_profile(self):
        self.assertEqual(CoworkerProfile.from_dict(profile().to_dict()), profile())
        self.assertNotIn("confirm_topics", profile(confirm_topics=[]).to_dict())  # 不用的，旧卡片不作废
        for bad in ([DATA, DATA], [Topic.create("a", "b", "小同")],
                    [Topic.create(str(n), "b", "王经理") for n in range(MAX_TOPICS + 1)]):
            with self.assertRaises(ValueError):
                profile(confirm_topics=bad)
        with self.assertRaises(ValueError):
            CoworkerProfile("小同", "产品部", "王经理", confirm_topics=[DATA])
        for args in (("", "b", "c"), ("a", " ", "c"), ("a", "b", ""), ("「a」", "b", "c"), ("a", "b", "c", ["钱"])):
            with self.assertRaises(ValueError):
                Topic.create(*args)

    def test_card_states_the_limits(self):
        card = "\n".join(_profile_lines(profile()))
        for text in ("「经营数据」包括：收入、利润和预算；确认人：李小明；出现这些词就要确认：营业额", "会有漏的"):
            self.assertIn(text, card)
        self.assertNotIn("确认人", "\n".join(_profile_lines(profile(confirm_topics=[]))))

    def test_edit(self):
        found = edit_topics([DATA, WHALE], ["蓝鲸项目"], [Topic.create("经营数据", "只有收入", "王经理")],
                            [("经营数据", ["GMV"])])
        self.assertEqual(found, [Topic.create("经营数据", "只有收入", "王经理", ["GMV"])])
        for remove, words in ((["没有"], []), ([], [("没有", ["GMV"])])):
            with self.assertRaises(ValueError):
                edit_topics([DATA], remove, [], words)

    def test_keywords_ignore_width_case_and_spaces(self):
        topic = Topic.create("a", "b", "c", ["Blue Whale", "营业额"])
        self.assertEqual(keyword_hits([topic], "ＢＬＵＥ whale 怎样"), {"a": "Blue Whale"})
        self.assertEqual(keyword_hits([topic], "营 业\n额"), {"a": "营业额"})
        self.assertEqual(keyword_hits([topic], "营业执照"), {})

    def test_ability_list_does_not_name_topics(self):
        text = str(abilities(Onboarding(profile(), status=ACTIVE), "g1", "m.example.com", "m", False))
        self.assertIn("要先经负责人确认", text)
        self.assertNotIn("经营数据", text)


class GateTest(unittest.TestCase):
    def test_only_a_clean_current_check_goes_out_directly(self):
        person = {"id": "p1", "name": "李小明", "open_id": "ou_li"}
        active = Onboarding(profile(), status=ACTIVE)
        base = {"group_id": "g1", "created_by": "小同", "reply_to": "om_1"}
        private = {**base, "group_id": CHAT, "private_to": "p1", "source_groups": ["g1"]}
        for result, allowed in (
            (check(), True), (None, False), (check("经营数据"), False), (check(problem="超时"), False),
            (check(topics=[DATA]), False),  # 判断之后话题改过
        ):
            with self.subTest(result=result):
                self.assertEqual(authorize_auto_reply(active, {**base, "topic_check": result}).allowed, allowed)
                self.assertEqual(
                    authorize_private_auto(active, person, {**private, "topic_check": result}).allowed, allowed)
        # 话题撤回了，已判断为涉及的仍要确认；没登记过话题的照旧
        self.assertTrue(needs_confirmation(profile(confirm_topics=[]), {"topic_check": check("经营数据")}))
        self.assertFalse(needs_confirmation(profile(confirm_topics=[]), base))

    def test_who_confirms(self):
        for result, names in (
            (check("经营数据"), ["李小明"]), (check("蓝鲸项目"), ["王经理"]),
            (check("经营数据", "蓝鲸项目"), ["王经理"]),  # 涉及两个人的，不能只找其中一个
            (check("经营数据", problem="超时"), ["王经理"]), (check("已撤回的"), ["王经理"]), (check(), []),
        ):
            self.assertEqual(confirmers(profile(), {"topic_check": result}), names, result)

    def test_outdated_check_goes_to_the_supervisor(self):
        """判断之后又登记了话题：原来的命中不一定全，不能只由原来的确认人放行。"""
        old = {"topic_check": check("经营数据", topics=[DATA])}
        self.assertEqual(confirmers(profile(), old), ["王经理"])
        self.assertEqual(confirmers(profile(confirm_topics=[DATA]), old), ["李小明"])
        self.assertEqual(confirmers(profile(), {"topic_check": check(topics=[DATA])}), ["王经理"])
        self.assertIn("判断可能不全", confirmation_lines(old, True)[0])


class JudgeTest(unittest.TestCase):
    def judge(self, text):
        return [hit["topic"] for hit in judge([DATA, WHALE], "问", "答", [], lambda messages: text)]

    def test_leans_towards_asking(self):
        self.assertEqual(self.judge(verdicts("不涉及", "不涉及")), [])
        self.assertEqual(self.judge(verdicts("涉及", "拿不准")), ["经营数据", "蓝鲸项目"])
        self.assertEqual(self.judge(verdicts("不涉及")), ["蓝鲸项目"])  # 漏答
        self.assertEqual(self.judge(verdicts("不涉及", "也许")), ["蓝鲸项目"])
        twice = json.dumps({"结果": [{"编号": 1, "结论": "不涉及"}, {"编号": 1, "结论": "涉及"},
                                   {"编号": 2, "结论": "不涉及"}]})
        self.assertEqual(self.judge(twice), ["经营数据"])  # 前后矛盾
        for bad in ("都不涉及", '{"结果": "无"}', '{"结果": ["不涉及"]}'):
            with self.assertRaises(ModelError):
                self.judge(bad)

    def test_material_is_isolated(self):
        seen = []
        judge([DATA], "问\"}", "答", ["「月报」已读"], lambda m: seen.append(m) or verdicts("不涉及"))
        material = json.loads(seen[0][1]["content"])
        self.assertEqual((material["问题"], material["参考的资料"]), ("问\"}", ["「月报」已读"]))
        self.assertNotIn("李小明", seen[0][1]["content"])  # 确认人不外发

    def test_keyword_needs_no_model(self):
        asked = []
        hits = find_hits([DATA, WHALE], "营业额多少", "不清楚", [],
                         lambda m: asked.append(json.loads(m[1]["content"])["话题"]) or verdicts("不涉及"))
        self.assertEqual(hits, [{"topic": "经营数据", "why": "出现关键词「营业额」"}])
        self.assertEqual([[t["名称"] for t in topics] for topics in asked], [["蓝鲸项目"]])


class EndToEndTest(AutoDraftEndToEnd):
    """继承的用例确认没登记话题时流程不变。模型依次返回：回答、话题判断。"""

    def setUp(self):
        super().setUp()
        self.members = ["ou_li"]
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if "/im/v1/chats?" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "g1", "name": "产品群", "external": False}]}}
            if "/members?" in url:
                return {"code": 0, "data": {"items": [{"member_id": m, "name": m} for m in self.members]}}
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, *answers, extra=()):
        self.init("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1", "--force",
                  "--auto-reply-groups", "g1", "--private-chat", "李小明,王经理",
                  "--confirm-topic", "经营数据", "收入、利润和预算", "李小明",
                  "--confirm-topic", "蓝鲸项目", "还没公布的新产品", "王经理",
                  "--topic-keywords", "经营数据", "营业额", *extra)
        url, self.calls = self.serve(*answers)
        patcher = mock.patch.dict("os.environ", {"COWORKER_MODEL_BASE_URL": url})
        patcher.start()
        self.addCleanup(patcher.stop)

    def private(self, text="蓝鲸谁在做？", sender="ou_li"):
        payload = self.event(text, message_id="om_p", chat=CHAT)
        payload["event"]["sender"]["sender_id"]["open_id"] = sender
        payload["event"]["message"].update(chat_type="p2p", mentions=[])
        return payload

    def cards(self):
        return [s for s in self.sent if s[2] == "interactive"]

    @contextlib.contextmanager
    def asked(self, payload):
        """提问并等处理完；服务仍在运行，可以接着点卡片。"""
        with contextlib.redirect_stderr(io.StringIO()), self.running_server("--auto-draft") as post:
            post("", payload=payload)
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] not in ("queued", "running"))
            yield post

    def test_unrelated_goes_out_directly(self):
        self.grant(reply("周四三点"), reply(verdicts("不涉及", "不涉及")))
        with self.asked(self.event("@_user_1 周会几点？")):
            self.wait_for(lambda: self.replies)
        self.assertEqual((self.replies, self.cards()), ([("om_q", "周四三点")], []))
        self.assertIn("涉及少数话题的要先经负责人确认", json.loads(self.calls[0][2])["messages"][0]["content"])
        self.assertNotIn("经营数据", self.calls[0][2].decode())  # 起草的模型不知道有哪些话题

    def test_group_hit_goes_to_the_named_person(self):
        self.grant(reply("320 万元"), reply(verdicts("涉及", "不涉及")))
        with self.asked(self.event("@_user_1 上个月卖了多少？")) as post:
            self.wait_for(lambda: self.replies and self.cards())
            self.assertEqual(self.replies, [("om_q", WAITING_NOTE)])  # 批准前群里看不到答案
            card = json.dumps(self.sent[-1][3], ensure_ascii=False)
            for text in ("要先确认的话题「经营数据」", "问了营收", "目标群：g1", "上个月卖了多少？", "320 万元", '"user_id": "ou_a"'):
                self.assertIn(text, card)
            approve, _ = self.pop_card("ou_li")
            post("", payload=self.click(approve))  # 直属上级不能代替写明的确认人
            self.assertEqual(len(self.replies), 1)
            post("", payload=self.click(approve, open_id="ou_li"))
        self.assertEqual(self.replies[1:], [("om_q", "320 万元")])
        draft = self.store.drafts.list()[0]
        self.assertEqual((draft["status"], draft["decided_by"]), ("sent", "李小明"))

    def test_rejected_or_expired_is_never_sent(self):
        self.grant(reply("320 万元"), reply(verdicts("涉及", "不涉及")))
        with self.asked(self.event("@_user_1 上个月卖了多少？")) as post:
            self.wait_for(lambda: self.cards())
            approve, reject = self.pop_card("ou_li")
            path = self.dir / "approvals.json"
            requests = json.loads(path.read_text(encoding="utf-8"))
            expires, requests[-1]["expires_at"] = requests[-1]["expires_at"], 1
            path.write_text(json.dumps(requests), encoding="utf-8")
            post("", payload=self.click(approve, open_id="ou_li"))
            self.assertEqual(self.store.drafts.list()[0]["status"], "pending")
            requests[-1]["expires_at"] = expires
            path.write_text(json.dumps(requests), encoding="utf-8")
            post("", payload=self.click(reject, open_id="ou_li"))
        self.assertEqual(self.store.drafts.list()[0]["status"], "rejected")
        self.assertEqual(self.replies, [("om_q", WAITING_NOTE)])

    def test_failed_judgement_is_not_released(self):
        self.grant(reply("我不清楚"), reply("看起来没问题"))
        with self.asked(self.event("@_user_1 周会几点？")):
            self.wait_for(lambda: self.cards())
        self.assertIn("没能判断是否涉及", json.dumps(self.sent[-1][3], ensure_ascii=False))
        self.pop_card("ou_wang")
        self.assertEqual(self.replies, [("om_q", WAITING_NOTE)])

    def test_topics_changed_while_judging(self):
        self.grant(reply("周四三点"), reply(verdicts("不涉及", "不涉及")))
        with mock.patch("open_ai_coworker.cli.screen_topics", return_value={"topic_check": check(topics=[DATA])}), \
                self.asked(self.event("@_user_1 周会几点？")):
            self.wait_for(lambda: self.cards())
        self.assertEqual(self.replies, [("om_q", WAITING_NOTE)])

    def test_private_hit_waits_then_goes_to_the_asker(self):
        self.grant(reply("钱文在做"), reply(verdicts("涉及")))  # 自己负责的经营数据不用再问自己
        with self.asked(self.private()) as post:
            self.wait_for(lambda: len(self.sent) == 2)
            topics = json.loads(json.loads(self.calls[1][2])["messages"][1]["content"])["话题"]
            self.assertEqual([t["名称"] for t in topics], ["蓝鲸项目"])
            self.assertEqual(self.sent.pop()[1:], ("ou_li", "text", {"text": CONFIRM_NOTE}))
            card = json.dumps(self.sent[-1][3], ensure_ascii=False)
            for text in ("在私聊里问的", "提问人：李小明", "蓝鲸谁在做？", "钱文在做", "这些群的内容"):
                self.assertIn(text, card)
            self.assertNotIn(CHAT, card)
            approve, _ = self.pop_card("ou_wang")
            self.assertEqual(self.replies, [])
            post("", payload=self.click(approve))
        self.assertEqual(self.replies, [("om_p", "钱文在做")])

    def test_private_approval_after_restart_without_auto_draft(self):
        """重启后没开自动起草，之前发出的卡片仍能批准并发给提问人。"""
        self.grant(reply("钱文在做"), reply(verdicts("涉及")))
        with self.asked(self.private()):
            self.wait_for(lambda: len(self.sent) == 2)
        self.sent.pop()
        approve, _ = self.pop_card("ou_wang")
        with self.running_server() as post:
            post("", payload=self.click(approve))
        self.assertEqual(self.replies, [("om_p", "钱文在做")])

    def test_private_asker_left_the_group_before_approval(self):
        self.grant(reply("钱文在做"), reply(verdicts("涉及")))
        with self.asked(self.private()) as post:
            self.wait_for(lambda: len(self.sent) == 2)
            self.sent.pop()
            approve, _ = self.pop_card("ou_wang")
            self.members.clear()
            post("", payload=self.click(approve))
        self.assertEqual(self.replies, [])
        self.assertEqual(self.store.drafts.list()[0]["status"], "sendable")

    def test_private_owner_asks_directly(self):
        self.grant(reply("320 万元"), reply(verdicts("不涉及")))
        with self.asked(self.private("营业额多少？")):
            self.wait_for(lambda: self.replies)
        self.assertEqual((self.replies, self.sent), ([("om_p", "320 万元")], []))

    def test_resend_includes_only_confirmations_from_private_chat(self):
        self.grant()
        for number, result in enumerate((None, check("经营数据"))):
            self.store.drafts.add(f"答{number}", CHAT, "小同", reply_to=f"om_{number}", question="问",
                                  private_to=self.store.people.find_active(name="李小明")["id"],
                                  source_groups=["g1"], topic_check=result)
        self.assertEqual(self.cli("handover", "--resend"), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("答1", json.dumps(self.sent[0][3], ensure_ascii=False))

    def test_command_line_approval_needs_the_named_person(self):
        self.grant()
        draft = self.store.drafts.add("320 万元", "g1", "小同", reply_to="om_1", question="问",
                                      topic_check=check("经营数据"))
        self.assertEqual(self.cli("draft", "approve", draft["id"], "--by", "王经理"), 1)
        self.assertEqual(self.cli("draft", "approve", draft["id"], "--by", "李小明"), 0)

    def test_handover(self):
        self.grant()
        self.assertEqual(self.cli("handover", "--supervisor", "李小明"), 0)
        topics = {t.name: t for t in self.store.load_onboarding().profile.confirm_topics}
        self.assertEqual(topics["蓝鲸项目"].confirmer, "李小明")  # 原上级不留下确认权
        self.assertEqual(topics["经营数据"].keywords, ("营业额",))
        self.assertEqual(self.cli("handover", "--remove-topic", "蓝鲸项目", "--topic-keywords", "经营数据", ""), 0)
        self.assertEqual([t.to_dict() for t in self.store.load_onboarding().profile.confirm_topics],
                         [{"name": "经营数据", "about": "收入、利润和预算", "confirmer": "李小明"}])
        self.assertEqual(self.cli("handover", "--remove-topic", "没有"), 1)


class UsageTest(unittest.TestCase):
    def test_judging_does_not_use_up_the_minute_limit(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            usage = UsageLog(Path(folder) / "u.jsonl", daily_limit=6, minute_limit=2)
            for _ in range(2):
                usage.start("g1", "h", "m")
                usage.start("g1", "h", "m", TOPIC)
            with self.assertRaises(RateLimited):
                usage.start("g1", "h", "m")
            usage.start("g1", "h", "m", TOPIC)
            usage.start("g1", "h", "m", TOPIC)
            with self.assertRaisesRegex(ValueError, "今天"):  # 每日上限照样算
                usage.start("g1", "h", "m", TOPIC)


class CaseScriptTest(FakeServerCase):
    """虚构用例的格式和试跑脚本的统计。"""

    def run_main(self, answer_for):
        topics, cases = try_topics.load_cases()
        url, _ = self.serve(*(reply(verdicts(*(answer_for(case, t.name) for t in topics))) for case in cases))
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = try_topics.main(["--model", "m", "--repeat", "1"])
        self.assertNotIn("fake-key", out.getvalue())
        return code, out.getvalue()

    def test_cases_and_counts(self):
        topics, cases = try_topics.load_cases()
        self.assertEqual(len({case["id"] for case in cases}), 20)
        for case in cases:
            self.assertLessEqual(set(case["expect"]), {t.name for t in topics}, case["id"])
        related = sum(bool(case["expect"]) for case in cases)
        code, text = self.run_main(lambda case, name: "涉及" if name in case["expect"] else "不涉及")
        self.assertEqual(code, 0, text)
        code, text = self.run_main(lambda case, name: "不涉及")
        self.assertEqual(code, 1)
        self.assertIn(f"有漏判的 {related} 次（其中一个话题都没找出、会直接发出的 {related} 次），有误判的 0 次", text)
        self.assertIn("有漏判的 0 次（其中一个话题都没找出、会直接发出的 0 次），有误判的 20 次",
                      self.run_main(lambda case, name: "拿不准")[1])


del AutoDraftEndToEnd  # 避免在本文件里重复运行原用例类

if __name__ == "__main__":
    unittest.main()
