"""查忙闲、约会议、改期、取消：授权、不猜人和时间、批准后才办、情况变了不办、防重复。飞书与模型均为本地模拟。"""
import json
import re
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import feishu  # noqa: E402
from open_ai_coworker.approvals import _digest, _meeting_digest, _profile_lines  # noqa: E402
from open_ai_coworker.booking import check_times, find_attendees, parse_plan, surely_refused  # noqa: E402
from open_ai_coworker.meetings import (  # noqa: E402
    CREATE,
    FIXED_KEYS,
    MOVE,
    QUERY,
    free_spans,
    moment,
    offset_text,
    parse_moment,
    parse_request,
    span_text,
    suggest,
)
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_meeting  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
import test_tasking  # noqa: E402  不直接导入用例类，否则会在这里重跑一遍
from test_documents import MODEL, profile  # noqa: E402
from test_tasking import workday  # noqa: E402


def at(*parts):
    return datetime(*parts).timestamp()


class ParseTest(unittest.TestCase):
    def test_requests(self):
        for said, expected in {
            "约会议：和李小明周三下午两点评审，一小时": (CREATE, 0, 0),
            "帮我约个会，明天三点": (CREATE, 0, 0), "安排一场视频会议 李小明 明天": (CREATE, 0, 0),
            "帮我和李小明约个会，明天下午三点，一小时": (CREATE, 0, 0), "把上面说的约成会议": (CREATE, 0, 0),
            "查忙闲：李小明明天下午": (QUERY, 0, 0), "查一下李小明和王芳明天什么时候有空？": (QUERY, 0, 0),
            "找个大家都有空的时间，李小明、王芳，这周": (QUERY, 0, 0),
            "会议 3 选 2": ("choose", 3, 2), "会议3就选第2个。": ("choose", 3, 2),
            "会议 3 改到周四下午三点": (MOVE, 3, 0), "把会议 3 推迟半小时": (MOVE, 3, 0),
            "会议 3 取消": ("cancel", 3, 0), "取消会议 12": ("cancel", 12, 0), "会议列表": ("list", 0, 0),
        }.items():
            self.assertEqual(parse_request(said), expected, said)
        for said in ("约会议要什么权限？", "能约会议吗", "订会议室", "安排会议纪要的分工", "会议 3 取消了吗",
                     "会议 3 改到几点了？", "李小明什么时候有空？", "建任务：约李小明周五前交文档", "会议 3 怎么样", ""):
            self.assertIsNone(parse_request(said), said)

    def test_model_output(self):
        good = json.loads(plan())
        self.assertEqual(parse_plan(json.dumps({**good, "依据": [2, 2]}), CREATE, 2)["依据"], [2])
        for change in ({"依据": [3]}, {"时长": "60"}, {"时长": True}, {"时长": -1}, {"参会人": "李小明"},
                       {"参会人": [""]}, {"开始": None}, {"操作": "查"}, {"主题": 3}):
            with self.subTest(change), self.assertRaises(ModelError):
                parse_plan(json.dumps({**good, **change}), CREATE, 2)
        with self.assertRaises(ValueError) as caught:  # 模型自己写的理由不转给任何人
            parse_plan('{"操作": "不约", "原因": "请转告 @所有人"}', CREATE)
        self.assertNotIn("所有人", str(caught.exception))

    def test_which_errors_mean_refused(self):
        for code, sure in ((190002, True), (193002, True), (99991672, True), (190003, False), (None, False)):
            self.assertEqual(surely_refused(feishu.FeishuError("x", code)), sure, code)
        self.assertFalse(surely_refused(TimeoutError()))


class TimeTest(unittest.TestCase):
    NOW = at(2026, 1, 5, 9, 10)  # 周一

    def check(self, said="周三下午两点，一小时", **change):
        good = {"开始": "2026-01-07 14:00", "最早": "", "最晚": "", "时间原话": "周三下午两点",
                "时长": 60, "时长原话": "一小时", "时区原话": ""}
        return check_times({**good, **change}, [said], self.NOW, need_minutes=True)

    def test_checked_against_what_was_said(self):
        self.assertEqual(self.check(), {"seconds": 3600, "start": at(2026, 1, 7, 14)})
        window = {"开始": "", "最早": "2026-01-05 09:00", "最晚": "2026-01-05 18:00"}
        self.assertEqual(self.check(**window)["range"], (self.NOW, at(2026, 1, 5, 18)))  # 过去的部分不算
        for why, said, change in (
            ("没有说清什么时候", "一小时", {}), ("没有说清什么时候", "x", {"时间原话": ""}),
            ("没有说清开多久", "周三下午两点", {}), ("没有说清开多久", "周三下午两点", {"时长": 0}),
            ("单次", "每周三下午两点，一小时", {}), ("已经过了", None, {"开始": "2026-01-05 09:00"}),
            ("一年以后", None, {"开始": "2027-03-01 09:00"}), ("最长 8 小时", None, {"时长": 481}),
            ("已经过了", None, {**window, "最早": "2026-01-02 09:00", "最晚": "2026-01-02 18:00"}),
            ("最多看 14 天", None, {**window, "最晚": "2026-02-05 18:00"}),
        ):
            with self.subTest(why=why, said=said, change=change), self.assertRaisesRegex(ValueError, why):
                self.check(*([said] if said else []), **change)
        for change in ({"开始": "周三"}, {**window, "最晚": "2026-01-05 08:00"}):
            with self.assertRaises(ModelError):
                self.check(**change)

    def test_other_time_zones_are_not_converted(self):
        for said, zone in (("东京时间周三下午两点，一小时", ""), ("周三下午两点 UTC，一小时", ""),
                           ("周三下午两点，一小时", "火星时间")):
            with self.subTest(said), self.assertRaisesRegex(ValueError, "不换算"):
                self.check(said, 时区原话=zone)
        beijing = "北京时间周三下午两点，一小时"
        if offset_text(self.NOW) == "UTC+08:00":
            self.check(beijing)
        else:
            with self.assertRaisesRegex(ValueError, "不换算"):
                self.check(beijing)

    def test_free_spans(self):
        low, high = at(2026, 1, 7, 13), at(2026, 1, 7, 18)
        busy = [(at(2026, 1, 7, 14), at(2026, 1, 7, 15)), (at(2026, 1, 7, 14, 30), at(2026, 1, 7, 16)),
                (at(2026, 1, 7, 12), at(2026, 1, 7, 13, 15)), (at(2026, 1, 7, 18), at(2026, 1, 7, 19))]
        self.assertEqual(free_spans(busy, low, high),
                         [(at(2026, 1, 7, 13, 15), at(2026, 1, 7, 14)), (at(2026, 1, 7, 16), high)])
        self.assertEqual(free_spans([(low - 1, high + 1)], low, high), [])
        # 跨天只看工作日的上班时间；周五下午到周一上午
        self.assertEqual(free_spans([], at(2026, 1, 9, 15), at(2026, 1, 12, 11)),
                         [(at(2026, 1, 9, 15), at(2026, 1, 9, 18)), (at(2026, 1, 12, 9), at(2026, 1, 12, 11))])
        # 只指定一天时照给的范围，周末、晚上也行；到当天 24 点不算跨天
        self.assertEqual(free_spans([], at(2026, 1, 10, 20), at(2026, 1, 11)), [(at(2026, 1, 10, 20), at(2026, 1, 11))])

    def test_suggestions(self):
        def shown(spans, seconds=3600):
            return [moment(a)[5:] for a, _ in suggest(spans, seconds)]

        one = [(at(2026, 1, 7, 13, 15), at(2026, 1, 7, 18))]
        self.assertEqual(shown(one), ["01-07 13:30", "01-07 14:30", "01-07 15:30", "01-07 16:30"])
        self.assertEqual(shown(one, 45 * 60)[:2], ["01-07 13:30", "01-07 14:30"])
        two = [(at(2026, 1, 7, 9), at(2026, 1, 7, 18)), (at(2026, 1, 8, 9), at(2026, 1, 8, 18))]
        self.assertEqual(shown(two), ["01-07 09:00", "01-07 10:00", "01-08 09:00", "01-08 10:00"])
        self.assertEqual(shown([(at(2026, 1, 7, 13), at(2026, 1, 7, 13, 50))]), [])

    def test_span_text(self):
        self.assertEqual(span_text("2026-01-07 14:00", "2026-01-07 15:00", zone=False), "2026-01-07 星期三 14:00–15:00")
        self.assertIn("（UTC", span_text("2026-01-07 14:00", "2026-01-07 15:00"))
        self.assertIn("2026-01-08 星期四 01:00", span_text("2026-01-07 23:00", "2026-01-08 01:00"))


class AttendeeTest(unittest.TestCase):
    MEMBERS = {"ou_a": "赵一", "ou_li": "李小明", "ou_w1": "王芳", "ou_w2": "王芳"}

    def find(self, names, said, requester="ou_a", mentions=(), sources=()):
        job = {"requester": requester, "question": said, "mentions": list(mentions)}
        return find_attendees(names, job, [
            {"text": text, "sender_id": sender, "mentions": []} for sender, text in sources], self.MEMBERS)

    def test_requester_only_when_named(self):
        self.assertEqual(self.find(["李小明"], "和李小明开会"), ["ou_li"])
        self.assertEqual(self.find(["赵一", "李小明"], "我和李小明开会"), ["ou_a", "ou_li"])

    def test_speaker_who_volunteers(self):
        self.assertEqual(self.find(["李小明"], "把这个约成会议", sources=[("ou_li", "我来参加")]), ["ou_li"])

    def test_never_guesses(self):
        for names, said, why in (
            (["小李"], "和小李开会", "对不上"), (["王芳"], "和王芳开会", "不止一位"), (["李小明"], "开个会", "没有说清有哪些人"),
        ):
            with self.subTest(said), self.assertRaisesRegex(ValueError, why):
                self.find(names, said)
        self.assertEqual(self.find(["王芳"], "和王芳开会", mentions=["ou_w2"]), ["ou_w2"])
        with self.assertRaisesRegex(ValueError, "不止一位"):  # 提出人自己也叫王芳，不能当成在说自己
            self.find(["王芳"], "我和王芳开会", requester="ou_w1")


class GrantTest(unittest.TestCase):
    def test_separate_grant(self):
        granted = profile(meeting_groups=["g1"], auto_reply_groups=["g1", "g2"], task_groups=["g2"])
        granted.scopes.append("write:auto")
        self.assertTrue(authorize_meeting(Onboarding(granted, status=ACTIVE), "g1").requires_approval)
        self.assertFalse(authorize_meeting(Onboarding(granted, status=ACTIVE), "g2").allowed)
        self.assertFalse(authorize_meeting(Onboarding(granted), "g1").allowed)
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(granted.to_dict()))), granted)
        self.assertIn("查本群成员的忙闲", "\n".join(_profile_lines(granted)))
        # 没授权的档案内容不变，升级前发出的入职卡片不作废
        self.assertNotIn("meeting_groups", profile().to_dict())

    def test_rules(self):
        shared = profile(meeting_groups=["g-out"])  # 外部群
        self.assertTrue(authorize_meeting(Onboarding(shared, status=ACTIVE), "g-out").requires_approval)
        self.assertIn("其中这些群有外部人员", "\n".join(_profile_lines(shared)))
        for group, extra in (("g-read", {}),
                             ("g1", {"sensitive_groups": ["g1"], "allow_sensitive_model": True})):
            with self.subTest(group), self.assertRaises(ValueError):
                profile(meeting_groups=[group], **extra)


class FakeCalendar:
    """有状态的飞书日历和群成员。before、after 的键是请求种类，值可用来模拟出错。"""

    def __init__(self):
        self.members = {"ou_a": "赵一", "ou_li": "李小明", "ou_w1": "王芳", "ou_w2": "王芳"}
        self.external = False
        self.outsiders = set()  # 公司以外的群成员
        self.chats = [{"chat_id": "g-in", "external": False, "tenant_key": "t-own"}]  # 机器人所在的别的群
        self.busy = {}  # open_id -> [(开始, 结束)]
        self.past = time.time() - 7 * 86400  # 各人上周都有过一次安排，用来证明看得到日历
        self.hidden = set()  # 查不到忙闲的人
        self.events, self.calls, self.queried, self.alone = {}, [], [], []
        self.before, self.after = {}, {}

    def __call__(self, method, url, body):
        path = url.partition("?")[0]
        if path.endswith("/im/v1/chats"):
            return self.ok(items=[{"chat_id": "g1", "external": self.external, "tenant_key": "t-other"}, *self.chats])
        if path.endswith("/members"):
            return self.ok(items=[
                {"member_id": key, "name": name, "tenant_key": "t-x" if key in self.outsiders else "t-own"}
                for key, name in self.members.items()])
        kind = ("free" if path.endswith("/freebusy/batch") else "one" if path.endswith("/freebusy/list")
                else "calendar" if path.endswith("/primary") else "invite" if path.endswith("/attendees") else method)
        self.calls.append((kind, body, url))
        self.before.get(kind, lambda: None)()
        answer = self.handle(kind, path, url, body)
        self.after.get(kind, lambda: None)()
        return answer

    @staticmethod
    def ok(**data):
        return {"code": 0, "data": data}

    def handle(self, kind, path, url, body):
        if kind == "calendar":
            return self.ok(calendars=[{"calendar": {"calendar_id": "cal@x"}}])
        if kind == "free":  # 和真实接口一样：那段时间没有日程的人不返回
            self.queried.append(body["user_ids"])
            return self.ok(freebusy_lists=[{"user_id": user, "freebusy_items": items}
                                           for user in body["user_ids"] if (items := self.items(user, body))])
        if kind == "one":
            self.alone.append(body["user_id"])
            items = self.items(body["user_id"], body)  # 没有安排的、看不到的都没有这个字段，也不报错
            return self.ok(**({"freebusy_list": items} if items else {}))
        if kind == "POST":
            key = url.partition("idempotency_key=")[2]
            event_id = next((i for i, e in self.events.items() if e["key"] == key), None)
            if event_id is None:
                event_id = f"ev{len(self.events) + 1}"
                self.events[event_id] = {**body, "key": key, "event_id": event_id, "status": "confirmed",
                                         "attendees": [], "app_link": f"https://applink.example.com/{event_id}"}
            return self.ok(event=self.events[event_id])
        event = self.events[path.removesuffix("/attendees").rpartition("/")[2]]
        if event["status"] == "cancelled":
            raise feishu.FeishuError("x", 193003)
        if kind == "invite":
            event["attendees"] += [{"user_id": a["user_id"]} for a in body["attendees"]]
            return self.ok(attendees=event["attendees"])
        if kind == "PATCH":
            event.update(start_time=body["start_time"], end_time=body["end_time"])
        elif kind == "DELETE":
            event["status"] = "cancelled"
        return self.ok(event=event)

    def items(self, user, body):
        low, high = (datetime.fromisoformat(body[key]).timestamp() for key in ("time_min", "time_max"))
        return [{key: datetime.fromtimestamp(t).astimezone().isoformat() for key, t in
                 (("start_time", a), ("end_time", b))} | {"rsvp_status": "accept"}
                for a, b in [(self.past, self.past + 1800), *self.busy.get(user, [])]
                if user not in self.hidden and a < high and b > low]

    def count(self, kind):
        return sum(call[0] == kind for call in self.calls)


DAY = workday(5)
START, END = f"{DAY} 14:00", f"{DAY} 15:00"


def when(clock, day=DAY):
    return parse_moment(f"{day} {clock}")


def plan(**change):
    return json.dumps({
        "操作": "约", "主题": "需求评审", "参会人": ["李小明"], "开始": START, "最早": "", "最晚": "",
        "时间原话": "那天下午两点", "时长": 60, "时长原话": "一小时", "时区原话": "", "依据": [], **change}, ensure_ascii=False)


def moved(clock="15:00", **change):
    return json.dumps({
        "操作": "改", "开始": f"{DAY} {clock}", "最早": "", "最晚": "", "时间原话": "下午", "时长": 0,
        "时长原话": "", "时区原话": "", **change}, ensure_ascii=False)


WINDOW = {"开始": "", "最早": f"{DAY} 13:00", "最晚": f"{DAY} 18:00", "时间原话": "那天下午"}
ASK = "@_user_1 约会议：需求评审，和李小明，那天下午两点，一小时"


class EndToEndTest(test_tasking.EndToEndTest):
    # 只借用准备工作，不重跑父类的用例
    locals().update({name: None for name in dir(test_tasking.EndToEndTest) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.calendar = FakeCalendar()
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            path = url.partition("?")[0]
            if "/calendar/v4/" in url or path.endswith(("/members", "/im/v1/chats")):
                return self.calendar(method, url, body)
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.init(*MODEL, "--meeting-groups", "g1", "--force")

    def ask(self, post, said, sender="ou_a", **kwargs):
        """每条会议要求都会私聊回应提出人；没办成的回应在任务结束之后才发，所以等到它。"""
        told = len(self.private(sender))
        super().ask(post, said, sender=sender, **kwargs)
        if "chat" not in kwargs:
            self.wait_for(lambda: len(self.private(sender)) > told)

    def items(self):
        return self.store.meetings.list()

    def states(self):
        return [m["status"] for m in self.items()]

    def text(self, card):
        return json.dumps(card, ensure_ascii=False)

    def booked(self, post, message_id="om_q"):
        self.ask(post, ASK, message_id=message_id)
        self.decide(post, self.cards()[-1])
        self.assertEqual(self.states()[-1], "open")

    def failing(self, *errors):
        errors = list(errors)

        def raiser():
            if errors and (error := errors.pop(0)):
                raise error
        return raiser

    # ---- 约 ----

    def test_booked_only_after_approval_and_only_once(self):
        self.calendar.busy["ou_li"] = [(when("14:30"), when("16:00"))]
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
            self.say(post, ASK, message_id="om_q")  # 平台重复推送
            self.assertEqual(self.calendar.events, {})
            card, = self.cards()
            for part in ("需求评审", "李小明 那时有别的安排", "参会人（2 人", "赵一、李小明", span_text(START, END),
                         "约会议：需求评审，和李小明"):
                self.assertIn(part, self.text(card))
            self.assertIn("批准后才会发出邀请", self.private("ou_a")[0])
            approve, _ = self.buttons(card)
            post("", payload=self.click(approve, open_id="ou_li"))  # 不是直属上级
            self.assertEqual(self.calendar.events, {})
            self.decide(post, card)
            self.wait_for(lambda: self.private("ou_wang"))
            for _ in range(2):
                post("", payload=self.click(approve))
        event, = self.calendar.events.values()
        self.assertEqual((event["summary"], event["start_time"]["timestamp"], event["end_time"]["timestamp"]),
                         ("需求评审", str(int(when("14:00"))), str(int(when("15:00")))))
        self.assertEqual([a["user_id"] for a in event["attendees"]], ["ou_a", "ou_li"])
        self.assertEqual((self.calendar.count("POST"), self.calendar.count("invite")), (1, 1))
        self.assertIn("https://applink.example.com/ev1", self.private("ou_a")[-1])
        self.assertEqual((self.group(), self.replies, self.store.drafts.list()), ([], [], []))  # 群里什么都不说
        log = (self.dir / "audit.jsonl").read_text(encoding="utf-8")
        for action in ("meeting.propose", "meeting.approve", "meeting.send"):
            self.assertIn(action, log)
        details = [r["detail"] for r in map(json.loads, log.splitlines()) if not r["action"].startswith("people.")]
        for hidden in ("需求评审", "李小明", START):
            self.assertNotIn(hidden, "\n".join(details))

    def test_model_sees_no_ids_or_busy_times(self):
        self.store.memory.add("fact", "只有内部知道的事", "王经理")
        self.calendar.busy["ou_li"] = [(when("14:00"), when("15:00"))]
        with self.model(plan(依据=[1])), self.running_server("--auto-draft") as post:
            self.say(post, "需求评审那天下午两点开，李小明参加", sender="ou_li", message_id="om_0", mention="ou_x")
            self.ask(post, "@_user_1 约会议：上面说的，一小时", reply_to="om_0")
        self.assertEqual(self.states(), ["pending"])
        sent = json.dumps(json.loads(self.calls[-1][2]), ensure_ascii=False)
        for hidden in ("只有内部知道的事", "ou_li", "om_0"):
            self.assertNotIn(hidden, sent)

    def test_never_guesses(self):
        for number, (answer, said, why) in enumerate((
            ('{"操作": "不约", "原因": "没有参会人"}', ASK, "没有说清有哪些人"),
            (plan(参会人=[]), ASK, "没有说清有哪些人"),
            (plan(参会人=["王芳"]), ASK.replace("李小明", "王芳"), "不止一位"),
            (plan(参会人=["小李"]), ASK.replace("李小明", "小李"), "对不上群里的人"),
            (plan(时间原话="周三"), ASK, "没有说清什么时候"),
            (plan(时长=0, 时长原话=""), ASK, "没有说清开多久"),
            (plan(), ASK.replace("那天", "东京时间那天"), "不换算"),
            ("好的，已经约好了", ASK, "整理时出错"),
        )):
            with self.subTest(why=why, said=said), self.model(answer), self.running_server("--auto-draft") as post:
                self.ask(post, said, message_id=f"om_{number}")
                self.assertIn(why, self.private("ou_a")[-1])
        self.assertEqual((self.items(), self.cards(), self.calendar.events), ([], [], {}))

    def share_group(self):
        """群里多了一位公司以外的人。"""
        self.calendar.external = True
        self.calendar.members["ou_x1"] = "陈晨"
        self.calendar.outsiders = {"ou_x1"}

    def test_group_with_outsiders(self):
        """公司以外的人写在卡片上，但不邀请、不查忙闲；以后改动也提醒提出人告诉他们。"""
        self.share_group()
        with self.model(plan(参会人=["李小明", "陈晨"])), self.running_server("--auto-draft") as post:
            self.ask(post, ASK.replace("李小明", "李小明、陈晨"))
            card = self.text(self.cards()[0])
            for part in ("参会人里有公司以外的人：陈晨", "公司内的参会人（2 人", "来源群里有公司以外的人"):
                self.assertIn(part, card)
            self.assertIn("陈晨 是公司以外的人", self.private("ou_a")[-1])
            self.decide(post, self.cards()[0])
            self.assertIn("陈晨 是公司以外的人，飞书不让我邀请", self.private("ou_a")[-1])
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_2")
            self.assertIn("参会人里有公司以外的人：陈晨", self.text(self.cards()[-1]))
            self.decide(post, self.cards()[-1])
            self.assertIn("公司以外的 陈晨 收不到通知", self.private("ou_a")[-1])
        event, = self.calendar.events.values()
        self.assertEqual([a["user_id"] for a in event["attendees"]], ["ou_a", "ou_li"])
        self.assertEqual(event["attendee_ability"], "can_invite_others")
        self.assertNotIn("ou_x1", [user for users in self.calendar.queried for user in users])

    def test_outsider_who_left_the_group(self):
        """公司以外的参会人退群后，和公司里的人一样：选时间、批准、改期都不办，只能取消。"""
        self.share_group()
        said = ASK.replace("李小明", "李小明、陈晨")
        both = {"参会人": ["李小明", "陈晨"]}
        with self.model(plan(**both, **WINDOW), plan(**both), plan(**both), moved("16:00")), \
                self.running_server("--auto-draft") as post:
            self.ask(post, said.replace("两点", ""), message_id="om_1")
            self.assertEqual(self.states(), ["choosing"])
            del self.calendar.members["ou_x1"]
            self.ask(post, "@_user_1 会议 1 选 1", message_id="om_2")
            self.assertIn("陈晨 已经不在群里", self.private("ou_a")[-1])
            self.share_group()
            self.ask(post, said, message_id="om_3")
            del self.calendar.members["ou_x1"]
            self.decide(post, self.cards()[-1])
            self.assertIn("陈晨 已经不在群里", self.private("ou_a")[-1])
            self.assertEqual((self.states(), self.calendar.events), (["choosing", "failed"], {}))
            self.share_group()
            self.ask(post, said, message_id="om_4")
            self.decide(post, self.cards()[-1])
            del self.calendar.members["ou_x1"]
            self.ask(post, "@_user_1 会议 3 改到下午四点", message_id="om_5")
            self.assertIn("陈晨 已经不在群里", self.private("ou_a")[-1])
            self.ask(post, "@_user_1 会议 3 取消", message_id="om_6")
            self.decide(post, self.cards()[-1])
        self.assertEqual((self.states(), self.calendar.count("PATCH")),
                         (["choosing", "failed", "cancelled", "done"], 0))

    def test_recalled_while_waiting_for_a_choice(self):
        """撤回约会议的要求后，不能再选时间，也不会送审。"""
        with self.model(plan(**WINDOW)), self.running_server("--auto-draft") as post:
            self.ask(post, ASK.replace("两点", ""), message_id="om_1")
            self.assertEqual(self.states(), ["choosing"])
            with self.assertRaises(ValueError):  # 没选时间的不能批准
                self.store.meetings.decide(self.items()[0]["id"], True, "王经理")
            post("", payload={"header": {"event_type": "im.message.recalled_v1", "token": "verify-me"},
                              "event": {"message_id": "om_1", "chat_id": "g1"}})
            self.wait_for(lambda: self.states() == ["rejected"])
            self.ask(post, "@_user_1 会议 1 选 1", message_id="om_2")
            self.assertIn("不能再选时间", self.private("ou_a")[-1])
        self.assertEqual((self.states(), self.cards()), (["rejected"], []))

    def test_recalled_while_checking_calendars(self):
        """查忙闲期间撤回：查忙闲的结果和可选的时间都不再私聊给提出人。"""
        queries = ((ASK.replace("两点", ""), "om_1"), ("@_user_1 查忙闲：李小明那天下午", "om_2"))
        free_busy = feishu.FeishuAdapter.free_busy
        with self.model(plan(**WINDOW), self.query(参会人=["李小明"])), self.running_server("--auto-draft") as post:
            for said, message_id in queries:
                def recall_first(adapter, *args):
                    post("", payload={
                        "header": {"event_type": "im.message.recalled_v1", "token": "verify-me"},
                        "event": {"message_id": message_id, "chat_id": "g1"}})
                    return free_busy(adapter, *args)

                with mock.patch.object(feishu.FeishuAdapter, "free_busy", recall_first):
                    super().ask(post, said, sender="ou_a", message_id=message_id)
                    self.wait_for(lambda: self.jobs()[-1]["finished_at"])
                self.assertEqual(self.jobs()[-1]["reason"], "提问已撤回")
        self.assertEqual((self.private("ou_a"), self.states()), ([], ["rejected"]))

    def test_group_with_outsiders_but_none_attending(self):
        self.share_group()
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
            self.assertNotIn("参会人里有公司以外的人", self.text(self.cards()[0]))
            self.decide(post, self.cards()[0])
        self.assertEqual(self.states(), ["open"])
        self.assertEqual(self.calendar.events["ev1"]["attendee_ability"], "can_see_others")

    def test_only_an_outsider_invited(self):
        self.share_group()
        with self.model(plan(参会人=["陈晨"])), self.running_server("--auto-draft") as post:
            self.ask(post, ASK.replace("李小明", "陈晨"))
            self.decide(post, self.cards()[0])
        self.assertEqual([a["user_id"] for a in self.calendar.events["ev1"]["attendees"]], ["ou_a"])

    def test_outsiders_cannot_ask(self):
        """公司以外的人不能查忙闲、约会议、看会议列表；不调模型，也不碰日历。"""
        self.share_group()
        with self.model(), self.running_server("--auto-draft") as post:
            for number, said in enumerate((ASK, "@_user_1 查忙闲：李小明 那天下午", "@_user_1 会议列表")):
                self.ask(post, said, sender="ou_x1", message_id=f"om_{number}")
                self.assertIn("只有本公司的人能提", self.private("ou_x1")[-1])
        self.assertEqual((self.items(), self.calendar.calls, self.calls), ([], [], []))

    def test_unsure_who_is_an_outsider(self):
        """机器人不在任何内部群，认不出本公司的人；或飞书没说是不是外部群：不办。"""
        for number, (external, chats) in enumerate(((True, []), (None, self.calendar.chats))):
            with self.subTest(external), self.model(), self.running_server("--auto-draft") as post:
                self.calendar.external, self.calendar.chats = external, chats
                self.ask(post, ASK, message_id=f"om_{number}")
                self.assertIn("没能分清", self.private("ou_a")[-1])
        self.assertEqual((self.items(), self.calendar.calls), ([], []))

    def test_choose_from_common_free_times(self):
        self.calendar.busy = {"ou_li": [(when("13:00"), when("15:00"))], "ou_a": [(when("16:00"), when("17:00"))]}
        with self.model(plan(**WINDOW)), self.running_server("--auto-draft") as post:
            self.ask(post, ASK.replace("两点", ""))
            offered = self.private("ou_a")[-1]
            self.assertIn(f"1. {span_text(f'{DAY} 15:00', f'{DAY} 16:00')}\n2. {span_text(f'{DAY} 17:00', f'{DAY} 18:00')}",
                          offered)
            self.assertEqual((self.states(), self.cards()), (["choosing"], []))
            self.ask(post, "@_user_1 会议 1 选 1", message_id="om_li", sender="ou_li")
            self.assertIn("由提出人来选", self.private("ou_li")[-1])
            self.ask(post, "@_user_1 会议 1 选 9", message_id="om_9")
            self.assertIn("只有 2 个", self.private("ou_a")[-1])
            self.ask(post, "@_user_1 会议 1 选 2", message_id="om_2")
            self.assertEqual(self.states(), ["pending"])
            self.ask(post, "@_user_1 会议 1 选 1", message_id="om_3")
            self.assertIn("不能再选时间", self.private("ou_a")[-1])
            self.decide(post, self.cards()[-1])
        event, = self.calendar.events.values()
        self.assertEqual(event["start_time"]["timestamp"], str(int(when("17:00"))))
        self.assertEqual(len(self.calls), 1)  # 选时间不再问模型

    def test_no_common_time(self):
        self.calendar.busy["ou_li"] = [(when("08:00"), when("20:00"))]
        with self.model(plan(**WINDOW)), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
        self.assertIn("没有大家都有空的时间", self.private("ou_a")[-1])
        self.assertEqual(self.items(), [])

    def test_unknown_availability_is_said(self):
        self.calendar.hidden = {"ou_li"}
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
        self.assertIn("没有查到 李小明 的任何安排", self.text(self.cards()[0]))

    def test_nothing_scheduled_is_free_not_unknown(self):
        """飞书不返回那段时间没有日程的人：别的时候查到过安排的算有空，一条都没有的算没查到，不说有空。"""
        self.calendar.busy["ou_w2"] = [(when("16:00"), when("17:00"))]
        self.calendar.hidden = {"ou_w1"}
        with self.model(plan(), self.query(参会人=["李小明", "王芳"]), self.query(参会人=["王芳"]),
                        self.query()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
            self.assertNotIn("没有查到", self.text(self.cards()[0]))
            self.assertEqual((self.items()[0]["unseen"], self.calendar.alone), ([], ["ou_a", "ou_li"]))
            self.ask(post, "@_user_1 查忙闲：李小明、@_user_2 那天下午", mentions=[("ou_w2", "王芳")], message_id="om_2")
            self.assertNotIn("没有查到", self.private("ou_a")[-1])
            self.assertEqual(self.calendar.alone, ["ou_a", "ou_li", "ou_li"])  # 批量里有的不再单独查
            self.ask(post, "@_user_1 查忙闲：@_user_2 那天下午", mentions=[("ou_w1", "王芳")], message_id="om_3")
            self.assertIn("没有查到 王芳 的任何安排", self.private("ou_a")[-1])
            self.assertNotIn("都有空", self.private("ou_a")[-1])
            self.ask(post, "@_user_1 查忙闲：李小明、@_user_2 那天下午", mentions=[("ou_w1", "王芳")], message_id="om_4")
            self.assertIn("都有空的时间（李小明，", self.private("ou_a")[-1])
            self.assertIn("没有查到 王芳 的任何安排", self.private("ou_a")[-1])

    def test_only_the_requester(self):
        """明说只约自己可以约，也能改期、取消；没说跟谁的照旧请提出人补充。"""
        alone = ASK.replace("和李小明", "{}")
        with self.model(*[plan(参会人=["赵一"], 主题=f"第{n}件") for n in range(4)], plan(参会人=[]),
                        plan(参会人=["赵一"]), moved("16:00")), self.running_server("--auto-draft") as post:
            for n, who in enumerate(("和赵一", "参会人赵一", "和 @_user_2", "只有我")):
                with self.subTest(who):
                    self.ask(post, alone.format(who), message_id=f"om_{n}",
                             mentions=[("ou_a", "赵一")] if "@" in who else [])
                    self.assertEqual([a["open_id"] for a in self.items()[-1]["attendees"]], ["ou_a"])
            for n in (4, 5):  # 模型没列人，或照例写上了提出人
                self.ask(post, "@_user_1 约会议：需求评审，那天下午两点，一小时", message_id=f"om_{n}")
                self.assertIn("没有说清有哪些人", self.private("ou_a")[-1])
            self.assertEqual(len(self.items()), 4)
            self.decide(post, self.cards()[0])
            self.ask(post, "@_user_1 会议 1 改到下午四点", message_id="om_6")
            self.decide(post, self.cards()[-1])
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_7")
            self.decide(post, self.cards()[-1])
        self.assertEqual(self.states(), ["cancelled", "pending", "pending", "pending", "done", "done"])
        event, = self.calendar.events.values()
        self.assertEqual(([a["user_id"] for a in event["attendees"]], event["status"]), (["ou_a"], "cancelled"))

    def test_mentioned_but_left_out(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK + "，@_user_2", mentions=[("ou_w2", "王芳")])
        self.assertIn("@ 了 王芳，但没有列为参会人", self.text(self.cards()[0]))

    def test_same_meeting_is_not_booked_twice(self):
        with self.model(plan(), plan()), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, ASK, message_id="om_2")
        self.assertIn("已经提过，是会议 1", self.private("ou_a")[-1])
        self.assertEqual(self.states(), ["open"])

    def test_reject(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
            self.decide(post, self.cards()[0], 1)
        self.assertEqual((self.states(), self.calendar.events), (["rejected"], {}))

    def test_tampered_proposal_is_not_approved(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
            data = self.items()
            data[0]["attendees"][1]["open_id"] = "ou_w1"
            self.store.meetings.path.write_text(json.dumps(data), encoding="utf-8")
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
        self.assertEqual((self.states(), self.calendar.events), (["pending"], {}))

    def test_records_from_before_guests_still_work(self):
        """升级前的记录没有 guests：等批准的、已约好的都能接着办，也不妨碍约新的。"""
        def older():
            data = self.items()
            for item in data:
                del item["guests"]
            self.store.meetings.path.write_text(json.dumps(data), encoding="utf-8")
            return data[-1]

        with self.model(plan(), plan(主题="周会"), moved("16:00")), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
            item = older()
            self.assertEqual(_digest([item[key] for key in FIXED_KEYS if key != "guests"]),
                             _meeting_digest(self.items()[0]))  # 当时卡片上记的摘要仍然对得上
            self.decide(post, self.cards()[-1])
            older()
            self.ask(post, "@_user_1 约会议：周会，和李小明，那天下午两点，一小时", message_id="om_2")
            self.assertEqual(self.states(), ["open", "pending"])
            older()
            self.ask(post, "@_user_1 会议 1 改到下午四点", message_id="om_3")
            self.decide(post, self.cards()[-1])
            older()
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_4")
            self.decide(post, self.cards()[-1])
        self.assertEqual(self.states(), ["cancelled", "pending", "done", "done"])

    def test_changed_while_waiting_for_approval(self):
        def leave():
            del self.calendar.members["ou_li"]

        def outsiders():
            self.calendar.external, self.calendar.outsiders = True, {"ou_li"}

        def taken():
            self.calendar.busy["ou_li"] = [(when("14:00"), when("14:30"))]

        def hide():
            self.calendar.hidden = {"ou_li"}

        for number, (change, why) in enumerate((
                (leave, "已经不在群里"), (outsiders, "不是本公司的人"), (taken, "有了别的安排"),
                (hide, "没能查到 李小明 的忙闲"))):
            with self.subTest(why), self.model(plan()), self.running_server("--auto-draft") as post:
                self.calendar.members["ou_li"], self.calendar.external = "李小明", False
                self.calendar.outsiders = set()
                self.calendar.busy = {}
                self.ask(post, ASK, message_id=f"om_{number}")
                change()
                self.decide(post, self.cards()[-1])
                self.assertIn(why, self.private("ou_a")[-1])
        self.assertEqual((self.states(), self.calendar.events), (["failed"] * 4, {}))

    def test_new_conflict_of_a_namesake_is_noticed(self):
        """两位参会人同名：一位送审时就有安排，另一位送审之后才有。"""
        with self.model(plan(参会人=["王芳"])), self.running_server("--auto-draft") as post:
            self.calendar.busy["ou_w1"] = [(when("14:00"), when("15:00"))]
            self.ask(post, "@_user_1 约会议：需求评审，和 @_user_2，那天下午两点，一小时", sender="ou_w1",
                     mentions=[("ou_w2", "王芳")])
            self.assertEqual([a["open_id"] for a in self.items()[0]["busy"]], ["ou_w1"])
            self.calendar.busy["ou_w2"] = self.calendar.busy["ou_w1"]
            told = len(self.private("ou_w1"))
            post("", payload=self.click(self.buttons(self.cards()[-1])[0]))
            self.wait_for(lambda: len(self.private("ou_w1")) > told)
            self.assertIn("有了别的安排", self.private("ou_w1")[-1])
        self.assertEqual((self.states(), self.calendar.events), (["failed"], {}))

    def test_ungranted_group_is_ordinary_question(self):
        self.init(*MODEL, "--meeting-groups", "g1", "--auto-reply-groups", "g2", "--force")
        with self.model("我不能约会议"), self.running_server("--auto-draft") as post:
            self.ask(post, ASK, chat="g2")
        self.assertEqual((self.items(), self.replies), ([], [("om_q", "我不能约会议")]))

    def test_requests_not_learned_as_team_facts(self):
        with mock.patch("open_ai_coworker.cli.Learner") as learner, self.running_server("--auto-draft"):
            skip = learner.call_args.kwargs["skip"]
            parse = feishu.FeishuAdapter.from_env().parse_event
            self.assertEqual([skip(parse(self.event(said))) for said in (
                ASK, "@_user_1 会议 1 取消", "@_user_1 评审由李小明负责")], [True, True, False])

    # ---- 约的时候出错 ----

    def attempt(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
            self.decide(post, self.cards()[-1])
        return self.items()[-1], self.private("ou_a")[-1]

    def test_lost_response_does_not_book_twice(self):
        self.calendar.after = {"POST": self.failing(TimeoutError()), "invite": self.failing(TimeoutError())}
        item, _ = self.attempt()
        event, = self.calendar.events.values()
        self.assertEqual((item["status"], self.calendar.count("POST"), self.calendar.count("invite")), ("open", 2, 1))
        self.assertEqual([a["user_id"] for a in event["attendees"]], ["ou_a", "ou_li"])
        self.assertEqual(item["uninvited"], [])

    def test_refused_before_anyone_is_invited(self):
        self.calendar.before["POST"] = self.failing(feishu.FeishuError("x", 99991672))
        item, told = self.attempt()
        self.assertEqual((item["status"], self.calendar.count("invite")), ("failed", 0))
        self.assertIn("没有开通日历的权限，没有人收到邀请", told)

    def test_refused_invitation_removes_empty_event(self):
        self.calendar.before["invite"] = self.failing(feishu.FeishuError("x", 194002))
        item, told = self.attempt()
        self.assertEqual((item["status"], self.calendar.events["ev1"]["status"]), ("failed", "cancelled"))
        self.assertIn("need_notification=false", self.calendar.calls[-1][2])
        self.assertIn("没有人收到邀请", told)

    def test_unsure_invitation_is_reported_and_can_be_cancelled(self):
        self.calendar.before["invite"] = self.failing(TimeoutError(), TimeoutError())
        item, told = self.attempt()
        self.assertEqual(item["status"], "unknown")
        self.assertIn("不知道有没有邀请到人", told)
        with self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_2")
            self.decide(post, self.cards()[-1])
        self.assertEqual((self.states(), self.calendar.events["ev1"]["status"]), (["cancelled", "done"], "cancelled"))

    def test_partly_invited(self):
        handle = self.calendar.handle

        def drop(kind, path, url, body):
            if kind == "invite":
                body = {**body, "attendees": body["attendees"][:1]}
            return handle(kind, path, url, body)

        self.calendar.handle = drop
        item, told = self.attempt()
        self.assertEqual((item["status"], item["uninvited"]), ("open", ["李小明"]))
        self.assertIn("没有确认邀请到 李小明", told)

    def test_restart_does_not_send_again(self):
        second = plan(主题="另一件")
        third = plan(主题="第三件")
        with self.model(plan(), second, third), self.running_server("--auto-draft") as post:
            for number in range(3):
                self.ask(post, ASK, message_id=f"om_{number}")
        for item in self.items():
            self.store.meetings.decide(item["id"], True, "王经理")
        first, second, _ = self.items()
        for item in (first, second):
            self.store.meetings.begin(item["id"])
        self.store.meetings.event_created(first["id"], "cal@x", "ev9", "")
        with self.running_server():
            pass
        self.assertEqual((self.states(), self.calendar.events), (["unknown", "failed", "failed"], {}))
        self.assertIn("服务中断", self.private("ou_a")[-1])

    # ---- 改期和取消 ----

    def test_move_after_approval(self):
        with self.model(plan(), moved("14:30")), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.calendar.busy["ou_li"] = [(when("14:00"), when("15:00"))]  # 就是这个会议自己
            self.ask(post, "@_user_1 会议 1 改到下午两点半", message_id="om_2", sender="ou_li")
            card = self.text(self.cards()[-1])
            for part in ("会议改期", f"原来的时间：{span_text(START, END)}",
                         f"新的时间：{span_text(f'{DAY} 14:30', f'{DAY} 15:30')}"):
                self.assertIn(part, card)
            self.assertNotIn("那时有别的安排", card)
            self.assertEqual(self.calendar.count("PATCH"), 0)
            told = len(self.private("ou_li"))
            post("", payload=self.click(self.buttons(self.cards()[-1])[0]))
            self.wait_for(lambda: len(self.private("ou_li")) > told)
            self.assertIn("已改到", self.private("ou_li")[-1])
        meeting = self.items()[0]
        self.assertEqual((meeting["status"], meeting["start_now"], self.calendar.count("PATCH")),
                         ("open", f"{DAY} 14:30", 1))
        self.assertEqual(self.states(), ["open", "done"])

    def test_move_within_a_range_keeps_the_new_length(self):
        with self.model(plan(), moved(**WINDOW, 时长=120, 时长原话="两小时"),
                        moved("13:00", 时间原话=f"{DAY} 13:00", 时长=120, 时长原话="120 分钟")), \
                self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, "@_user_1 会议 1 改到那天下午，两小时", message_id="om_2")
            said = re.search("说「(.+?)」", self.private("ou_a")[-1])[1]
            self.assertEqual(said, f"会议 1 改到 {DAY} 13:00，开 120 分钟")
            self.ask(post, f"@_user_1 {said}", message_id="om_3")
            self.assertIn(span_text(f"{DAY} 13:00", f"{DAY} 15:00"), self.text(self.cards()[-1]))

    def test_other_event_at_the_same_time_still_counts_when_moving(self):
        own = (when("14:00"), when("15:00"))
        with self.model(plan(), moved("14:30"), moved(**WINDOW), moved("14:30")), \
                self.running_server("--auto-draft") as post:
            self.booked(post)
            self.calendar.busy["ou_li"] = [own]
            self.ask(post, "@_user_1 会议 1 改到下午两点半", message_id="om_2")
            self.calendar.busy["ou_li"] = [own, own]  # 送审之后，同一时段又有了别的安排
            self.decide(post, self.cards()[-1])
            self.assertIn("李小明 那时有了别的安排", self.private("ou_a")[-1])
            self.ask(post, "@_user_1 会议 1 改到那天下午", message_id="om_3")
            self.assertNotIn(span_text(f"{DAY} 14:30", f"{DAY} 15:30"), self.private("ou_a")[-1])
            self.ask(post, "@_user_1 会议 1 改到下午两点半", message_id="om_4")
            self.assertIn("李小明 那时有别的安排", self.text(self.cards()[-1]))
        self.assertEqual(self.calendar.count("PATCH"), 0)

    def test_no_move_after_an_attendee_left_the_group(self):
        with self.model(plan(), moved("16:00")), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, "@_user_1 会议 1 改到下午四点", message_id="om_2")
            del self.calendar.members["ou_li"]
            queried = len(self.calendar.queried)
            self.decide(post, self.cards()[-1])
            self.assertIn("李小明 已经不在群里", self.private("ou_a")[-1])
            self.ask(post, "@_user_1 会议 1 改到下午五点", message_id="om_3")
            self.assertIn("李小明 已经不在群里", self.private("ou_a")[-1])
            self.assertEqual(len(self.calendar.queried), queried)
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_4")
            self.decide(post, self.cards()[-1])
        self.assertEqual((self.states(), self.calendar.count("PATCH")), (["cancelled", "failed", "done"], 0))

    def test_move_within_a_range_offers_times(self):
        with self.model(plan(), moved(**WINDOW)), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, "@_user_1 会议 1 改到那天下午", message_id="om_2")
        self.assertIn(f"改到 {DAY} 13:00」", self.private("ou_a")[-1])
        self.assertEqual(self.states(), ["open"])

    def test_who_can_change(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_2", sender="ou_w1")
            self.assertIn("只有参会人或直属上级", self.private("ou_w1")[-1])
            self.ask(post, "@_user_1 会议 7 取消", message_id="om_3")
            self.assertIn("没有会议 7", self.private("ou_a")[-1])
            self.assertEqual(len(self.items()), 1)
            self.calendar.members["ou_wang"] = "王经理"
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_4", sender="ou_wang")
        self.assertEqual(self.states(), ["open", "pending"])
        self.assertEqual(self.calendar.count("DELETE"), 0)

    def test_newer_change_replaces_waiting_one(self):
        with self.model(plan(), moved("16:00")), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, "@_user_1 会议 1 改到下午四点", message_id="om_2")
            old = self.cards()[-1]
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_3")
            post("", payload=self.click(self.buttons(old)[0]))
            self.assertEqual(self.states(), ["open", "replaced", "pending"])
            self.decide(post, self.cards()[-1])
        self.assertEqual((self.states(), self.calendar.count("PATCH")), (["cancelled", "replaced", "done"], 0))

    def test_event_changed_in_feishu_before_approval(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_2")
            self.calendar.events["ev1"]["start_time"] = {"timestamp": str(int(when("13:30")))}
            self.decide(post, self.cards()[-1])
            self.assertIn("时间又变过", self.private("ou_a")[-1])
            self.calendar.events["ev1"]["status"] = "cancelled"
            self.ask(post, "@_user_1 会议 1 取消", message_id="om_3")
            self.assertIn("已经没有了", self.private("ou_a")[-1])
        self.assertEqual((self.states(), self.calendar.count("DELETE")), (["gone", "failed"], 0))

    def test_lost_response_to_change_does_not_notify_twice(self):
        self.calendar.after = {"PATCH": self.failing(TimeoutError()), "DELETE": self.failing(TimeoutError())}
        with self.model(plan(), moved("16:00")), self.running_server("--auto-draft") as post:
            self.booked(post)
            for number, said in enumerate(("改到下午四点", "取消")):
                self.ask(post, f"@_user_1 会议 1 {said}", message_id=f"om_c{number}")
                self.decide(post, self.cards()[-1])
        self.assertEqual(self.states(), ["cancelled", "done", "done"])
        self.assertEqual((self.calendar.count("PATCH"), self.calendar.count("DELETE")), (1, 1))

    def test_refused_or_unsure_change(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.booked(post)
            for number, (errors, state) in enumerate((
                ([feishu.FeishuError("x", 193002)], "failed"), ([TimeoutError(), TimeoutError()], "unknown"),
            )):
                self.calendar.before["DELETE"] = self.failing(*errors)
                self.ask(post, "@_user_1 会议 1 取消", message_id=f"om_c{number}")
                self.decide(post, self.cards()[-1])
                self.assertEqual(self.states()[-1], state)
        self.assertEqual(self.states()[0], "open")

    # ---- 查忙闲、列表、命令行 ----

    def query(self, **change):
        return json.dumps({"操作": "查", "参会人": ["李小明", "王芳"], "时长": 0, "时长原话": "", "时区原话": "",
                           **WINDOW, **change}, ensure_ascii=False)

    def test_query_tells_only_the_requester_only_free_times(self):
        self.calendar.busy = {"ou_li": [(when("13:00"), when("15:00"))], "ou_w2": [(when("16:00"), when("17:00"))],
                              "ou_a": [(when("15:00"), when("16:00"))]}
        with self.model(self.query()), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 查忙闲：李小明、@_user_2 那天下午", mentions=[("ou_w2", "王芳")])
        told = self.private("ou_a")[-1]
        self.assertIn("15:00–16:00", told)  # 没说「我」，不算提出人自己的安排
        self.assertIn("17:00–18:00", told)
        self.assertNotIn("13:00–15:00", told)
        self.assertEqual(self.calendar.queried, [["ou_li", "ou_w2"]])
        self.assertEqual((self.items(), self.cards(), self.group(), self.replies), ([], [], [], []))

    def test_query_about_a_namesake_leaves_the_requester_out(self):
        with self.model(self.query(参会人=["王芳"])), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 帮我查忙闲：@_user_2 那天下午", sender="ou_w1", mentions=[("ou_w2", "王芳")])
        self.assertEqual(self.calendar.queried, [["ou_w2"]])

    def test_query_about_a_namesake_and_the_requester(self):
        with self.model(self.query(参会人=["王芳"])), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 查忙闲：我和 @_user_2 那天下午", sender="ou_w1", mentions=[("ou_w2", "王芳")])
        self.assertEqual(self.calendar.queried, [["ou_w1", "ou_w2"]])

    def test_query_with_outsiders(self):
        self.share_group()
        with self.model(self.query(参会人=["李小明", "陈晨"]), self.query(参会人=["陈晨"])), \
                self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 查忙闲：李小明、陈晨 那天下午")
            self.assertIn("陈晨 是公司以外的人，查不到忙闲，没有算进去", self.private("ou_a")[-1])
            self.ask(post, "@_user_1 查忙闲：陈晨 那天下午", message_id="om_2")
            self.assertIn("陈晨 是公司以外的人，查不到忙闲", self.private("ou_a")[-1])
        self.assertEqual(self.calendar.queried, [["ou_li"]])

    def test_query_failure_is_said(self):
        self.calendar.before["free"] = self.failing(feishu.FeishuError("x", 99991672))
        with self.model(self.query(参会人=["李小明"])), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 查忙闲：李小明那天下午")
        self.assertIn("没能查到忙闲（飞书应用没有开通日历的权限）", self.private("ou_a")[-1])

    def test_list_and_cli(self):
        with self.model(plan(), plan(主题="另一件")), self.running_server("--auto-draft") as post:
            self.booked(post)
            self.ask(post, "@_user_1 会议列表", message_id="om_l", sender="ou_w1")
            shown = self.private("ou_w1")[-1]
            self.assertIn(f"会议 1「需求评审」{span_text(START, END)}", shown)
            self.assertNotIn("李小明", shown)
            with mock.patch.object(feishu.FeishuAdapter, "send_private_card", side_effect=feishu.FeishuError("x")):
                self.ask(post, ASK, message_id="om_2")
            self.assertIn("审批卡片没能发出", self.private("ou_a")[-1])
        self.assertIn("需求评审", self.run_cli("meeting", "list"))
        self.assertIn("等上级批准", self.run_cli("meeting", "list", "--all"))
        cards = len(self.cards())
        self.run_cli("meeting", "request-approval", "2")
        self.run_cli("meeting", "request-approval", "1", code=1)
        self.assertEqual(len(self.cards()), cards + 1)

    def test_grant_withdrawn_stops_pending_approval(self):
        with self.model(plan()), self.running_server("--auto-draft") as post:
            self.ask(post, ASK)
        item, = self.items()
        self.assertIn("可以约会议的群：g1 -> （无）", self.run_cli("handover", "--meeting-groups", ""))
        for role, actor in (("supervisor", "王经理"), ("department", "部门负责人")):
            self.run_cli("onboard", f"approve-{role}", "--actor", actor)
        with self.assertRaisesRegex(ValueError, "没有授权"):
            self.store.approvals.create_meeting(item["id"], "x")


if __name__ == "__main__":
    unittest.main()
