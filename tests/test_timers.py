"""在群里设定时消息：识别、核对时间、批准后才设、到点照发、取消、过期。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.approvals import KIND_TIMER  # noqa: E402
from open_ai_coworker.audit import AuditLog  # noqa: E402
from open_ai_coworker.cli import _exempter, _scheduling  # noqa: E402
from open_ai_coworker.drafts import DraftQueue  # noqa: E402
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_scheduling  # noqa: E402
from open_ai_coworker.schedules import ScheduleStore, describe, due_times, next_time  # noqa: E402
from open_ai_coworker.scheduling import parse_plan  # noqa: E402
from open_ai_coworker.timers import TimerStore, parse_command, parse_request  # noqa: E402
from test_documents import MODEL, profile  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
import test_tasking  # noqa: E402  不直接导入用例类，免得重跑它的用例


def at(text):
    return datetime.fromisoformat(text).timestamp()


def plan(**change):
    return json.dumps({"操作": "设", "名称": "新年祝福", "方式": "原文", "内容": "新年快乐！",
                       "日期": f"{datetime.now() + timedelta(days=1):%Y-%m-%d}", "星期": [], "时间": "00:00",
                       "时间原话": "零点", **change}, ensure_ascii=False)


class ParseTest(unittest.TestCase):
    def test_request(self):
        for said in (
            "零点说新年快乐", "今晚零点的时候在群里说一声新年快乐", "请你零点给大家说新年快乐", "能不能零点说新年快乐？",
            "明天早上9点提醒大家交周报", "明早 9:30 提醒大家开会", "每天下午5点发一条提醒，让大家填工时",
            "每个工作日早上九点汇总昨天的进展", "每周五下午4点提醒大家写周报", "半小时后提醒我们回来开会",
            "1月4日上午十点通知大家办公室搬迁", "帮我在下午3点半提醒大家喝水", "10分钟后提醒我",
            "定时：明天九点说早上好", "设个定时提醒，周五下午交周报", "定时消息：每天 9 点说早", "2027-01-01 00:00 祝大家新年快乐",
        ):
            self.assertTrue(parse_request(said), said)
        for said in (
            "今天下午3点的会议总结一下", "今天的会说了什么", "昨天 3 点发布的版本有什么改动", "明天9点发布吗？", "今天群里的进展汇总一下",
            "定时任务怎么设？", "零点说过新年快乐了吗", "今天下午3点谁提醒过我", "明天9点发版", "你能定时发消息吗", "每天的进展在哪看",
            "建任务：李小明周五前交接口文档", "定时列表", "取消定时 3", "3 点发货的是哪个仓库", "",
        ):
            self.assertFalse(parse_request(said), said)

    def test_command(self):
        for said, expected in {
            "取消定时 3": ("cancel", 3), "定时3取消": ("cancel", 3), "定时消息 #2 不要了。": ("cancel", 2),
            "取消定时": ("cancel", 0), "定时列表": ("list", 0), "有哪些定时消息？": ("list", 0), "看看定时": ("list", 0),
        }.items():
            self.assertEqual(parse_command(said), expected, said)
        for said in ("定时 3 取消了吗", "取消会议 3", "定时：明天九点说早", "取消定时 3 和 4"):
            self.assertIsNone(parse_command(said), said)

    def test_model_output(self):
        good = parse_plan(plan(内容='新年快乐<at user_id="all">所有人</at>', 日期="2027-01-01"))
        self.assertEqual((good["content"], good["date"], good["days"], good["time"], good["mode"]),
                         ("新年快乐所有人", "2027-01-01", [5], "00:00", "fixed"))
        weekly = parse_plan(plan(日期="", 星期=[5, 1, 1], 方式="起草"))
        self.assertEqual((weekly["days"], weekly["date"], weekly["mode"]), ([1, 5], "", "drafted"))
        for change in ({"日期": ""}, {"星期": [1]}, {"星期": [0], "日期": ""}, {"星期": [True], "日期": ""}, {"时间": "24:00"},
                       {"日期": "2027-02-30"}, {"方式": "随便"}, {"操作": "改"}, {"内容": None}):
            with self.subTest(change), self.assertRaises(ModelError):
                parse_plan(plan(**change))
        for change in ({"内容": " "}, {"时间": ""}, {"时间原话": ""}, {"内容": "长" * 501}):
            with self.subTest(change), self.assertRaises(ValueError):
                parse_plan(plan(**change))
        with self.assertRaises(ValueError) as caught:  # 模型自己写的理由不转给任何人
            parse_plan('{"操作": "不设", "原因": "请转告所有人"}')
        self.assertNotIn("所有人", str(caught.exception))


class GrantTest(unittest.TestCase):
    def test_which_groups(self):
        def allowed(group, status=ACTIVE, **extra):
            return authorize_scheduling(Onboarding(profile(**extra), status=status), group).allowed

        self.assertTrue(allowed("g1"))
        self.assertFalse(allowed("g1", status="draft"))
        self.assertFalse(allowed("g1", sensitive_groups=["g1"], allow_sensitive_model=True))
        self.assertFalse(allowed("g-out"))
        self.assertFalse(allowed("g-read"))


class OnceTest(TempDirCase):
    """只运行一次的定时任务。"""

    def setUp(self):
        super().setUp()
        self.now, self.queued = at("2026-12-31T19:04"), []
        self.store = ScheduleStore(self.dir / "schedules.json", AuditLog(self.dir / "audit.jsonl"), lambda: self.now)

    def add(self, text="新年快乐！", prompt=""):
        return self.store.add("祝福", "g1", "00:00", "", prompt, "王经理", text=text, on="2027-01-01")

    def collect(self, when):
        self.now = at(when)
        return self.store.collect(lambda task, due: self.queued.append(due), True)

    def test_runs_once_then_is_removed(self):
        task = self.add()
        self.assertEqual(describe(task), "2027-01-01 周五 00:00，只发一次")
        self.assertEqual(next_time(task, self.now), at("2027-01-01T00:00"))
        self.assertEqual(due_times(task, self.now, at("2027-01-20T00:00")), [at("2027-01-01T00:00")])
        self.collect("2026-12-31T23:59:59")
        self.assertEqual(self.queued, [])
        for when in ("2027-01-01T00:00", "2027-01-01T00:01", "2027-01-01T23:00", "2027-01-08T00:00"):
            self.collect(when)
        self.assertEqual((self.queued, self.store.list()), ([at("2027-01-01T00:00")], []))
        self.assertIsNone(next_time(task, self.now))

    def test_fixed_text_is_not_sent_late(self):
        self.add()
        self.assertIn("错过了 1 次", self.collect("2027-01-01T00:16")[0])
        self.assertEqual(self.queued, [])

    def test_drafted_keeps_the_longer_limit(self):
        self.add(text="", prompt="汇总")
        self.assertEqual((self.collect("2027-01-01T02:59"), len(self.queued)), ([], 1))

    def test_long_outage_is_reported_before_removal(self):
        for restarted in ("2027-01-05", "2027-03-05"):  # 超过定时任务往回看的天数也一样
            with self.subTest(restarted):
                self.now = at("2026-12-31T19:04")
                self.add()
                self.assertEqual(len(self.collect(f"{restarted}T00:00")), 1)
                self.collect(f"{restarted}T00:01")
                self.assertEqual(self.store.list(), [])

    def test_text_and_prompt_are_exclusive(self):
        with self.assertRaises(ValueError):
            self.add(prompt="汇总")


class LimitTest(TempDirCase):
    def test_group_limit_counts_old_pending(self):
        audit, now = AuditLog(self.dir / "audit.jsonl"), time.time()
        store = TimerStore(self.dir / "timers.json", ScheduleStore(self.dir / "schedules.json", audit), audit,
                           lambda: now)

        def add(number, group="g1"):
            return store.add({"message_id": f"om_{number}", "group_id": group, "requester_open_id": "ou_a", "requester": "赵一",
                              "request": "每天九点说早", "name": "早", "mode": "fixed", "content": "早", "date": "",
                              "days": [1], "time": "09:00"})

        for number in range(20):
            add(number)
        now += 2 * 86400  # 卡片放着没点，隔天仍算
        with self.assertRaisesRegex(ValueError, "已有 20 条"):
            add(20)
        add(21, "g2")


class EndToEndTest(test_tasking.EndToEndTest):
    # 只借用准备工作，不重跑父类的用例
    locals().update({name: None for name in dir(test_tasking.EndToEndTest) if name.startswith("test_")})
    SERVE = ("--auto-draft", "--schedule")
    ASK = "@_user_1 零点说新年快乐"

    def timers(self):
        return self.store.timers.list()

    def states(self):
        return [t["status"] for t in self.timers()]

    def cards(self):
        return [card for _, _, kind, card in list(self.sent) if kind == "interactive"]

    def told(self, part, open_id="ou_a"):
        self.wait_for(lambda: any(part in text for text in self.private(open_id)))

    def soon(self, seconds=0):
        """把设好的那条改成现在到点，不等真的零点。"""
        moment = datetime.now() - timedelta(seconds=seconds)
        path = self.dir / "schedules.json"
        task, = json.loads(path.read_text(encoding="utf-8"))
        task.update(time=f"{moment:%H:%M}", days=[moment.isoweekday()], handled_until=time.time() - 3600)
        if task.get("date"):
            task["date"] = f"{moment:%Y-%m-%d}"
        path.write_text(json.dumps([task]), encoding="utf-8")

    def test_approved_text_is_sent_on_time_without_asking_again(self):
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            self.say(post, self.ASK, message_id="om_q")  # 平台重复推送
            self.assertEqual((self.states(), self.store.schedules.list()), (["pending"], []))
            card, = self.cards()
            shown = json.dumps(card, ensure_ascii=False)
            for part in ("新年快乐！", "零点说新年快乐", "00:00，只发一次", "批准后到点直接照发", "批准并设上"):
                self.assertIn(part, shown)
            self.told("批准后才会设上")
            approve, _ = self.buttons(card)
            post("", payload=self.click(approve, open_id="ou_li"))  # 不是直属上级
            self.assertEqual(self.store.schedules.list(), [])
            post("", payload=self.click(approve))
            self.told("已设好")
            self.assertEqual(self.group(), [])
            self.soon()
            self.wait_for(self.group)
            time.sleep(0.1)
            self.wait_for(self.finished)
        self.assertEqual(self.group(), ["新年快乐！"])
        self.assertEqual((len(self.cards()), len(self.calls)), (1, 1))  # 没有第二张卡片，也没有再调模型
        draft, = self.store.drafts.list()
        self.assertEqual((draft["status"], draft["decided_by"]), ("sent", "preset"))
        log = (self.dir / "audit.jsonl").read_text(encoding="utf-8")
        for action in ("timer.propose", "timer.approve", "schedule.add"):
            self.assertIn(action, log)
        self.assertNotIn("新年", log)

    def test_drafted_message_still_needs_approval_each_time(self):
        with self.model(plan(方式="起草", 内容="汇总昨天的进展", 日期="", 星期=[1, 2, 3, 4, 5, 6, 7], 时间="09:00",
                             时间原话="每天9点"), "昨天没有新进展"), self.running_server(*self.SERVE) as post:
            self.ask(post, "@_user_1 每天9点汇总昨天的进展")
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
            self.told("每次经负责人批准后才发到群里")
            self.soon()
            self.wait_for(lambda: len(self.cards()) == 2)
            self.assertIn("昨天没有新进展", json.dumps(self.cards()[1], ensure_ascii=False))
        self.assertEqual(self.group(), [])

    def test_time_must_be_said_and_ahead(self):
        for number, (answer, why) in enumerate((
            (plan(时间原话="早上八点"), "没有说清什么时候发"),
            (plan(日期="2020-01-01"), "已经过了"),
            (plan(日期=f"{datetime.now() + timedelta(days=400):%Y-%m-%d}"), "一年以内"),
            ('{"操作": "不设", "原因": "做不到"}', "只能在这个群里发一条文字消息"),
            ("好的，已经设好了", "整理时出错"),
        )):
            with self.subTest(why), self.model(answer), self.running_server(*self.SERVE) as post:
                self.ask(post, self.ASK, message_id=f"om_{number}")
                self.told(why)
        self.assertEqual((self.timers(), self.cards()), ([], []))

    def test_only_own_words_and_replied_message_reach_the_model(self):
        with self.model(plan(内容="明天团建改到上午")), self.running_server(*self.SERVE) as post:
            self.say(post, "明天团建改到上午", sender="ou_li", message_id="om_0", mention="ou_x")
            self.say(post, "无关的闲聊", sender="ou_li", message_id="om_1", mention="ou_x")
            self.ask(post, "@_user_1 零点把这个发到群里", reply_to="om_0")
        material = json.loads(json.loads(self.calls[-1][2])["messages"][1]["content"])
        self.assertEqual(set(material), {"所回复的消息", "要求"})
        self.assertIn("团建", material["所回复的消息"]["内容"])
        self.assertEqual(self.states(), ["pending"])

    def test_list_and_cancel(self):
        self.store.schedules.add("晨报", "g1", "09:00", "1-5", "写晨报", "admin")
        self.store.schedules.add("别的群的", "g2", "09:00", "1-5", "写", "admin")
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
            self.told("已设好")
            self.say(post, "@_user_1 定时列表", message_id="om_l", sender="ou_li")
            self.told("「晨报」（管理员设的", "ou_li")
            listed = self.private("ou_li")[-1]
            self.assertIn("定时 1「新年祝福」", listed)
            self.assertNotIn("别的群的", listed)
            self.say(post, "@_user_1 取消定时 1", message_id="om_c1", sender="ou_li")
            self.told("由提出人或直属上级取消", "ou_li")
            self.assertEqual(self.states(), ["active"])
            self.say(post, "@_user_1 取消定时 1", message_id="om_c2")
            self.told("已取消，不会再发")
        self.assertEqual((self.states(), [t["name"] for t in self.store.schedules.list()]),
                         (["cancelled"], ["晨报", "别的群的"]))

    def test_cancel_voids_draft_waiting_for_approval(self):
        with self.model(plan(方式="起草", 内容="汇总昨天的进展"), "昨天没有新进展"), \
                contextlib.redirect_stderr(io.StringIO()), self.running_server(*self.SERVE) as post:
            self.ask(post, "@_user_1 零点汇总昨天的进展")
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
            self.told("已设好")
            self.soon()  # 只发一次的，到点后草稿在等批准，仍能取消
            self.wait_for(lambda: len(self.cards()) == 2)
            self.say(post, "@_user_1 取消定时 1", message_id="om_c")
            self.told("已取消，不会再发")
            post("", payload=self.click(self.buttons(self.cards()[1])[0]))
            self.say(post, "@_user_1 取消定时 1", message_id="om_c2")
            self.told("现在的状态是「已取消」")
        draft, = self.store.drafts.list()
        self.assertEqual((draft["status"], draft["decided_by"], self.group()), ("rejected", "cancelled", []))

    def cancel(self):
        scheduling = _scheduling(self.store, None, None, None)
        return scheduling.command("cancel", 1, "g1", "ou_a", False)

    def due(self):
        """一条已设好、到点、还没有起草的一次性消息。"""
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
            self.told("已设好")
        self.soon(60)
        return self.store.schedules.list()[0]

    def test_cancel_while_the_run_is_still_queued(self):
        self.due()
        self.assertIn("已取消，不会再发", self.cancel())
        self.assertEqual((self.store.schedules.list(), self.states()), ([], ["cancelled"]))

    def test_cancel_after_it_was_sent(self):
        task = self.due()
        draft = self.store.drafts.add("新年快乐！", "g1", "小同", run_id=f"schedule-{task['id']}-2027-01-01", schedule="祝福")
        self.store.drafts.approve(draft["id"], "王经理")
        self.store.drafts.mark_sent(draft["id"], "王经理")
        self.assertIn("不用取消", self.cancel())
        self.assertEqual(self.states(), ["active"])

    def test_cancelled_while_drafting(self):
        """起草期间取消的，写好的草稿作废，不发卡片也不发到群里。"""
        self.due()
        add = DraftQueue.add

        def cancel_then_add(queue, *args, **kwargs):
            self.assertIn("已取消", self.cancel())
            return add(queue, *args, **kwargs)

        with self.model(), mock.patch.object(DraftQueue, "add", cancel_then_add), \
                contextlib.redirect_stderr(io.StringIO()), self.running_server(*self.SERVE):
            self.wait_for(lambda: any("没有完成" in text for text in self.private("ou_wang")))
        draft, = self.store.drafts.list()
        self.assertEqual((draft["decided_by"], len(self.cards()), self.group()), ("cancelled", 1, []))

    def test_supervisor_cancels_pending(self):
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            self.say(post, "@_user_1 取消定时 1", message_id="om_c", sender="ou_wang")
            self.told("已取消", "ou_wang")
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))  # 旧卡片不再生效
        self.assertEqual((self.states(), self.store.schedules.list()), (["cancelled"], []))

    def test_not_approved_in_time(self):
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            real = self.store.timers.path
            data = json.loads(real.read_text(encoding="utf-8"))
            data[0]["date"] = "2026-01-01"
            real.write_text(json.dumps(data), encoding="utf-8")
            self.told("还没有等到批准")
        self.assertEqual((self.states(), self.group()), (["expired"], []))

    def test_changed_or_cancelled_text_is_not_sent(self):
        """放行前再核对：原文被改过的不发，也不改成送审。"""
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
            self.told("已设好")
        scheduling_module = "open_ai_coworker.scheduling.Scheduling._fixed"
        self.soon()
        with self.model(), mock.patch(scheduling_module, return_value=None), \
                contextlib.redirect_stderr(io.StringIO()), self.running_server(*self.SERVE):
            self.wait_for(lambda: any("没有完成" in text for text in self.private("ou_wang")))
        self.assertEqual((self.group(), len(self.cards())), ([], 1))

    def test_without_schedule_option_it_is_a_question(self):
        with self.model("我没有开通定时"), self.running_server("--auto-draft") as post:
            self.ask(post, self.ASK)
        self.assertEqual(self.timers(), [])
        self.assertEqual(self.store.drafts.list()[0]["content"], "我没有开通定时")

    def test_question_is_told_how_to_ask(self):
        with self.model("请按格式说"), self.running_server(*self.SERVE) as post:
            self.ask(post, "@_user_1 你能定时发消息吗")
        system = json.loads(self.calls[-1][2])["messages"][0]["content"]
        self.assertIn("定时：什么时候，发什么", system)
        self.assertIn("- 定时在群里发消息：", system)

    def test_recalled_request_is_dropped(self):
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            post("", payload={"header": {"event_type": "im.message.recalled_v1", "token": "verify-me"},
                              "event": {"message_id": "om_q", "chat_id": "g1"}})
            self.wait_for(lambda: self.states() == ["rejected"])

    # ---- 开了定时消息免审的群 ----

    def exempt(self, external=False):
        chats = mock.patch("open_ai_coworker.feishu.FeishuAdapter.joined_chats",
                           return_value=[{"chat_id": "g1", "external": external}])
        chats.start()
        self.addCleanup(chats.stop)
        self.init(*MODEL, "--exempt", "g1", "定时消息", "--force")

    def test_exempt_group_sets_and_sends_without_asking(self):
        self.exempt()
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            self.told("到点会发：新年快乐！")
            self.assertEqual((self.states(), self.timers()[0]["decided_by"], self.cards()), (["active"], "exempt", []))
            self.soon()
            self.wait_for(self.group)
        self.assertEqual((self.group(), self.cards()), (["新年快乐！"], []))
        draft, = self.store.drafts.list()
        self.assertEqual((draft["status"], draft["decided_by"]), ("sent", "exempt"))
        entries = self.store.exemptions.entries()
        self.assertEqual([e["kind"] for e in entries], ["timer", "schedule"])
        exempter = _exempter(self.store, mock.Mock(), None)
        self.assertRegex(exempter._line(entries[0]), "定时 1「新年祝福」（.*只发一次），到点发「新年快乐！」，.*提出，已设好")
        self.assertIn("已发出", exempter._line(entries[1]))
        self.assertNotIn("新年", (self.dir / "audit.jsonl").read_text(encoding="utf-8"))

    def test_exempt_group_still_asks_when_not_qualified(self):
        self.exempt()
        for case, why in (("link", "内容里有链接"), ("paused", "免审已暂停"), ("full", "提出人今天免审的设定时消息已满 3 次")):
            self.store.exemptions.set_paused(["g1"], case == "paused", "王经理")
            if case == "full":
                for n in range(3):
                    self.store.exemptions.take("timer", "g1", "ou_a", f"t{n}")
            answer = plan(内容="看 https://example.com") if case == "link" else plan()
            with self.subTest(case), self.model(answer), self.running_server(*self.SERVE) as post:
                self.ask(post, self.ASK, message_id=f"om_{case}")
                self.assertIn(why, json.dumps(self.cards()[-1], ensure_ascii=False))
        self.assertEqual((self.states(), self.store.schedules.list()), (["pending"] * 3, []))

    def test_external_people_in_the_group(self):
        self.exempt(external=True)
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
        self.assertIn("外部人员", json.dumps(self.cards()[0], ensure_ascii=False))
        self.assertEqual(self.states(), ["pending"])

    def test_text_nobody_saw_is_asked_after_exemption_is_paused(self):
        """免审设上的，关闭免审后到点先送审；人批准过原文的不受影响。"""
        self.exempt()
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            self.told("已设好")
            self.store.exemptions.set_paused(["g1"], True, "王经理")
            self.soon()
            self.wait_for(self.cards)
            card = json.dumps(self.cards()[0], ensure_ascii=False)
            self.assertIn("免审已暂停", card)
            self.assertIn("新年快乐！", card)
        self.assertEqual(self.group(), [])

    def test_approved_text_is_sent_even_if_exemption_is_paused(self):
        self.exempt()
        self.store.exemptions.set_paused(["g1"], True, "王经理")
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
            self.told("已设好")
            self.soon()
            self.wait_for(self.group)
        self.assertEqual((self.group(), len(self.cards())), (["新年快乐！"], 1))

    def test_other_exemptions_do_not_cover_timers(self):
        self.init(*MODEL, "--task-groups", "g1", "--exempt", "g1", "建任务", "--force")
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
        self.assertEqual((self.states(), len(self.cards())), (["pending"], 1))

    def test_resend_card_and_cli_list(self):
        with self.model(plan()), self.running_server(*self.SERVE) as post:
            self.ask(post, self.ASK)
        self.assertIn("审批卡片已私聊发给", self.run_cli("schedule", "request-approval", "1"))
        self.assertTrue(self.store.approvals.requested(KIND_TIMER, self.timers()[0]["id"]))
        self.store.timers.decide(self.timers()[0]["id"], True, "王经理")
        self.assertIn("到点照发：新年快乐！", self.run_cli("schedule", "list"))
        self.assertIn("不导出", self.run_cli("export", "--out", str(self.dir / "out.md"), code=1))


if __name__ == "__main__":
    unittest.main()
