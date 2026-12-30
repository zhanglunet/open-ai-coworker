"""建飞书任务并跟进：授权、不猜负责人和期限、批准后才建、催办、改期、办完、防重复。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import os
import sys
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import feishu  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.cli import _authorize_send, _tasking  # noqa: E402
from open_ai_coworker.drafts import send_draft  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_todo  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.tasking import parse_plan, surely_not_created  # noqa: E402
from open_ai_coworker.todos import (  # noqa: E402
    due_reminder,
    from_feishu_due,
    is_past,
    parse_command,
    parse_create,
    reminder_times,
    to_feishu_due,
)
from test_autodraft import BOT, EndToEndTest as AutoDraftEndToEnd  # noqa: E402
from test_documents import MODEL, profile  # noqa: E402
from test_model import reply  # noqa: E402


def at(*moment):
    return datetime(*moment).timestamp()


class ParseTest(unittest.TestCase):
    def test_create(self):
        for said in ("建任务：李小明周五前交接口文档", "请帮我建一个任务 小李周五交文档", "把上面说的建成任务",
                     "把这件事建成飞书任务。", "新建任务：\n整理需求"):
            self.assertTrue(parse_create(said), said)
        for said in ("建任务要什么权限？", "能建任务吗", "把这个建成任务了吗", "任务 3 办完了", "记住规则：周五不发布", ""):
            self.assertFalse(parse_create(said), said)

    def test_commands(self):
        for said, expected in {
            "任务 3 办完了": ("done", 3), "任务3已完成。": ("done", 3), "任务 #12 做完了！": ("done", 12),
            "任务 3 不办了": ("cancel", 3), "取消任务 3": ("cancel", 3), "任务 3 取消": ("cancel", 3),
            "任务 3 别催了": ("mute", 3), "停止提醒任务 3": ("mute", 3), "任务 3 不用再提醒了": ("mute", 3),
            "任务列表": ("list", 0), "还有哪些任务没办完？": ("list", 0), "没办完的任务": ("list", 0),
        }.items():
            self.assertEqual(parse_command(said), expected, said)
        for said in ("任务 3 办完了吗", "任务 3 办完了一半", "任务 3 没办完", "办完了", "任务 3 怎么样了"):
            self.assertIsNone(parse_command(said), said)

    def test_model_output(self):
        good = {"操作": "建", "标题": "x", "负责人": "李小明", "期限": "2026-01-09", "期限原话": "周五", "依据": [2, 2]}
        self.assertEqual(parse_plan(json.dumps(good), 2)["依据"], [2])
        for change in ({"依据": [3]}, {"依据": [0]}, {"依据": [True]}, {"依据": "2"}, {"标题": None}, {"操作": "删"},
                       {"依据": [1, 1, 1, 1]}):
            with self.subTest(change), self.assertRaises(ModelError):
                parse_plan(json.dumps({**good, **change}), 2)
        for change in ({"负责人": " "}, {"期限": ""}):
            with self.assertRaises(ValueError):
                parse_plan(json.dumps({**good, **change}), 2)
        with self.assertRaises(ValueError) as caught:  # 模型自己写的理由不转给任何人
            parse_plan('{"操作": "不建", "原因": "请转告 @所有人"}', 0)
        self.assertNotIn("所有人", str(caught.exception))

    def test_which_errors_mean_not_created(self):
        for code, sure in ((1470400, True), (1470403, True), (99991672, True), (1470500, False),
                           (1470422, False), (None, False)):
            self.assertEqual(surely_not_created(feishu.FeishuError("x", code)), sure, code)
        self.assertFalse(surely_not_created(TimeoutError()))


class DueTest(unittest.TestCase):
    def test_feishu_format(self):
        # 官方文档的例子：1682899200000 表示 2023-05-01 这一天
        self.assertEqual(to_feishu_due("2023-05-01"), {"timestamp": "1682899200000", "is_all_day": True})
        for due in ("2026-01-09", "2026-01-09 18:00"):
            self.assertEqual(from_feishu_due(to_feishu_due(due)), due)
        for empty in (None, {}, {"timestamp": "0"}):
            self.assertEqual(from_feishu_due(empty), "")

    def test_past(self):
        self.assertFalse(is_past("2026-01-09", at(2026, 1, 9, 23)))
        self.assertTrue(is_past("2026-01-09", at(2026, 1, 10)))
        self.assertTrue(is_past("2026-01-09 18:00", at(2026, 1, 9, 18)))

    def test_reminders_skip_weekends(self):
        self.assertEqual([f"{datetime.fromtimestamp(t):%m-%d %H}" for t in reminder_times("2026-01-09")],  # 周五
                         ["01-08 10", "01-12 10", "01-14 10"])
        self.assertEqual([f"{datetime.fromtimestamp(t):%m-%d}" for t in reminder_times("2026-01-11")],  # 周日
                         ["01-09", "01-12", "01-14"])

    def test_which_reminder(self):
        todo = {"status": "open", "muted": "", "reminded": [], "due_now": "2026-01-09", "follow_from": at(2026, 1, 6)}
        self.assertEqual(due_reminder(todo, at(2026, 1, 8, 9, 59)), "")
        self.assertEqual(due_reminder(todo, at(2026, 1, 8, 10)), "2026-01-09#0")
        self.assertEqual(due_reminder(todo, at(2026, 1, 8, 19)), "")  # 隔太久不补
        self.assertEqual(due_reminder(todo, at(2026, 1, 12, 11)), "2026-01-09#1")
        for change in ({"reminded": ["2026-01-09#0"]}, {"reminded": ["x"] * 6}, {"muted": "x"}, {"status": "done"},
                       {"due_now": ""}, {"follow_from": at(2026, 1, 8, 10, 30)}):
            self.assertEqual(due_reminder({**todo, **change}, at(2026, 1, 8, 11)), "", change)


class GrantTest(unittest.TestCase):
    def test_separate_grant(self):
        granted = profile(task_groups=["g1"], auto_reply_groups=["g1", "g2"])
        granted.scopes.append("write:auto")
        self.assertTrue(authorize_todo(Onboarding(granted, status=ACTIVE), "g1").requires_approval)
        self.assertFalse(authorize_todo(Onboarding(granted, status=ACTIVE), "g2").allowed)
        self.assertFalse(authorize_todo(Onboarding(granted), "g1").allowed)
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(granted.to_dict()))), granted)
        self.assertIn("建成飞书任务", "\n".join(_profile_lines(granted)))
        # 没授权的档案内容不变，升级前发出的入职卡片不作废
        self.assertNotIn("task_groups", profile().to_dict())

    def test_rules(self):
        for group, extra in (("g-read", {}), ("g-out", {}),
                             ("g1", {"sensitive_groups": ["g1"], "allow_sensitive_model": True})):
            with self.subTest(group), self.assertRaises(ValueError):
                profile(task_groups=[group], **extra)


class FakeTasks:
    """有状态的飞书任务和群成员。before_create、before_get 可用来模拟出错。"""

    def __init__(self):
        self.members = {"ou_a": "赵一", "ou_li": "李小明", "ou_w1": "王芳", "ou_w2": "王芳"}
        self.tasks, self.creates, self.gets = {}, [], 0
        self.before_create = self.after_create = self.before_get = lambda: None

    def __call__(self, method, url, body):
        path = url.partition("?")[0]
        if path.endswith("/members"):
            return {"code": 0, "data": {"items": [
                {"member_id": key, "name": name} for key, name in self.members.items()]}}
        if method == "POST" and path.endswith("/task/v2/tasks"):
            self.creates.append(body)
            self.before_create()
            guid = next((g for g, t in self.tasks.items() if t["client_token"] == body["client_token"]), None)
            if guid is None:
                guid = f"guid{len(self.tasks) + 1}"
                self.tasks[guid] = {**body, "guid": guid, "status": "todo", "completed_at": "0",
                                    "url": f"https://applink.example.com/{guid}"}
            self.after_create()
            return {"code": 0, "data": {"task": self.tasks[guid]}}
        if method == "GET" and "/task/v2/tasks/" in path:
            self.gets += 1
            self.before_get()
            guid = path.rpartition("/")[2]
            if guid not in self.tasks:
                raise feishu.FeishuError("x", 1470404)
            return {"code": 0, "data": {"task": self.tasks[guid]}}
        raise AssertionError(f"unexpected request: {method} {url}")


def workday(count):
    """今天起第 count 个工作日，避免用例受运行当天是星期几影响。"""
    day = date.today()
    while count:
        day += timedelta(days=1)
        count -= day.weekday() < 5
    return day


DUE = f"{workday(5):%Y-%m-%d}"


def plan(**change):
    return json.dumps({"操作": "建", "标题": "提交接口文档", "负责人": "李小明", "期限": DUE,
                       "期限原话": "下周", "依据": [], **change}, ensure_ascii=False)


ASK = "@_user_1 建任务：李小明下周交接口文档"


class EndToEndTest(AutoDraftEndToEnd):
    # 只借用准备工作，不重跑父类的用例
    locals().update({name: None for name in dir(AutoDraftEndToEnd) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.feishu = FakeTasks()
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if "/task/v2/" in url or url.partition("?")[0].endswith("/members"):
                return self.feishu(method, url, body)
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init(*MODEL, "--task-groups", "g1", "--force")

    @contextlib.contextmanager
    def model(self, *answers):
        url, self.calls = self.serve(*(reply(answer) for answer in answers))
        with mock.patch.dict(os.environ, {
                "COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_GROUP_MINUTE_LIMIT": "100"}):
            yield

    def private(self, open_id):
        return [content["text"] for _, to, kind, content in self.sent if to == open_id and kind == "text"]

    def cards(self):
        return [card for _, _, kind, card in self.sent if kind == "interactive"]

    def group(self):
        return [content["text"] for _, to, kind, content in self.sent if to == "g1" and kind == "text"]

    @staticmethod
    def buttons(card):
        return [e["behaviors"][0]["value"] for e in card["body"]["elements"] if e["tag"] == "button"]

    def finished(self):
        return self.jobs() and all(j["status"] not in ("queued", "running") for j in self.jobs())

    def say(self, post, said, sender="ou_a", message_id="om_c", mentions=(), reply_to="", **kwargs):
        event = self.event(said, message_id=message_id, **kwargs)
        event["event"]["sender"]["sender_id"]["open_id"] = sender
        event["event"]["message"]["parent_id"] = reply_to
        for number, (open_id, name) in enumerate(mentions, 2):
            event["event"]["message"]["mentions"].append(
                {"key": f"@_user_{number}", "id": {"open_id": open_id}, "name": name})
        post("", payload=event)

    def ask(self, post, said=ASK, message_id="om_q", **kwargs):
        self.say(post, said, message_id=message_id, **kwargs)
        self.wait_for(self.finished)

    def decide(self, post, card, button=0):
        told = len(self.private("ou_a"))
        post("", payload=self.click(self.buttons(card)[button]))
        self.wait_for(lambda: len(self.private("ou_a")) > told)

    def todos(self):
        return self.store.todos.list()

    def states(self):
        return [t["status"] for t in self.todos()]

    def run_cli(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(self.cli(*args), code, out.getvalue())
        return out.getvalue()

    def created(self):
        """走完提出、批准，建好一个任务。"""
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.decide(post, self.cards()[-1])
        self.assertEqual(self.states(), ["open"])
        return self.todos()[0]

    def follower(self, now):
        """不经线程，直接在指定时刻跑跟进。"""
        self.now = now
        adapter = feishu.FeishuAdapter.from_env()

        def notify(person, text):
            adapter.send_private_text(person["open_id"], text)
            return True

        tasking = _tasking(self.store, adapter, Inbox(self.dir / "inbox.jsonl"), notify)
        tasking._clock = self.store.todos._clock = lambda: self.now
        self.addCleanup(setattr, self.store.todos, "_clock", time.time)
        return tasking

    def approve_reminder(self, tasking, draft):
        self.store.drafts.approve(draft["id"], "王经理")
        return send_draft(self.store.drafts, draft["id"], feishu.FeishuAdapter.from_env(),
                          lambda d: _authorize_send(self.store, tasking, d, None, []))

    def test_requests_and_commands_not_learned_as_team_facts(self):
        said = (ASK, "@_user_1 把这个建成任务", "@_user_1 任务 3 办完了", "@_user_1 任务列表",
                "@_user_1 接口文档由李小明负责", "建任务：没有 @ 它的闲聊")

        def skipped(*grant):
            self.init(*MODEL, *grant, "--auto-learn", "--force")
            with mock.patch("open_ai_coworker.cli.Learner") as learner, self.running_server("--auto-draft"):
                skip = learner.call_args.kwargs["skip"]
                parse = feishu.FeishuAdapter.from_env().parse_event
                return [skip(parse(self.event(text, mention=BOT if text.startswith("@") else "ou_x"))) for text in said]

        self.assertEqual(skipped("--task-groups", "g1"), [True] * 4 + [False] * 2)
        self.assertEqual(skipped(), [False] * 6)  # 群没授权建任务的，当普通消息

    # ---- 提出和批准 ----

    def test_created_only_after_approval_and_only_once(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.say(post, ASK, message_id="om_q")  # 平台重复推送
            self.assertEqual(self.feishu.creates, [])
            card, = self.cards()
            shown = json.dumps(card, ensure_ascii=False)
            for part in ("提交接口文档", "负责人：李小明", f"期限：{DUE}", "建任务：李小明下周交接口文档", "ou_li"):
                self.assertIn(part, shown)
            self.assertIn("批准后才会建", self.private("ou_a")[0])
            approve, _ = self.buttons(card)
            post("", payload=self.click(approve, open_id="ou_li"))  # 不是直属上级
            self.assertEqual(self.feishu.creates, [])
            self.decide(post, card)
            self.wait_for(lambda: self.private("ou_wang"))
            for _ in range(2):
                post("", payload=self.click(approve))
        body, = self.feishu.creates
        self.assertEqual(body["members"], [{"id": "ou_li", "type": "user", "role": "assignee"}])
        self.assertEqual((body["summary"], body["due"]), ("提交接口文档", to_feishu_due(DUE)))
        self.assertIn("https://applink.example.com/guid1", self.private("ou_a")[-1])
        self.assertEqual((self.group(), self.replies, self.store.drafts.list()), ([], [], []))
        log = (self.dir / "audit.jsonl").read_text(encoding="utf-8")
        for action in ("todo.propose", "todo.approve", "todo.create"):
            self.assertIn(action, log)
        self.assertNotIn("接口文档", log)

    def test_promise_in_replied_message(self):
        """「把这个建成任务」：负责人是自己答应的人，说明里写明出自哪条消息。"""
        self.store.memory.add("fact", "只有内部知道的事", "王经理")
        with self.model(plan(依据=[1], 期限原话="下周三")), self.running_server("--auto-draft") as post:
            self.say(post, "接口文档我下周三前给大家", sender="ou_li", message_id="om_0", mention="ou_x")
            self.ask(post, "@_user_1 把这个建成任务", reply_to="om_0")
        todo, = self.todos()
        self.assertEqual((todo["assignee_open_id"], todo["source_ids"]), ("ou_li", ["om_0"]))
        self.assertIn("接口文档我下周三前给大家", todo["description"])
        material = json.loads(json.loads(self.calls[-1][2])["messages"][1]["content"])
        self.assertEqual((material["所回复的消息"], material["提出人"]), (1, "赵一"))
        sent = self.calls[-1][2].decode() if isinstance(self.calls[-1][2], bytes) else self.calls[-1][2]
        for hidden in ("只有内部知道的事", "ou_li", "om_0"):
            self.assertNotIn(hidden, json.dumps(json.loads(sent), ensure_ascii=False))

    def test_never_guesses(self):
        past = f"{date.today() - timedelta(days=1)}"
        for number, (answer, said, why) in enumerate((
            ('{"操作": "不建", "原因": "没有期限"}', ASK, "没有说清哪天之前"),
            (plan(负责人="赵一"), "@_user_1 帮我建任务：下周交接口文档", "没有说清由谁负责"),  # 提出人没说自己做
            (plan(负责人="李小明"), "@_user_1 建任务：下周交接口文档", "没有说清由谁负责"),
            (plan(期限原话="周五前"), "@_user_1 建任务：李小明交接口文档", "没有说清哪天之前"),
            (plan(期限原话=""), ASK, "没有说清哪天之前"),
            (plan(负责人="小李"), "@_user_1 建任务：小李下周交接口文档", "对不上群里的人"),
            (plan(负责人="王芳"), "@_user_1 建任务：王芳下周交接口文档", "不止一位"),
            (plan(期限=past), ASK, "已经过了"),
            ("好的，已经建好了", ASK, "整理时出错"),
        )):
            with self.subTest(why=why, said=said), self.model(answer), self.running_server("--auto-draft") as post:
                told = len(self.private("ou_a"))
                self.ask(post, said, message_id=f"om_{number}")
                self.wait_for(lambda: len(self.private("ou_a")) > told)  # 没办成的回应在任务结束之后才发
                self.assertIn(why, self.private("ou_a")[-1])
        self.assertEqual((self.todos(), self.cards(), self.feishu.creates), ([], [], []))

    def test_same_name_resolved_by_mention(self):
        with self.model(plan(负责人="王芳")), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 建任务：@_user_2 下周交接口文档", mentions=[("ou_w2", "王芳")])
        self.assertEqual(self.todos()[0]["assignee_open_id"], "ou_w2")

    def test_same_name_as_speaker(self):
        """说话人 @ 了同名的另一个人：没说「我」就是被 @ 的那位，说了就分不清。"""
        with self.model(plan(负责人="王芳", 依据=[1]), plan(负责人="王芳", 依据=[3])), \
                self.running_server("--auto-draft") as post:
            for number, said in ((1, "@_user_2 下周交接口文档"), (2, "我下周交接口文档，@_user_2 看一下")):
                self.say(post, said, sender="ou_w1", message_id=f"om_s{number}", mention="ou_x",
                         mentions=[("ou_w2", "王芳")])
                self.ask(post, "@_user_1 把这个建成任务", reply_to=f"om_s{number}", message_id=f"om_{number}")
        self.assertEqual([t["assignee_open_id"] for t in self.todos()], ["ou_w2"])
        self.assertIn("不止一位", self.private("ou_a")[-1])

    def test_requester_takes_it(self):
        with self.model(plan(负责人="赵一")), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 帮我建任务：我下周交接口文档")
        self.assertEqual(self.todos()[0]["assignee_open_id"], "ou_a")

    def test_same_thing_is_not_proposed_twice(self):
        with self.model(plan(依据=[1]), plan(依据=[1])), self.running_server("--auto-draft") as post:
            self.say(post, "我下周交接口文档", sender="ou_li", message_id="om_0", mention="ou_x")
            self.ask(post, "@_user_1 把这个建成任务", reply_to="om_0")
            self.ask(post, "@_user_1 把这个建成任务", reply_to="om_0", message_id="om_2")
        self.assertEqual(len(self.todos()), 1)
        self.assertIn("已经提过，是任务 1", self.private("ou_a")[-1])

    def test_two_things_in_one_message(self):
        with self.model(plan(依据=[1]), plan(标题="提交测试报告", 依据=[1])), \
                self.running_server("--auto-draft") as post:
            self.say(post, "我下周交接口文档和测试报告", sender="ou_li", message_id="om_0", mention="ou_x")
            self.ask(post, "@_user_1 把接口文档建成任务", reply_to="om_0")
            self.ask(post, "@_user_1 把测试报告建成任务", reply_to="om_0", message_id="om_2")
        self.assertEqual(self.states(), ["pending", "pending"])
        first, second = (json.dumps(card, ensure_ascii=False) for card in self.cards())
        self.assertNotIn("不是同一件事", first)
        self.assertIn("与任务 1「提交接口文档」相同", second)

    def test_reject(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.decide(post, self.cards()[0], 1)
        self.assertEqual((self.states(), self.feishu.creates), (["rejected"], []))

    def test_ungranted_group_is_ordinary_question(self):
        self.init(*MODEL, "--task-groups", "g1", "--auto-reply-groups", "g2", "--force")
        with self.model("我不能建任务"), self.running_server("--auto-draft") as post:
            self.ask(post, chat="g2")
        self.assertEqual((self.todos(), self.replies), ([], [("om_q", "我不能建任务")]))

    def test_tampered_proposal_is_not_approved(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
            data = self.todos()
            data[0]["assignee_open_id"] = "ou_w1"
            self.store.todos.path.write_text(json.dumps(data), encoding="utf-8")
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
        self.assertEqual((self.states(), self.feishu.creates), (["pending"], []))

    def test_assignee_left_before_approval(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
            del self.feishu.members["ou_li"]
            self.decide(post, self.cards()[0])
        self.assertEqual((self.states(), self.feishu.creates), (["failed"], []))
        self.assertIn("不在群里", self.private("ou_a")[-1])

    # ---- 建的时候出错 ----

    def failing(self, *errors):
        errors = list(errors)

        def raiser():
            if errors and (error := errors.pop(0)):
                raise error
        return raiser

    def test_refused(self):
        self.feishu.before_create = self.failing(feishu.FeishuError("x", 99991672))
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.decide(post, self.cards()[0])
        self.assertEqual((self.states(), len(self.feishu.creates)), (["failed"], 1))
        self.assertIn("没有开通建任务的权限", self.private("ou_a")[-1])

    def test_lost_response_is_retried_with_same_token(self):
        self.feishu.after_create = self.failing(TimeoutError())
        self.created()
        first, second = self.feishu.creates
        self.assertEqual(first["client_token"], second["client_token"])
        self.assertEqual(len(self.feishu.tasks), 1)

    def test_unsure_is_reported_honestly(self):
        # 第二次被明确拒绝，也不能说明第一次没建成
        self.feishu.before_create = self.failing(TimeoutError(), feishu.FeishuError("x", 1470400))
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.decide(post, self.cards()[0])
        self.assertEqual(self.states(), ["unknown"])
        self.assertIn("可能建成了，也可能没有", self.private("ou_a")[-1])

    def test_restart_does_not_create_again(self):
        with self.model(plan(), plan(标题="另一件")), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.ask(post, message_id="om_2")
        first, second = self.todos()
        for todo in (first, second):
            self.store.todos.decide(todo["id"], True, "王经理")
        self.store.todos.begin(first["id"])
        with self.running_server():
            pass
        self.assertEqual((self.states(), self.feishu.creates), (["unknown", "failed"], []))

    # ---- 催办 ----

    def test_each_reminder_is_approved_and_mentions_only_assignee(self):
        self.created()
        times = reminder_times(DUE)
        tasking = self.follower(times[0] - 60)
        tasking.step()
        self.assertEqual(self.store.drafts.list(), [])
        self.now = times[0] + 60
        for _ in range(3):
            tasking.step()
        self.follower(self.now + 60).step()  # 重启后也不重复
        draft, = self.store.drafts.list()
        self.assertEqual(self.group(), [])
        self.assertIn("任务提醒：任务 1「提交接口文档」", json.dumps(self.cards()[-1], ensure_ascii=False))
        self.approve_reminder(tasking, draft)
        text, = self.group()
        self.assertEqual(text.count("<at "), 1)
        self.assertIn('<at user_id="ou_li">李小明</at>', text)
        for number, moment in enumerate(times[1:], 2):
            self.now = moment + 60
            tasking.step()
            self.assertEqual(len(self.store.drafts.list()), number)
        self.now += 30 * 86400
        tasking.step()
        self.assertEqual(len(self.store.drafts.list()), 3)

    def test_card_click_sends_reminder(self):
        self.created()
        self.follower(reminder_times(DUE)[0] + 60).step()
        with self.running_server() as post:
            post("", payload=self.click(self.buttons(self.cards()[-1])[0]))
            self.wait_for(self.group)
        self.assertEqual(len(self.group()), 1)

    def test_approved_before_reminder_is_recorded(self):
        self.created()
        times = reminder_times(DUE)
        tasking = self.follower(times[0] + 60)
        with mock.patch.object(self.store.todos, "mark_reminded"):  # 卡片送到了，还没记下来
            tasking.step()
        first, = self.store.drafts.list()
        self.assertTrue(tasking.check_reminder(first).allowed)
        self.now = times[1] + 60
        tasking.step()
        self.assertIn("更新的一条", tasking.check_reminder(first).reason)
        self.assertTrue(tasking.check_reminder(self.store.drafts.list()[-1]).allowed)

    def test_closed_or_muted_in_group_while_checking_feishu(self):
        for change, reason in (
            (lambda todo: self.store.todos.mute(todo, "有人要求停止提醒", "ou_li"), "停止提醒"),
            (lambda todo: self.store.todos.close(todo, "done", "ou_li"), "已办完"),
        ):
            with self.subTest(reason=reason):
                for name in ("todos.json", "jobs.json", "drafts.json"):
                    (self.dir / name).unlink(missing_ok=True)
                self.feishu.tasks.clear()
                self.feishu.before_get = lambda: None
                todo = self.created()
                tasking = self.follower(reminder_times(DUE)[0] + 60)
                tasking.step()
                self.feishu.before_get = lambda: change(todo["id"])
                with self.assertRaisesRegex(ValueError, reason):
                    self.approve_reminder(tasking, self.store.drafts.list()[-1])
                self.assertEqual(self.group(), [])

    def test_finished_while_waiting_for_approval(self):
        self.created()
        self.follower(reminder_times(DUE)[0] + 60).step()
        self.feishu.tasks["guid1"]["status"] = "done"
        with self.running_server() as post:
            post("", payload=self.click(self.buttons(self.cards()[-1])[0]))
            self.wait_for(lambda: "没有发送" in self.private("ou_wang")[-1])
        self.assertEqual((self.group(), self.states()), ([], ["done"]))
        self.assertIn("已办完", self.private("ou_wang")[-1])

    def test_rescheduled_in_feishu(self):
        self.created()
        old, new = reminder_times(DUE), f"{workday(9):%Y-%m-%d}"
        tasking = self.follower(old[0] + 60)
        tasking.step()
        draft, = self.store.drafts.list()
        self.feishu.tasks["guid1"]["due"] = to_feishu_due(new)
        with self.assertRaisesRegex(ValueError, "已改期"):
            self.approve_reminder(tasking, draft)
        self.now = old[1] + 60
        tasking.step()
        self.assertEqual(len(self.store.drafts.list()), 1)
        self.now = reminder_times(new)[0] + 60
        tasking.step()
        self.assertIn(new, self.store.drafts.list()[-1]["content"])
        self.assertEqual(self.group(), [])

    def test_done_deleted_or_reassigned_in_feishu(self):
        for change, state, said in (
            (lambda t: t["guid1"].update(completed_at="1767600000000"), "done", "标记完成"),
            (lambda t: t.clear(), "gone", "已在飞书里删除"),
            (lambda t: t["guid1"].update(members=[{"id": "ou_w1", "role": "assignee"}]), "open", "不再是批准时的"),
        ):
            with self.subTest(state=state):
                self.store.todos.path.unlink(missing_ok=True)
                (self.dir / "jobs.json").unlink(missing_ok=True)
                self.feishu.tasks.clear()
                self.created()
                change(self.feishu.tasks)
                self.follower(reminder_times(DUE)[0] + 60).step()
                self.assertEqual((self.states(), self.store.drafts.list()), ([state], []))
                self.assertIn(said, self.private("ou_a")[-1])

    def test_no_reminder_when_feishu_unreachable(self):
        self.created()
        tasking = self.follower(reminder_times(DUE)[0] + 60)

        def down():
            raise feishu.FeishuError("x")

        self.feishu.before_get = down
        for _ in range(4):
            tasking.step()
            tasking.step()  # 刚失败过，隔一会儿再试
            self.now += 700
        self.assertEqual((self.feishu.gets, self.store.drafts.list()), (4, []))
        self.assertEqual(sum("没能从飞书核对" in text for text in self.private("ou_wang")), 1)
        self.feishu.before_get = lambda: None
        tasking.step()
        self.assertEqual(len(self.store.drafts.list()), 1)

    def test_grant_withdrawn_stops_following(self):
        self.created()
        tasking = self.follower(reminder_times(DUE)[0] + 60)
        tasking.step()
        draft, = self.store.drafts.list()
        self.run_cli("handover", "--task-groups", "")
        for role, actor in (("supervisor", "王经理"), ("department", "部门负责人")):
            self.run_cli("onboard", f"approve-{role}", "--actor", actor)
        with self.assertRaisesRegex(ValueError, "没有授权"):
            self.approve_reminder(tasking, draft)
        gets, self.now = self.feishu.gets, reminder_times(DUE)[1] + 60
        tasking.step()
        self.assertEqual((self.feishu.gets, len(self.store.drafts.list())), (gets, 1))

    # ---- 办完、不办、叫停 ----

    def test_commands_in_group(self):
        self.created()
        with self.running_server("--auto-draft") as post:
            def tell(said, sender):
                told = len(self.private(sender))
                self.say(post, f"@_user_1 {said}", sender=sender)
                self.wait_for(lambda: len(self.private(sender)) > told)
                return self.private(sender)[-1]

            self.assertIn(f"任务 1「提交接口文档」李小明，{DUE}", tell("任务列表", "ou_w1"))
            self.assertIn("本人确认才算办完", tell("任务 1 办完了", "ou_a"))
            self.assertIn("直属上级说不办了才算", tell("任务 1 不办了", "ou_li"))
            self.assertIn("只有负责人", tell("任务 1 别催了", "ou_w1"))
            self.assertIn("没有任务 9", tell("任务 9 办完了", "ou_li"))
            self.assertEqual((self.states(), self.todos()[0]["muted"]), (["open"], ""))
            self.assertIn("不再提醒", tell("任务 1 别催了", "ou_li"))
            self.assertTrue(self.todos()[0]["muted"])
            self.assertIn("已记为办完", tell("任务 1 办完了", "ou_li"))
            self.assertIn("没有改动", tell("任务 1 不办了", "ou_wang"))
            self.assertIn("没有我在跟进的", tell("还有哪些任务没办完？", "ou_a"))
        self.assertEqual((self.states(), self.calls and len(self.calls), self.group()), (["done"], 1, []))
        self.assertEqual(self.feishu.tasks["guid1"]["status"], "todo")  # 不改飞书里的任务

    def test_muted_is_not_reminded_but_still_followed(self):
        self.created()
        self.assertIn("还没办完", self.run_cli("todo", "list"))
        self.run_cli("todo", "mute", "1")
        self.run_cli("todo", "mute", "7", code=1)
        tasking = self.follower(reminder_times(DUE)[0] + 60)
        tasking.step()
        self.assertEqual((self.store.drafts.list(), self.feishu.gets), ([], 1))
        self.feishu.tasks["guid1"]["status"] = "done"
        self.now += 3700
        tasking.step()
        self.assertEqual(self.states(), ["done"])

    def test_resend_card(self):
        with mock.patch.object(feishu.FeishuAdapter, "send_private_card", side_effect=feishu.FeishuError("x")), \
                self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post)
        self.assertIn("审批卡片没能发出", self.private("ou_a")[-1])
        self.run_cli("todo", "request-approval", "1")
        self.assertEqual(len(self.cards()), 1)


if __name__ == "__main__":
    unittest.main()
