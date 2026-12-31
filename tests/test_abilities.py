"""功能清单：只写本群的授权，不把没授权的说成能用。用本地假服务，不评价模型答得好不好。"""
import dataclasses
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import abilities as module, feishu  # noqa: E402
from open_ai_coworker.abilities import NEVER, OFF, ON, Service, abilities, render, sources  # noqa: E402
from open_ai_coworker.filings import parse_request as parse_filing  # noqa: E402
from open_ai_coworker.approval_types import ApprovalType  # noqa: E402
from open_ai_coworker.meetings import parse_request as parse_meeting  # noqa: E402
from open_ai_coworker.changes import parse_request as parse_write  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from open_ai_coworker.documents import Document  # noqa: E402
from open_ai_coworker.drafting import generate_reply  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.mailboxes import Mailbox  # noqa: E402
from open_ai_coworker.model import ModelClient  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.practices import parse_practice  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.proposals import parse_remember  # noqa: E402
from open_ai_coworker.todos import parse_command, parse_create  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from test_approvals import FeishuCase  # noqa: E402
import test_autodraft  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

URL = "https://example.feishu.cn/" + "docx/"  # 拆开写，免得脱敏检查当成内部链接
ANSWER, REMEMBER, PRACTICE = "回答问题", "记住团队的规则、方法和事实", "学一套做法"
LEARN, READ, WRITE = "自动了解团队", "根据登记的飞书云文档、多维表格在群里回答", "往登记的资料里写内容"
FILES, TASKS, MEETINGS = "读群里的文件和图片", "建飞书任务并跟进", "查忙闲、约会议"
APPROVALS, SCHEDULE = "查飞书审批进度、代拟审批单", "按时起草消息"
SEARCH = "上网查公开资料"
MINUTES = "读妙记，整理会议结论和待办"
MAKING = "做 PPT 和信息图"
TIMERS = "定时在群里发消息"
EVERYTHING = {ANSWER, REMEMBER, PRACTICE, LEARN, READ, WRITE, FILES, TASKS, MEETINGS, APPROVALS, SCHEDULE,
              SEARCH, MAKING, MINUTES, TIMERS}


def task(name="晨报", group="g1", **kwargs):
    return {"name": name, "group_id": group, "enabled": True, "days": [1, 2], "time": "09:00", **kwargs}


def full(**kwargs):
    """g1 什么都开了；g2 只能提问；g-secret 是敏感群，g-out 是外部群。"""
    groups = ["g1", "g2", "g-secret", "g-out"]
    base = {
        "scopes": ["read:group", "draft:reply"], "group_allowlist": groups, "model_groups": groups,
        "sensitive_groups": ["g-secret"], "external_groups": ["g-out"], "allow_sensitive_model": True,
        "model_host": "h", "model_name": "m", "auto_reply_groups": ["g1"], "auto_learn": True,
        "documents": [Document.create("产品手册", URL + "abc", ["g1"], ["g1"]),
                      Document.create("薪酬表", URL + "def", ["g1", "g2"], askers=["李小明"])],
        "task_groups": ["g1"], "file_groups": ["g1"], "meeting_groups": ["g1", "g-out"],
        "search_groups": ["g1"], "search_host": "s.example.com", "make_groups": ["g1"], "minutes_groups": ["g1"],
        "approval_types": [ApprovalType.create("请假", "CODE-12345", ["g1"])],
    }
    return CoworkerProfile("小同", "产品部", "王经理", **{**base, **kwargs})


def listed(group, service=Service(True, [task()], True), images=True, **kwargs):
    return {a.name: a for a in abilities(
        Onboarding(full(**kwargs), status=ACTIVE), group, "h", "m", images, service)}


def in_state(found, state):
    return {name for name, item in found.items() if item.state == state}


class ListTest(unittest.TestCase):
    def test_fully_granted_group(self):
        self.assertEqual(in_state(listed("g1"), ON), EVERYTHING)

    def test_only_what_is_granted_here(self):
        found = listed("g2")
        self.assertEqual(in_state(found, ON), {ANSWER, REMEMBER, PRACTICE, LEARN, TIMERS})
        self.assertEqual(in_state(found, OFF), EVERYTHING - in_state(found, ON))
        self.assertIn("要经负责人批准", found[ANSWER].usage)
        self.assertIn("直接发出", listed("g1")[ANSWER].usage)

    def test_guarded_groups_are_not_told_to_ask_the_admin(self):
        self.assertEqual(in_state(listed("g-secret"), NEVER), {WRITE, TASKS, MEETINGS, APPROVALS, SEARCH, MAKING, MINUTES,
                                                                TIMERS})
        outside = listed("g-out")
        self.assertEqual(in_state(outside, NEVER), {PRACTICE, LEARN, READ, WRITE, FILES, TASKS, APPROVALS, SEARCH,
                                                    MAKING, MINUTES, TIMERS})
        self.assertIn("只有本公司的同事", outside[MEETINGS].usage)

    def test_never_matches_what_the_profile_refuses(self):
        """说「不能开通」的，档案确实不让授权；说「还没开通」的，确实能授权。"""
        for group in ("g-secret", "g-out"):
            found = listed(group, meeting_groups=[], task_groups=[], file_groups=[], documents=[], approval_types=[],
                           search_groups=[], search_host="", make_groups=[], minutes_groups=[])
            for name, grant in {
                TASKS: {"task_groups": [group]}, MEETINGS: {"meeting_groups": [group]},
                FILES: {"file_groups": [group]}, SEARCH: {"search_groups": [group]}, MINUTES: {"minutes_groups": [group]},
                MAKING: {"make_groups": [group]},
                READ: {"documents": [Document.create("甲", URL + "a", [group])]},
                WRITE: {"documents": [Document.create("甲", URL + "a", [group], [group])]},
                APPROVALS: {"approval_types": [ApprovalType.create("请假", "CODE-12345", [group])]},
            }.items():
                with self.subTest(group=group, name=name):
                    if found[name].state == NEVER:
                        with self.assertRaises(ValueError):
                            full(**grant)
                    else:
                        self.assertEqual(found[name].state, OFF)
                        full(**grant)

    def test_restricted_documents_and_other_groups_stay_hidden(self):
        for group in ("g1", "g2"):
            onboarding = Onboarding(full(), status=ACTIVE)
            text = render(list(listed(group).values()), sources(onboarding, group, "h", "m"))
            for hidden in ("薪酬表", "李小明", "王经理", "g1", "g2", "g-secret", "g-out", URL):
                self.assertNotIn(hidden, text)
        self.assertNotIn("产品手册", text)  # 只登记给 g1

    def test_private_features_are_neither_confirmed_nor_denied(self):
        def text(**kwargs):
            return render(list(listed("g2", **kwargs).values()),
                          sources(Onboarding(full(**kwargs), status=ACTIVE), "g2", "h", "m"))
        self.assertIn("不要说有或没有", text())
        self.assertEqual(text(), text(private_chat_users=["李小明"],
                                      mailboxes=[Mailbox.create("客服", "help@example.com", ["李小明"])]))

    def test_shared_memory_is_mentioned_without_naming_groups(self):
        onboarding = Onboarding(full(memory_circles=[["g1", "g2"]]), status=ACTIVE)
        text = "".join(sources(onboarding, "g2", "h", "m"))
        self.assertIn("互通记忆的群记下的", text)
        self.assertNotIn("g1", text)
        self.assertNotIn("互通", "".join(sources(Onboarding(full(), status=ACTIVE), "g2", "h", "m")))

    def test_startup_options(self):
        off = listed("g1", Service())
        self.assertEqual(in_state(off, OFF), {REMEMBER, PRACTICE, SCHEDULE, TIMERS})
        unknown = listed("g1", None)
        self.assertEqual(set(unknown), EVERYTHING - {REMEMBER, PRACTICE, SCHEDULE, TIMERS})

    def test_only_tasks_that_will_run_here(self):
        for item in (task(group="g2"), task(enabled=False), task(patrol=True),  # 没授权巡检
                     task(text="早"), task(date="2026-01-05")):  # 固定内容不是起草；一次性的已经过了
            self.assertEqual(listed("g1", Service(True, [item]))[SCHEDULE].state, OFF)
        self.assertIn("找遗漏（周一、周二 09:00）", listed(
            "g1", Service(True, [task("找遗漏", patrol=True)]), patrol_groups=["g1"])[SCHEDULE].usage)
        self.assertNotIn("晨报", listed("g-out", Service(True, [task(group="g-out")]))[SCHEDULE].usage)

    def test_unreadable_file_kinds(self):
        with mock.patch.object(module, "pdf_available", return_value=False):
            self.assertIn("读不了PDF、图片", listed("g1", images=False)[FILES].usage)
        with mock.patch.object(module, "pdf_available", return_value=True):
            self.assertNotIn("读不了", listed("g1")[FILES].usage)

    def test_advertised_formats_are_recognised(self):
        """清单教的说法，程序要真的认得。"""
        usage = {name: item.usage for name, item in listed("g1").items()}
        for name, phrase, parse in (
            (REMEMBER, "记住：要记的内容", parse_remember),
            (WRITE, "更新「资料名称」：要写的内容", parse_write),
            (TASKS, "建任务：做什么，谁负责，哪天之前", parse_create),
            (TASKS, "任务列表", parse_command),
            (MEETINGS, "查忙闲：谁，哪段时间", parse_meeting),
            (MEETINGS, "约会议：主题，参会人，哪天几点，开多久", parse_meeting),
            (APPROVALS, "我的审批", lambda text: parse_filing(text, ["审批名称"])),
            (APPROVALS, "提交审批「审批名称」：要填的内容", lambda text: parse_filing(text, ["审批名称"])),
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, usage[name])
                self.assertTrue(parse(phrase))
        self.assertTrue(parse_practice("记住做法：名称\n什么时候用：……\n步骤：……"))

    def test_new_profile_options_are_considered(self):
        """档案多了授权项时在这里失败：先想好要不要写进功能清单，再加进来。"""
        in_list = {"external_groups", "sensitive_groups", "patrol_groups", "auto_reply_groups", "auto_learn",
                   "documents", "task_groups", "file_groups", "meeting_groups", "approval_types",
                   "memory_circles", "exemptions", "search_groups", "search_host", "make_groups", "minutes_groups",
                   "confirm_topics"}  # 只说有些话题要先确认，不说是哪些
        not_in_list = {"name", "department", "supervisor", "collaborators", "scopes", "group_allowlist",
                       "department_approver", "draft_approvers", "allow_same_approver", "approver_ids", "model_host",
                       "model_name", "model_groups", "allow_sensitive_model",
                       "private_chat_users", "mailboxes"}  # 后两项只在私聊里办、只对点名的人开放
        self.assertEqual({f.name for f in dataclasses.fields(CoworkerProfile)}, in_list | not_in_list)


class PromptTest(TempDirCase, FakeServerCase):
    def ask(self, scheduled=False):
        url, calls = self.serve(reply())
        client = ModelClient(url, "m")
        onboarding = Onboarding(full(model_host=client.host), status=ACTIVE)
        store = Store(str(self.dir))
        generate_reply(lambda: onboarding, "g2", "你有哪些功能？", client, Inbox(self.dir / "inbox.jsonl"),
                       store.memory, UsageLog(self.dir / "usage.jsonl"), scheduled=scheduled,
                       service=Service(True))
        return json.loads(calls[-1][2])["messages"][0]["content"]

    def test_sent_with_questions_only(self):
        system = self.ask()
        self.assertIn(f"能用的：\n- {ANSWER}：", system)
        self.assertRegex(system, f"还没开通的（要用请找管理员）：.*{TASKS}")
        self.assertIn("清单里没有的功能就说在群里没有", system)
        self.assertNotIn("功能清单", self.ask(scheduled=True))


class ServeTest(FeishuCase, FakeServerCase):
    def test_list_follows_startup_options(self):
        """真实启动服务：启动选项和定时任务要传到清单里。"""
        url, calls = self.serve(reply("我能……"))
        inner = feishu.urllib_transport

        def transport(method, target, headers, body):
            if target.endswith("/bot/v3/info"):
                return {"code": 0, "bot": {"open_id": test_autodraft.BOT}}
            if target.endswith("/reply"):
                return {"code": 0, "data": {}}
            return inner(method, target, headers, body)

        self.init("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1", "--force")
        self.store.schedules.add("晨报", "g1", "09:00", "1-5", "写晨报", "admin")
        with mock.patch.object(feishu, "urllib_transport", transport), \
                mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": url}):
            for number, (options, on) in enumerate((((), False), (("--teach", "--schedule"), True)), 1):
                with self.subTest(options=options), self.running_server("--auto-draft", *options) as post:
                    post("", payload=test_autodraft.EndToEndTest.event("@_user_1 你会什么？", message_id=f"om_{number}"))
                    test_autodraft.EndToEndTest.wait_for(self, lambda: len(calls) == number)
                system = json.loads(calls[-1][2])["messages"][0]["content"]
                self.assertEqual(f"- {REMEMBER}：" in system, on)
                self.assertEqual("晨报（周一、周二、周三、周四、周五 09:00）" in system, on)


if __name__ == "__main__":
    unittest.main()
