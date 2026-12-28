"""群内巡检：授权、外发材料、核对模型清单、拼提醒、手动试跑。用本地假服务，不评价模型判断得准不准。"""
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import CoworkerProfile, Inbox, InboundMessage, ModelClient, ModelError  # noqa: E402
from open_ai_coworker import inbox as inbox_module  # noqa: E402
from open_ai_coworker import patrol  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_patrol  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

HOUR = 3600
DAY = 24 * HOUR
NOW = datetime(2026, 1, 8, 16, 30).timestamp()  # 星期四
QUESTION = "测试环境谁来准备？"
MODEL = ("--model-host", "127.0.0.1", "--model-name", "m")


def profile(**kwargs):
    base = {"scopes": ["read:group", "draft:reply"],
            "group_allowlist": ["g1", "g2", "g-secret", "g-out"],
            "sensitive_groups": ["g-secret"], "external_groups": ["g-out"],
            "model_host": "127.0.0.1", "model_name": "m",
            "model_groups": ["g1", "g2", "g-out"], "patrol_groups": ["g1"]}
    return CoworkerProfile("小同", "产品部", "王经理", **{**base, **kwargs})


def found(*items):
    """模型返回的清单。每项是 (编号,) 表示问题，(编号, 到期日) 表示承诺。"""
    return reply(json.dumps([
        {"编号": item[0], "类型": "承诺", "到期日": item[1]} if len(item) == 2
        else {"编号": item[0], "类型": "问题"} for item in items
    ], ensure_ascii=False))


class AuthorizationTest(unittest.TestCase):
    def test_profile(self):
        item = profile()
        self.assertEqual(CoworkerProfile.from_dict(item.to_dict()), item)
        old = item.to_dict()
        del old["patrol_groups"]  # 旧档案没有这一项
        self.assertEqual(CoworkerProfile.from_dict(old).patrol_groups, [])
        with self.assertRaisesRegex(ValueError, "须先允许发给模型"):
            profile(patrol_groups=["g-secret"])
        with self.assertRaisesRegex(ValueError, "外部人员"):
            profile(patrol_groups=["g-out"])
        sensitive = profile(model_groups=["g-secret"], patrol_groups=["g-secret"],
                            allow_sensitive_model=True)
        self.assertEqual(sensitive.patrol_groups, ["g-secret"])

    def test_approval_card(self):
        text = "\n".join(_profile_lines(profile()))
        self.assertIn("允许巡检的群（每次最多把最近 4 天的 100 条消息发给模型）：g1", text)
        self.assertNotIn("巡检", "\n".join(_profile_lines(profile(patrol_groups=[]))))

    def test_authorize(self):
        active = Onboarding(profile(), status=ACTIVE)
        self.assertTrue(authorize_patrol(active, "g1", "127.0.0.1", "m").allowed)
        self.assertIn("巡检", authorize_patrol(active, "g2", "127.0.0.1", "m").reason)
        self.assertFalse(authorize_patrol(active, "g1", "other", "m").allowed)
        self.assertFalse(authorize_patrol(Onboarding(profile()), "g1", "127.0.0.1", "m").allowed)


class PatrolCase(TempDirCase, FakeServerCase):
    """按 NOW 之前多少秒发出来摆消息；收到时间与发送时间一致。"""

    def setUp(self):
        super().setUp()
        self.inbox = Inbox(self.dir / "inbox.jsonl")
        self.usage = UsageLog(self.dir / "usage.jsonl", 100, 100)
        self.onboarding = Onboarding(profile(), status=ACTIVE)
        self.count = 0

    def say(self, text, ago, group="g1", sender="ou_a", kind="text", **kwargs):
        self.count += 1
        sent = NOW - ago
        stamp = datetime.fromtimestamp(sent, timezone.utc).isoformat()
        with mock.patch.object(inbox_module, "utc_now_iso", return_value=stamp):
            self.inbox.append(InboundMessage(
                "feishu", group, sender, text, f"om_{self.count}", "group", kind,
                sender_type=kwargs.pop("sender_type", "user"), created_at=sent, **kwargs))
        return f"om_{self.count}"

    def run_patrol(self, *responses, answered=(), reminded=()):
        url, self.calls = self.serve(*responses)
        return patrol.run_patrol(
            lambda: self.onboarding, "g1", ModelClient(url, "m"), self.inbox, self.usage,
            answered=answered, reminded=reminded, now=NOW)

    def sent(self):
        system, user = json.loads(self.calls[0][2])["messages"]
        return system["content"], json.loads(user["content"])["群消息"]


class MaterialTest(PatrolCase):
    def test_only_this_group_and_window(self):
        self.say("太早", 4 * DAY + 60)
        self.say("别的群", DAY, group="g2")
        self.say(QUESTION, DAY)
        self.run_patrol(found())
        system, items = self.sent()
        self.assertEqual([item["内容"] for item in items], [QUESTION])
        self.assertEqual(items[0]["编号"], 1)
        self.assertTrue(items[0]["时间"].startswith("2026-01-07 星期三 16:30"))
        self.assertIn("巡检时间：2026-01-08 星期四 16:30", system)
        body = self.calls[0][2].decode()
        for hidden in ("ou_a", "om_", "g1"):
            self.assertNotIn(hidden, body)

    def test_replies_speakers_and_files(self):
        self.say("更早的", 5 * DAY)
        first = self.say("@_user_1 " + QUESTION, DAY)
        self.say("我来", DAY - 60, sender="ou_b", reply_to=first)
        self.say("", DAY - 120, sender="ou_b", kind="image")
        self.say("构建完成", DAY - 180, sender="ou_c", sender_type="app")
        self.say("补一句", DAY - 240, reply_to="om_1")
        self.run_patrol(found())
        _, items = self.sent()
        self.assertEqual([item["发言人"] for item in items],
                         ["成员1", "成员2", "成员2", "机器人", "成员1"])
        self.assertEqual([item.get("回复") for item in items],
                         [None, 1, None, None, "更早的消息"])
        self.assertEqual(items[0]["内容"], "@某人 " + QUESTION)
        self.assertEqual(items[2]["内容"], "（图片）")

    def test_rich_text(self):
        self.say(QUESTION, DAY, kind="post")
        self.say("", DAY, kind="post")  # 只有图片，或旧版本没有存下文字
        asked = self.run_patrol(found((1,), (2,)))
        self.assertEqual([item["内容"] for item in self.sent()[1]], [QUESTION, "（图文消息）"])
        self.assertEqual([finding.text for finding in asked.findings], [QUESTION])

    def test_limits_keep_the_latest(self):
        for number in range(105):
            self.say(f"{number}-" + "长" * 400, DAY - number)
        self.run_patrol(found())
        _, items = self.sent()
        self.assertLess(len(items), 100)
        self.assertLessEqual(sum(len(item["内容"]) for item in items), patrol.MAX_TOTAL_CHARS)
        self.assertTrue(items[-1]["内容"].startswith("104-"))
        self.assertEqual([item["编号"] for item in items], list(range(1, len(items) + 1)))

    def test_message_count_limit(self):
        for number in range(105):
            self.say(f"第{number}条", DAY - number)
        self.run_patrol(found())
        self.assertEqual([item["内容"] for item in self.sent()[1]],
                         [f"第{number}条" for number in range(5, 105)])

    def test_nothing_to_look_at_costs_nothing(self):
        self.say("构建完成", DAY, sender_type="app")
        self.say("", DAY, kind="image")
        result = self.run_patrol(found())
        self.assertEqual((result.findings, self.calls), ([], []))
        self.assertEqual(self.usage.today()["calls"], 0)

    def test_not_authorized(self):
        self.say(QUESTION, DAY)
        self.onboarding = Onboarding(profile(patrol_groups=[]), status=ACTIVE)
        with self.assertRaisesRegex(ValueError, "巡检"):
            self.run_patrol(found())
        self.assertEqual(self.calls, [])

    def test_authorization_withdrawn_while_preparing(self):
        self.say(QUESTION, DAY)
        states = [Onboarding(profile(), status=ACTIVE), Onboarding(profile(), status="suspended")]
        url, calls = self.serve(found())
        with self.assertRaisesRegex(ValueError, "已变化"):
            patrol.run_patrol(lambda: states.pop(0), "g1", ModelClient(url, "m"),
                              self.inbox, self.usage, now=NOW)
        self.assertEqual(calls, [])


class CheckTest(PatrolCase):
    """模型说有事不算数，程序能核对的都要核对。"""

    def kept(self, *items, **kwargs):
        result = self.run_patrol(found(*items), **kwargs)
        return [finding.message_id for finding in result.findings]

    def test_question_must_wait_four_hours(self):
        old, _ = self.say(QUESTION, 4 * HOUR), self.say("谁有账号？", 4 * HOUR - 1)
        self.assertEqual(self.kept((1,), (2,)), [old])

    def test_answered_by_coworker(self):
        asked = self.say(QUESTION, DAY)
        self.assertEqual(self.kept((1,), answered={asked}), [])

    def test_never_reminds_twice(self):
        first, second = self.say(QUESTION, 2 * DAY), self.say("谁有账号？", DAY)
        self.assertEqual(self.kept((1,), (2,), reminded={first}), [second])
        system, items = self.sent()
        self.assertEqual([item.get("不用列") for item in items], [True, None])
        self.assertIn("不用列", system)

    def test_model_is_told_what_cannot_be_reported(self):
        late = self.say("周三前给初稿", 20 * HOUR)
        answered = self.say(QUESTION, DAY)
        self.say("构建完成", DAY, sender_type="app")
        self.say("刚才谁改了配置？", HOUR)
        self.assertEqual(self.kept((1, "2026-01-07"), answered={answered}), [late])
        items = self.sent()[1]
        self.assertEqual(len(items), 4)  # 只做标记，不删：可能是别的问题的答复
        self.assertEqual([item.get("不用列") for item in items], [None, None, True, True])
        self.assertEqual([item.get("已答复") for item in items], [None, True, None, None])

    def test_replied_promise_can_still_be_overdue(self):
        """AI 同事回过「收到」，不等于答应的事做完了。"""
        promised = self.say("周三前给初稿", 2 * DAY)
        self.assertEqual(self.kept((1, "2026-01-07"), answered={promised}), [promised])
        self.assertEqual(self.kept((1,), answered={promised}), [])

    def test_nothing_reportable_costs_nothing(self):
        reminded = self.say(QUESTION, DAY)
        self.say("刚才谁改了配置？", HOUR)
        result = self.run_patrol(found(), reminded={reminded})
        self.assertEqual((result.findings, result.message_count, self.calls), ([], 0, []))
        self.assertEqual(self.usage.today()["calls"], 0)

    def test_promise_made_last_night(self):
        """过了零点，几小时前说的「今天」也已经到期。"""
        promised = self.say("今天给初稿", -5 * HOUR)  # 21:30
        url, _ = self.serve(found((1, "2026-01-08")))
        result = patrol.run_patrol(
            lambda: self.onboarding, "g1", ModelClient(url, "m"), self.inbox, self.usage,
            now=NOW + 8 * HOUR)  # 次日 0:30
        self.assertEqual([finding.message_id for finding in result.findings], [promised])

    def test_promise_day_must_be_over(self):
        late = self.say("周三前给初稿", 2 * DAY)
        self.say("今天给初稿", 2 * DAY)
        self.assertEqual(self.kept((1, "2026-01-07"), (2, "2026-01-08")), [late])

    def test_promise_with_bad_date(self):
        self.say("回头发你", DAY)
        for due in ("", "周三", None, "2026-13-01", "2026-01-06"):  # 最后一个早于说这话的日子
            with self.subTest(due=due):
                self.assertEqual(self.kept((1, due)), [])

    def test_only_messages_people_wrote(self):
        self.say("谁来看？", DAY, sender_type="app")
        self.say("", DAY, kind="image")
        kept = self.say(QUESTION, DAY)
        self.assertEqual(self.kept((1,), (2,), (3,), (3,), (0,), (4,), (-1,)), [kept])

    def test_oldest_three_first(self):
        ids = [self.say(f"问题{n}？", 2 * DAY - n) for n in range(5)]
        result = self.run_patrol(found((5,), (4,), (3,), (2,), (1,)))
        self.assertEqual([f.message_id for f in result.findings], ids[:3])
        self.assertEqual(len(result.dropped), 2)

    def test_unreadable_list_is_a_failure(self):
        self.say(QUESTION, DAY)
        for text in ("没有发现", "{}", "[1]", '[{"编号": "一", "类型": "问题"}]',
                     '[{"编号": true, "类型": "问题"}]', '[{"编号": 1, "类型": "其他"}]',
                     '[{"编号": 1, "类型": []}]', "[" * 1900):
            with self.subTest(text=text[:40]), self.assertRaisesRegex(ModelError, "清单"):
                self.run_patrol(reply(text))
        self.assertEqual(self.usage.today()["succeeded"], 0)  # 用量里也不能算成功

    def test_code_fence_is_accepted(self):
        asked = self.say(QUESTION, DAY)
        result = self.run_patrol(reply('```json\n[{"编号": 1, "类型": "问题"}]\n```'))
        self.assertEqual([f.message_id for f in result.findings], [asked])


class ReminderTest(PatrolCase):
    def test_text_quotes_the_original(self):
        self.say("周三前给初稿", 2 * DAY + HOUR)
        self.say("@_user_1 测试环境\n谁来准备？", DAY)
        result = self.run_patrol(found((2,), (1, "2026-01-07")))
        self.assertEqual(patrol.reminder(result.findings, NOW), (
            "截至 1 月 8 日 16:30，下面的事在群里还没看到后续：\n"
            "1. 1 月 6 日 15:30 有人说：“周三前给初稿”\n"
            "2. 1 月 7 日 16:30 有人问：“@某人 测试环境 谁来准备？”\n"
            "\n如果已经处理，请忽略。"))

    def test_long_quote_and_tags(self):
        self.say('<at user_id="all">所有人</at> ' + "长" * 200, DAY)
        text = patrol.reminder(self.run_patrol(found((1,))).findings, NOW)
        self.assertNotIn("<at", text)
        self.assertIn("长…”", text)
        self.assertLess(len(text), 200)


class TryCommandTest(TempDirCase, FakeServerCase):
    def start(self, *responses):
        url, self.calls = self.serve(*responses)
        patcher = mock.patch.dict(os.environ, {
            "COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init(*MODEL, "--model-groups", "g1,g2", "--patrol-groups", "g1")
        self.store = Store(str(self.dir))

    def ask(self):
        sent = datetime.now().timestamp() - DAY
        stamp = datetime.fromtimestamp(sent, timezone.utc).isoformat()
        with mock.patch.object(inbox_module, "utc_now_iso", return_value=stamp):
            Inbox(self.dir / "inbox.jsonl").append(InboundMessage(
                "feishu", "g1", "ou_a", QUESTION, "om_1", "group", created_at=sent))

    def run_try(self, group="g1"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli("patrol", "try", "--group", group)
        return code, out.getvalue(), err.getvalue()

    def test_shows_reminder_without_draft(self):
        self.start(found((1,)))
        self.ask()
        code, out, _ = self.run_try()
        self.assertEqual(code, 0)
        self.assertIn(f"有人问：“{QUESTION}”", out)
        self.assertIn("未建草稿、未发送", out)
        self.assertEqual(self.store.drafts.list(), [])
        entry = self.store.audit.all()[-1]
        self.assertEqual((entry["action"], entry["target"]), ("patrol.try", "g1"))
        self.assertIn("result=ok messages=1 findings=1", entry["detail"])
        self.assertNotIn(QUESTION, entry["detail"])

    def test_nothing_found_and_reason_shown(self):
        self.start(found(), found((1, "2099-01-01")))
        self.ask()
        self.assertIn("没有发现", self.run_try()[1])
        out = self.run_try()[1]
        self.assertIn("没有发现", out)
        self.assertIn("还没到期", out)

    def test_sent_reply_counts_as_answer(self):
        self.start(found((1,)))
        self.ask()
        draft_id = self.store.drafts.add("小李准备", "g1", "小同", reply_to="om_1", question="?")["id"]
        self.assertIn("有人问", self.run_try()[1])  # 只起草、没发出，不算回答
        self.store.drafts.approve(draft_id, "王经理")
        self.store.drafts.mark_sent(draft_id, "王经理")
        self.assertIn("没有发现", self.run_try()[1])

    def test_failures(self):
        self.start(reply("不是清单"))
        self.ask()
        code, _, err = self.run_try("g2")
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn("巡检", err)
        code, _, err = self.run_try()
        self.assertEqual(code, 1)
        self.assertIn("清单", err)
        self.assertIn("result=error", self.store.audit.all()[-1]["detail"])


if __name__ == "__main__":
    unittest.main()
