"""免逐条审批：授权、条件、上限、暂停、汇总，以及不该免的仍要批准。飞书与模型均为本地模拟。"""
import json
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_booking  # noqa: E402
import test_tasking  # noqa: E402
import test_writing  # noqa: E402
from open_ai_coworker import feishu  # noqa: E402
from open_ai_coworker.abilities import Service, abilities  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.cli import _exempter, _tasking  # noqa: E402
from open_ai_coworker.drafts import EXEMPT  # noqa: E402
from open_ai_coworker.exemption_rules import GROUP_DAILY, KINDS, NAMES, PERSON_DAILY, objection, parse_kinds  # noqa: E402
from open_ai_coworker.exemptions import Exempter, parse_command  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_exemption  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from test_documents import GUIDE, MODEL, PLAN, docs, profile  # noqa: E402

ALL = {"exemptions": {"g1": list(KINDS)}, "task_groups": ["g1"], "meeting_groups": ["g1"]}


def full(**change):
    return profile(docs(("需求表", PLAN, ["g1"], ["g1"])), **{**ALL, **change})


class GrantTest(unittest.TestCase):
    def test_off_by_default_and_round_trip(self):
        self.assertNotIn("exemptions", profile().to_dict())  # 升级前发出的入职卡片不作废
        granted = full()
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(granted.to_dict()))), granted)
        for kind in KINDS:
            self.assertFalse(authorize_exemption(Onboarding(profile(), status=ACTIVE), "g1", kind).allowed)
            self.assertTrue(authorize_exemption(Onboarding(granted, status=ACTIVE), "g1", kind, None).allowed, kind)
            self.assertFalse(authorize_exemption(Onboarding(granted), "g1", kind).allowed)  # 没通过入职审批
            self.assertFalse(authorize_exemption(Onboarding(granted, status=ACTIVE), "g2", kind).allowed)

    def test_rules(self):
        for change in (
            {"sensitive_groups": ["g1"], "allow_sensitive_model": True, "task_groups": [], "meeting_groups": [],
             "exemptions": {"g1": ["schedule"]}, "documents": []},
            {"exemptions": {"g-out": ["schedule"]}}, {"exemptions": {"g-read": ["schedule"]}},
            {"exemptions": {"g2": ["todo"]}}, {"exemptions": {"g2": ["reminder"]}}, {"exemptions": {"g2": ["meeting"]}},
            {"exemptions": {"g2": ["write"]}}, {"exemptions": {"g1": ["memory"]}}, {"exemptions": ["g1"]},
            {"task_groups": []},
        ):
            with self.subTest(change), self.assertRaises(ValueError):
                profile(**{"documents": docs(("需求表", PLAN, ["g1"], ["g1"])), **ALL, **change})
        self.assertEqual(profile(exemptions={"g1": []}).exemptions, {})

    def test_card_says_what_and_how_many(self):
        shown = "\n".join(_profile_lines(full()))
        for name in NAMES.values():
            self.assertIn(name, shown)
        for kind, limit in {**GROUP_DAILY}.items():
            self.assertIn(f"{NAMES[kind]} {limit} 次", shown)
        self.assertIn("关闭免审", shown)
        self.assertNotIn("免审", "\n".join(_profile_lines(profile())))

    def test_abilities_are_honest(self):
        def text(p):
            schedules = [{"group_id": "g1", "enabled": True, "name": "晨报", "days": [1], "time": "09:00"}]
            return {a.name: a.usage for a in abilities(
                Onboarding(p, status=ACTIVE), "g1", p.model_host, p.model_name, False, Service(True, schedules))}

        before, after = text(full(exemptions={})), text(full())
        for name in ("往登记的资料里写内容", "建飞书任务并跟进", "查忙闲、约会议", "按时起草消息"):
            self.assertNotIn("免审", before[name])
            self.assertIn("符合免审条件的直接办", after[name])
        self.assertNotIn("免审", after["记住团队的规则、方法和事实"])

    def test_parse(self):
        self.assertEqual(parse_kinds("约会议，建任务"), ["meeting", "todo"])
        self.assertEqual(parse_kinds("全部"), list(KINDS))
        self.assertEqual(parse_kinds(""), [])
        with self.assertRaises(ValueError):
            parse_kinds("建任务,记住")
        for said, expected in {"免审": ("show", 0), "免审记录": ("show", 0), "关闭免审": ("pause", 0),
                               "关闭免审 2。": ("pause", 2), "恢复免审1": ("resume", 1), "怎么关闭免审": None,
                               "免审是什么": None, "": None}.items():
            self.assertEqual(parse_command(said), expected, said)


class ObjectionTest(unittest.TestCase):
    def test_todo(self):
        good = {"own_words": True, "similar": []}
        self.assertEqual(objection("todo", good), "")
        self.assertTrue(objection("todo", {"similar": []}))
        self.assertTrue(objection("todo", {**good, "similar": ["任务 1「x」"]}))

    def test_meeting(self):
        person = {"open_id": "ou_a", "name": "赵一"}
        good = {"own_words": True, "action": "create", "guests": [], "attendees": [person] * 2, "busy": [],
                "unseen": [], "notes": [], "requester_open_id": "ou_a"}
        self.assertEqual(objection("meeting", good), "")
        for change in ({"own_words": False}, {"guests": [person]}, {"attendees": [person] * 11}, {"busy": [person]},
                       {"unseen": [person]}, {"notes": ["注意：x"]}):
            self.assertTrue(objection("meeting", {**good, **change}), change)
        cancel = {**good, "action": "cancel", "own_words": False}
        self.assertEqual(objection("meeting", cancel, {"requester_open_id": "ou_a"}), "")
        self.assertTrue(objection("meeting", cancel, {"requester_open_id": "ou_li"}))

    def test_write(self):
        row = {"own_words": True, "action": "add_record", "content": "", "request": "更新「表」：周报 模板，工时 3，下周三",
               "values": {"需求": "周报模板", "工时": 3, "截止": 1767800000000, "上线": True},
               "cells": [{"name": "需求", "after": "周报模板"}, {"name": "工时", "after": "3"},
                         {"name": "截止", "after": "2026-01-07"}, {"name": "上线", "after": "是"}]}
        self.assertEqual(objection("write", row), "")
        self.assertTrue(objection("write", {**row, "action": "update_record"}))
        self.assertIn("需求", objection("write", {**row, "values": {"需求": "别的事"}}))
        self.assertIn("标签", objection("write", {
            **row, "values": {"标签": ["周报", "乙"]}, "cells": [{"name": "标签", "after": "周报、乙"}]}))
        append = {"own_words": True, "action": "append", "request": "写入「纪要」：定了三件事", "values": {}, "cells": []}
        self.assertEqual(objection("write", {**append, "content": "定了三件事"}), "")
        self.assertTrue(objection("write", {**append, "content": "定了三件事，由李小明负责"}))

    def test_schedule(self):
        good = {"run_id": "schedule-1", "content": "早上好", "about": []}
        self.assertEqual(objection("schedule", good), "")
        for change in ({"run_id": ""}, {"about": ["om_1"]}, {"content": "看 https://x.example.com"},
                       {"allow_mentions": True}, {"todo": {"id": "1"}}):
            self.assertTrue(objection("schedule", {**good, **change}), change)


class EndToEndTest(test_booking.EndToEndTest):
    # 只借用准备工作，不重跑父类的用例
    locals().update({name: None for name in dir(test_booking.EndToEndTest) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.drive = test_writing.FakeDrive()
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if any(part in url for part in ("/docx/", "/bitable/")):
                return self.drive(method, url, headers, body)
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.grant()

    def grant(self, kinds="全部", *extra):
        self.init(*MODEL, "--task-groups", "g1", "--meeting-groups", "g1", "--document", "需求表", PLAN, "g1",
                  "--document", "周会纪要", GUIDE, "g1", "--allow-write", "需求表", "g1",
                  "--allow-write", "周会纪要", "g1", "--exempt", "g1", kinds, "--force", *extra)

    def tell(self, post, said, sender="ou_wang"):
        """私聊机器人，返回答复。"""
        told = len(self.private(sender))
        event = self.event(said, mention="ou_x", chat="oc_p2p", message_id=f"om_p{time.monotonic_ns()}")
        event["event"]["message"].update(chat_type="p2p", mentions=[])
        event["event"]["sender"]["sender_id"]["open_id"] = sender
        post("", payload=event)
        self.wait_for(lambda: len(self.private(sender)) > told)
        return self.private(sender)[-1]

    def log(self):
        return (self.dir / "audit.jsonl").read_text(encoding="utf-8")

    def why(self):
        card = json.dumps(self.cards()[-1], ensure_ascii=False)
        self.assertIn("这个群开了免审，但这一条仍要你批准", card)
        return card

    # ---- 直接办 ----

    def test_task_created_without_asking(self):
        with self.model(test_tasking.plan()), self.running_server("--auto-draft") as post:
            self.ask(post, test_tasking.ASK)
        todo, = self.todos()
        self.assertEqual((todo["status"], todo["decided_by"], len(self.feishu.creates)), ("open", EXEMPT, 1))
        self.assertEqual((self.cards(), self.private("ou_wang")), ([], []))
        self.assertIn("已建到飞书里", self.private("ou_a")[-1])
        for action in ("exempt.release", "todo.approve", "todo.create"):
            self.assertIn(action, self.log())

    def test_replied_message_counts_as_pointed_at(self):
        with self.model(test_tasking.plan(依据=[1], 期限原话="下周三")), self.running_server("--auto-draft") as post:
            self.say(post, "无关的闲聊", sender="ou_w1", message_id="om_x", mention="ou_x")
            self.say(post, "接口文档我下周三前给大家", sender="ou_li", message_id="om_0", mention="ou_x")
            self.ask(post, "@_user_1 把这个建成任务", reply_to="om_0")
        self.assertEqual(len(self.feishu.creates), 1)
        self.assertNotIn("无关的闲聊", json.dumps(json.loads(self.calls[-1][2]), ensure_ascii=False))

    def test_meeting_booked_moved_and_cancelled_by_the_same_person(self):
        with self.model(test_booking.plan(), test_booking.moved()), self.running_server("--auto-draft") as post:
            self.ask(post, test_booking.ASK)
            self.assertEqual(self.states(), ["open"])
            self.ask(post, "@_user_1 会议 1 改到下午三点", message_id="om_2")
            self.assertEqual(self.states(), ["open", "done"])
            self.ask(post, "@_user_1 会议 1 取消", sender="ou_li", message_id="om_3")  # 参会人，不是约会的人
            self.assertIn("不是由约这个会的人提出", self.why())
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_4")
        self.assertEqual(self.items()[0]["status"], "cancelled")
        self.assertEqual(len(self.cards()), 1)

    def test_rows_and_paragraphs_added_but_changes_still_ask(self):
        with self.model('{"操作": "新增", "字段": {"需求": "周报模板", "状态": "进行中"}}', '{"操作": "追加", "内容": "定了三件事"}',
                        '{"操作": "更新", "编号": "1", "字段": {"状态": "完成"}}'), \
                self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 在「需求表」里新增一条：周报模板，进行中")
            self.ask(post, "@_user_1 写入「周会纪要」：定了三件事", message_id="om_2")
            self.assertEqual((len(self.drive.writes), self.cards()), (2, []))
            self.ask(post, "@_user_1 更新「需求表」：登录改版的状态改成完成", message_id="om_3")
            self.assertIn("要改资料里已有的内容", self.why())
        self.assertEqual(len(self.drive.writes), 2)
        self.assertEqual([c["status"] for c in self.store.changes.list()], ["done", "done", "pending"])

    # ---- 仍要批准 ----

    def test_needs_other_messages_so_asks(self):
        """群里别的消息可能在诱导它：用到了就不免。"""
        with self.model('{"操作": "不建", "原因": "没有负责人"}', test_tasking.plan(依据=[1])), \
                self.running_server("--auto-draft") as post:
            self.say(post, "李小明下周交接口文档", sender="ou_w1", message_id="om_0", mention="ou_x")
            self.ask(post, "@_user_1 把上面说的建成任务")
            first, second = (json.loads(json.loads(call[2])["messages"][1]["content"]) for call in self.calls)
            self.assertEqual((first["群消息"], len(second["群消息"])), ([], 1))
            self.assertIn("要参考群里其他消息", self.why())
            self.assertEqual(self.feishu.creates, [])
            self.decide(post, self.cards()[-1])  # 照旧可以批准
        self.assertEqual(len(self.feishu.creates), 1)

    def test_other_kinds_and_groups_still_ask(self):
        self.grant("约会议")
        with self.model(test_tasking.plan()), self.running_server("--auto-draft") as post:
            self.ask(post, test_tasking.ASK)
        self.assertEqual((len(self.cards()), self.feishu.creates), (1, []))
        self.assertNotIn("免审", json.dumps(self.cards(), ensure_ascii=False))

    def test_outsiders_in_group_or_unknown_means_ask(self):
        with self.model(*[test_tasking.plan(标题=f"第{n}件") for n in range(3)]), \
                self.running_server("--auto-draft") as post:
            self.calendar.external = True  # 档案没标，但飞书说有外部人员
            self.ask(post, test_tasking.ASK, message_id="om_1")
            self.assertIn("外部人员", self.why())
            self.calendar.external = False
            with mock.patch.object(feishu.FeishuAdapter, "joined_chats", side_effect=feishu.FeishuError("x")):
                self.ask(post, test_tasking.ASK, message_id="om_2")
            self.assertIn("没能向飞书确认", self.why())
        self.assertEqual(self.feishu.creates, [])

    def test_daily_limits(self):
        count = PERSON_DAILY["todo"] + 1
        with self.model(*[test_tasking.plan(标题=f"第{n}件") for n in range(count)]), \
                self.running_server("--auto-draft") as post:
            for n in range(count):
                self.ask(post, test_tasking.ASK, message_id=f"om_{n}")
        self.assertEqual(len(self.feishu.creates), count - 1)
        self.assertIn(f"已满 {count - 1} 次", self.why())
        store, now = self.store.exemptions, time.time()
        for n in range(GROUP_DAILY["todo"] - count + 1):
            self.assertEqual(store.take("todo", "g1", f"ou_{n}", "x"), "")
        self.assertIn("这个群今天", store.take("todo", "g1", "ou_new", "x"))
        store._clock = lambda: now + 86400
        self.assertEqual(store.take("todo", "g1", "ou_a", "x"), "")

    # ---- 直属上级看和关 ----

    def test_supervisor_can_stop_at_once(self):
        with self.model(*[test_tasking.plan(标题=f"第{n}件") for n in range(3)]), \
                self.running_server("--auto-draft") as post:
            self.ask(post, test_tasking.ASK, message_id="om_1")
            shown = self.tell(post, "免审")
            self.assertIn("任务 1「第0件」给 李小明，赵一提出，还没办完", shown)
            self.assertIn("已关闭", self.tell(post, "关闭免审 1"))
            self.assertIn("（已关闭）", self.tell(post, "免审"))
            self.ask(post, test_tasking.ASK, message_id="om_2")
            self.assertIn("免审已暂停", self.why())
            self.assertEqual(len(self.feishu.creates), 1)
            self.assertIn("没有第 5 个", self.tell(post, "恢复免审 5"))
            self.tell(post, "恢复免审")
            self.ask(post, test_tasking.ASK, message_id="om_3")
        self.assertEqual(len(self.feishu.creates), 2)
        self.assertIn("exempt.pause", self.log())

    def test_stopped_after_release_but_before_doing(self):
        """放行之后、动手之前被关掉的，不再办。"""
        release = Exempter.release

        def release_then_stop(exempter, kind, target):
            result = release(exempter, kind, target)
            self.assertTrue(result.released, result.reason)
            exempter.store.set_paused(["g1"], True, "王经理")
            return result

        asks = {
            "todo": (test_tasking.plan(), test_tasking.ASK),
            "meeting": (test_booking.plan(), test_booking.ASK),
            "write": ('{"操作": "追加", "内容": "定了三件事"}', "@_user_1 写入「周会纪要」：定了三件事"),
        }
        with self.model(*[answer for answer, _ in asks.values()]), \
                mock.patch.object(Exempter, "release", release_then_stop), \
                self.running_server("--auto-draft") as post:
            for n, (kind, (_, said)) in enumerate(asks.items()):
                with self.subTest(kind):
                    self.store.exemptions.set_paused(["g1"], False, "王经理")
                    self.ask(post, said, message_id=f"om_{n}")
                    self.assertIn("免审刚被关闭", self.private("ou_a")[-1])
        self.assertEqual((self.feishu.creates, self.drive.writes), ([], []))
        self.assertEqual([items[0]["status"] for items in (
            self.todos(), self.items(), self.store.changes.list())], ["failed"] * 3)

    def test_others_cannot_stop_or_resume(self):
        self.store.exemptions.set_paused(["g1"], True, "王经理")
        with self.model("x"), self.running_server("--auto-draft") as post:
            event = self.event("恢复免审", mention="ou_x", chat="oc_p2p", message_id="om_p")
            event["event"]["message"].update(chat_type="p2p", mentions=[])
            post("", payload=event)
        self.assertEqual((self.store.exemptions.paused(), self.private("ou_a")), (["g1"], []))

    def exempter(self, told, delivered=True):
        def notify(person, text):
            told.append((person["open_id"], text))
            return delivered

        return _exempter(self.store, feishu.FeishuAdapter.from_env(), notify)

    def test_daily_report_once(self):
        with self.model(test_tasking.plan()), self.running_server("--auto-draft") as post:
            self.ask(post, test_tasking.ASK)
        told = []
        exempter = self.exempter(told)
        evening = (datetime.now() + timedelta(days=1)).replace(hour=18, minute=1).timestamp()
        exempter._clock = self.store.exemptions._clock = lambda: evening
        exempter.report()
        exempter.report()
        (open_id, text), = told
        self.assertEqual(open_id, "ou_wang")
        self.assertIn("任务 1「提交接口文档」给 李小明", text)
        # 没送达的下次再试
        self.store.exemptions.path.write_text(json.dumps(
            {**self.store.exemptions._load(), "reported_at": 0}), encoding="utf-8")
        exempter = self.exempter(told, delivered=False)
        exempter._clock = lambda: evening
        exempter.report()
        exempter.report()
        self.assertEqual((len(told), self.store.exemptions._load()["reported_at"]), (2, 0))

    # ---- 提醒和定时消息 ----

    def follower(self, now):
        self.now = now
        adapter = feishu.FeishuAdapter.from_env()

        def notify(person, text):
            adapter.send_private_text(person["open_id"], text)
            return True

        tasking = _tasking(self.store, adapter, Inbox(self.dir / "inbox.jsonl"), notify,
                           exempter=_exempter(self.store, adapter, notify))
        tasking._clock = self.store.todos._clock = lambda: self.now
        self.addCleanup(setattr, self.store.todos, "_clock", time.time)
        return tasking

    def test_reminder_sent_once_and_only_while_open(self):
        with self.model(test_tasking.plan()), self.running_server("--auto-draft") as post:
            self.ask(post, test_tasking.ASK)
        times = test_tasking.reminder_times(test_tasking.DUE)
        tasking = self.follower(times[0] + 60)
        for _ in range(3):
            tasking.step()
        text, = self.group()
        self.assertIn('<at user_id="ou_li">李小明</at>', text)
        draft, = self.store.drafts.list()
        self.assertEqual((draft["status"], draft["decided_by"], draft["sent_by"]), ("sent", EXEMPT, EXEMPT))
        self.store.exemptions.set_paused(["g1"], True, "王经理")
        self.now = times[1] + 60
        tasking.step()
        self.assertEqual((len(self.group()), self.store.drafts.list()[-1]["status"]), (1, "pending"))
        self.assertIn("免审已暂停", self.why())
        self.assertEqual(len(self.cards()), 1)

    def test_unconfirmed_reminder_is_reported(self):
        with self.model(test_tasking.plan()), self.running_server("--auto-draft") as post:
            self.ask(post, test_tasking.ASK)
        tasking = self.follower(test_tasking.reminder_times(test_tasking.DUE)[0] + 60)
        with mock.patch.object(feishu.FeishuAdapter, "send_text", side_effect=TimeoutError()):
            tasking.step()
        tasking.step()
        self.assertEqual(self.group(), [])
        self.assertIn("没能确认发出", self.private("ou_wang")[-1])

    def run_schedule(self, content, *args):
        self.grant(*args)
        for name in ("schedules.json", "jobs.json", "drafts.json"):
            (self.dir / name).unlink(missing_ok=True)
        self.run_cli("schedule", "add", "--name", "晨报", "--group", "g1", "--time", "00:00", "--prompt", "写晨报")
        path = self.dir / "schedules.json"
        tasks = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        tasks[0].update(time=f"{datetime.fromtimestamp(now):%H:%M}", handled_until=now - 120)
        path.write_text(json.dumps(tasks), encoding="utf-8")
        before = len(self.group()), len(self.cards())
        with self.model(content), self.running_server("--schedule", "--auto-draft"):
            self.wait_for(self.finished)
        return len(self.group()) - before[0], len(self.cards()) - before[1]

    def test_scheduled_message(self):
        self.assertEqual(self.run_schedule("早上好，今天有评审"), (1, 0))
        draft, = self.store.drafts.list()
        self.assertEqual((draft["status"], draft["decided_by"]), ("sent", EXEMPT))
        self.assertEqual(self.run_schedule("详见 https://x.example.com"), (0, 1))
        self.assertIn("正文里有链接", self.why())
        self.assertEqual(self.run_schedule("早上好", "建任务"), (0, 1))

    def test_morning_report_knows_what_was_done(self):
        """提了还没批准的不当成进展，已经免审办好的不当成待确认。"""
        with self.model('{"操作": "新增", "字段": {"需求": "周报模板", "状态": "进行中"}}',
                        '{"操作": "更新", "编号": "1", "字段": {"状态": "完成"}}', test_tasking.plan(),
                        '{"操作": "不写", "原因": "不明确"}'), \
                self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 在「需求表」里新增一条：周报模板，进行中")
            self.ask(post, "@_user_1 更新「需求表」：登录改版的状态改成完成", message_id="om_2")
            self.ask(post, test_tasking.ASK, message_id="om_3")
            self.ask(post, "@_user_1 更新「需求表」：那个改一下", message_id="om_4")
            self.say(post, "大家早", message_id="om_5", mention="ou_x")
        self.assertEqual([c["status"] for c in self.store.changes.list()], ["done", "pending"])
        self.assertEqual(self.run_schedule("早上好"), (1, 0))
        system, user = json.loads(self.calls[-1][2])["messages"]
        self.assertEqual([m.get("办理情况") for m in json.loads(user["content"])["近期消息"]],
                         ["已经写入", "还没写入，在等批准", "任务已建，还没办完", "没有写入", None])
        self.assertIn("已提出，还没生效", system["content"])

    # ---- 命令行 ----

    def test_handover(self):
        out = self.run_cli("handover", "--exempt", "g1", "建任务")
        self.assertIn("免逐条审批的群：", out)
        self.assertEqual(self.store.coworker.load().profile.exemptions, {"g1": ["todo"]})
        self.assertFalse(self.store.coworker.load().is_active)  # 重新走两道入职审批
        self.assertIn("功能", self.run_cli("handover", "--task-groups", "", code=1))
        self.run_cli("handover", "--task-groups", "", "--exempt", "g1", "")
        self.assertEqual(self.store.coworker.load().profile.exemptions, {})
        self.assertIn("不能免审", self.run_cli("handover", "--exempt", "g1", "记住", code=1))


if __name__ == "__main__":
    unittest.main()
