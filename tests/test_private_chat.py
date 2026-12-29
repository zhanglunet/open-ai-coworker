"""私聊问答：谁能问、能问到哪些群、不留在收件箱、失败与授权收回。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import InboundMessage, feishu  # noqa: E402
from open_ai_coworker.autodraft import JobQueue  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, AUTH_FEISHU, Onboarding  # noqa: E402
from open_ai_coworker.permissions import (  # noqa: E402
    authorize_auto_reply, authorize_draft, authorize_private_chat, authorize_private_reply,
)
from open_ai_coworker.private_chat import FAILED_NOTE, NEW_CHAT_NOTE, parse_new_chat, private_question  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from test_autodraft import EndToEndTest as AutoDraftEndToEnd  # noqa: E402

WANG = {"id": "p1", "name": "王经理", "open_id": "ou_wang"}
CHAT = "oc_p2p"


def profile(**kwargs):
    base = {
        "name": "小同", "department": "产品部", "supervisor": "王经理",
        "scopes": ["read:group", "draft:reply"],
        "group_allowlist": ["g1", "g2", "g-secret", "g-out", "g-read"],
        "sensitive_groups": ["g-secret"], "external_groups": ["g-out"],
        "model_host": "m.example.com", "model_name": "m", "allow_sensitive_model": True,
        "model_groups": ["g1", "g2", "g-secret", "g-out"], "private_chat_users": ["王经理"],
    }
    return CoworkerProfile(**{**base, **kwargs})


def draft(**kwargs):
    return {"group_id": CHAT, "created_by": "小同", "reply_to": "om_1", "private_to": "p1",
            "source_groups": ["g1"], **kwargs}


class PolicyTest(unittest.TestCase):
    def test_off_by_default_and_shown_on_card(self):
        self.assertEqual(CoworkerProfile.from_dict(profile().to_dict()), profile())
        old = profile().to_dict()
        del old["private_chat_users"]
        self.assertEqual(CoworkerProfile.from_dict(old).private_chat_users, [])
        self.assertIn("可以私聊向它提问", "\n".join(_profile_lines(profile())))
        self.assertNotIn("私聊", "\n".join(_profile_lines(profile(private_chat_users=[]))))
        with self.assertRaises(ValueError):
            CoworkerProfile("小同", "产品部", "王经理", private_chat_users=["王经理"])

    def test_who_may_ask(self):
        active = Onboarding(profile(), status=ACTIVE)
        self.assertTrue(authorize_private_chat(active, WANG).allowed)
        for person in (None, {**WANG, "name": "李小明"}):
            self.assertFalse(authorize_private_chat(active, person).allowed)
        self.assertFalse(authorize_private_chat(Onboarding(profile()), WANG).allowed)
        self.assertFalse(authorize_private_chat(
            Onboarding(profile(scopes=["read:group"]), status=ACTIVE), WANG).allowed)

    def test_feishu_mode_pins_the_account(self):
        for ids, allowed in (({"王经理": "p1"}, True), ({"王经理": "p0"}, False), ({}, False)):
            onboarding = Onboarding(profile(approver_ids=ids), status=ACTIVE, auth_mode=AUTH_FEISHU)
            self.assertEqual(authorize_private_chat(onboarding, WANG).allowed, allowed)

    def test_reply_only_to_asker_and_not_through_other_gates(self):
        active = Onboarding(profile(), status=ACTIVE)
        self.assertTrue(authorize_private_reply(active, WANG, draft()).allowed)
        for item in (
            draft(private_to="p2"), draft(private_to=""), draft(reply_to=""),
            draft(created_by="王经理"), draft(allow_mentions=True),
            draft(source_groups=["g-secret"]), draft(source_groups=["g-out"]),
            draft(source_groups=["g-read"]),
        ):
            self.assertFalse(authorize_private_reply(active, WANG, item).allowed, item)
        for gate in (authorize_draft, authorize_auto_reply):
            self.assertFalse(gate(active, draft()).allowed)

    def test_only_text_from_people(self):
        def item(text="谁负责官网？", **kwargs):
            return InboundMessage("feishu", CHAT, "ou_wang", text, **{
                "message_id": "om_1", "chat_type": "p2p", "sender_type": "user", **kwargs})

        self.assertEqual(private_question(item(" 谁负责官网？ ")), "谁负责官网？")
        for bad in (item(" "), item(chat_type="group"), item(sender_type="app"),
                    item(message_type="image"), item(message_id="")):
            self.assertEqual(private_question(bad), "")


    def test_new_chat_wording(self):
        for text in ("新对话", " 新对话。", "开始新对话", "开个新话题", "新的会话！"):
            self.assertEqual(parse_new_chat(text), "", text)
        self.assertEqual(parse_new_chat("新对话：官网谁负责？"), "官网谁负责？")
        self.assertEqual(parse_new_chat("新对话\n官网谁负责？"), "官网谁负责？")
        for text in ("新对话是什么意思", "怎么开新对话？", "新话题群谁管", ""):
            self.assertIsNone(parse_new_chat(text), text)


class EndToEndTest(AutoDraftEndToEnd):
    """继承的用例确认群里的流程不变。g1、g2 普通群，王经理只在 g1、g-secret、g-out。"""

    def setUp(self):
        super().setUp()
        self.members = {"g1": ["ou_wang", "ou_li"], "g2": ["ou_li"],
                        "g-secret": ["ou_wang"], "g-out": ["ou_wang"], "g-new": ["ou_wang"]}
        self.broken = set()  # 查成员会失败的群
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if "/im/v1/chats?" in url:
                return {"code": 0, "data": {"items": [
                    {"chat_id": g, "name": f"名称{g}", "external": g == "g-out"}
                    for g in self.members]}}
            if "/members?" in url:
                group = url.split("/chats/")[1].split("/")[0]
                if group in self.broken:
                    return {"code": 99991672, "msg": "denied"}
                return {"code": 0, "data": {"items": [
                    {"member_id": m, "name": m} for m in self.members[group]]}}
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, users="王经理", *extra):
        self.init("--groups", "g1,g2,g-secret,g-out", "--sensitive-groups", "g-secret",
                  "--external-groups", "g-out", "--allow-sensitive-model",
                  "--model-host", "127.0.0.1", "--model-name", "m",
                  "--model-groups", "g1,g2,g-secret,g-out", "--private-chat", users, "--force",
                  *extra)

    def learn(self, group, content):
        self.store.learned.apply(group, [{
            "replaces": None, "kind": "分工", "content": content,
            "sources": [{"message_id": "om_s", "time": time.time(), "speaker": "李小明"}],
        }], time.time())

    def private(self, text="谁负责官网？", sender="ou_wang", message_id="om_p", age=0, chat=CHAT):
        payload = self.event(text, message_id=message_id, chat=chat, age=age)
        payload["event"]["sender"]["sender_id"]["open_id"] = sender
        payload["event"]["message"].update(chat_type="p2p", mentions=[])
        return payload

    def ask(self, *payloads, args=("--auto-draft",)):
        out = io.StringIO()
        with contextlib.redirect_stderr(out), self.running_server(*args) as post:
            for payload in payloads:
                done = len(self.jobs())
                post("", payload=payload)
                self.wait_for(lambda: len(self.jobs()) > done and all(
                    job["status"] not in ("queued", "running") for job in self.jobs()))
        self.errors = out.getvalue()
        return self.jobs()[-1]

    def prompt(self, index=-1):
        system, user = json.loads(self.calls[index][2])["messages"]
        return system["content"], json.loads(user["content"])

    def test_answers_with_own_groups_only(self):
        self.grant("王经理", "--auto-learn")
        for group in ("g1", "g2", "g-secret", "g-out"):
            self.learn(group, f"整理{group}")
            self.store.memory.add("fact", f"记忆{group}", "x", source_group=group)
        self.store.memory.add("fact", "通用记忆", "x")
        self.store.requirements.set("先说结论", "王经理")
        # 停掉自动读群，免得它的模型调用混进来
        with mock.patch("open_ai_coworker.cli.Learner.step"):
            job = self.ask(self.private())
        self.assertEqual((job["status"], job["question"]), ("done", ""))
        self.assertEqual(self.replies, [("om_p", "下周三发布")])
        self.assertEqual(self.sent, [])  # 没有审批卡片
        system, material = self.prompt()
        self.assertEqual([(m["群"], m["内容"]) for m in material["团队情况"]],
                         [("名称g1", "整理g1")])
        self.assertEqual(material["要回复的问题"], "谁负责官网？")
        for text in ("记忆g1", "通用记忆", "先说结论", "同事王经理"):
            self.assertIn(text, system)
        for text in ("g2", "g-secret", "g-out", "ou_wang", CHAT):
            self.assertNotIn(text, json.dumps(self.prompt(), ensure_ascii=False))

        saved = self.store.drafts.get(job["draft_id"])  # 回复留记录
        self.assertEqual((saved["status"], saved["decided_by"], saved["question"],
                          saved["source_groups"]), ("sent", "auto_reply", "谁负责官网？", ["g1"]))
        self.assertFalse((self.dir / "inbox.jsonl").exists())  # 私聊不进收件箱
        actions = [e["action"] for e in self.store.audit.tail(5)]
        self.assertIn("draft.auto_approve", actions)
        self.assertIn("draft.send", actions)

    def test_learned_needs_auto_learn(self):
        self.grant()
        self.learn("g1", "整理g1")
        self.ask(self.private())
        self.assertNotIn("团队情况", self.prompt()[1])

    def test_others_are_ignored(self):
        self.grant()
        with self.running_server("--auto-draft") as post:
            post("", payload=self.private(sender="ou_li"))
            post("", payload=self.private(sender="ou_stranger"))
        self.assertEqual((self.jobs(), self.calls, self.sent, self.replies), ([], [], [], []))
        self.assertFalse((self.dir / "inbox.jsonl").exists())

    def test_requirements_command_still_works(self):
        self.grant()
        with self.running_server("--auto-draft") as post:
            post("", payload=self.private("工作要求"))
            self.wait_for(lambda: self.sent)
        self.assertIn("现在的工作要求", self.sent[0][3]["text"])
        self.assertEqual((self.jobs(), self.calls), ([], []))

    def test_needs_auto_draft_switch(self):
        self.grant()
        with self.running_server() as post:
            post("", payload=self.private())
        self.assertEqual(self.jobs(), [])

    def test_leaving_a_group_hides_it_and_earlier_answers(self):
        self.grant()
        self.store.memory.add("fact", "记忆g1", "x", source_group="g1")
        self.ask(self.private(), self.private("那什么时候完成？", message_id="om_p2"),
                 self.private("换个人问", message_id="om_p3", chat="oc_other"))
        self.assertEqual(self.prompt(1)[1]["之前的问答"], [{"问": "谁负责官网？", "答": "下周三发布"}])
        self.assertNotIn("之前的问答", self.prompt(2)[1])
        self.members["g1"].remove("ou_wang")
        self.ask(self.private("还有呢？", message_id="om_p4"))
        system, material = self.prompt()
        self.assertNotIn("记忆g1", system)
        self.assertNotIn("之前的问答", material)

    def test_new_chat_drops_earlier_answers(self):
        self.grant()
        self.store.memory.add("fact", "记忆g1", "x", source_group="g1")
        self.ask(self.private(age=30))
        start = self.private("新对话", message_id="om_n", age=20)
        with self.running_server("--auto-draft") as post:
            post("", payload=start)
            post("", payload=start)  # 重复推送只说一次
            post("", payload=self.private("新对话", sender="ou_li", message_id="om_n2"))  # 没点名的不回应
        self.assertEqual(self.sent, [("open_id", "ou_wang", "text", {"text": NEW_CHAT_NOTE})])
        self.assertEqual(len(self.calls), 1)  # 不调用模型
        self.ask(self.private("什么时候完成？", message_id="om_p2", age=10))
        system, material = self.prompt()
        self.assertNotIn("之前的问答", material)
        self.assertIn("记忆g1", system)
        self.ask(self.private("还有呢？", message_id="om_p3", age=5))
        self.assertEqual([item["问"] for item in self.prompt()[1]["之前的问答"]], ["什么时候完成？"])
        # 说「新对话」之前问的、之后才轮到处理的，仍接着原来的
        self.ask(self.private("那谁来做？", message_id="om_p4", age=25))
        self.assertEqual([item["问"] for item in self.prompt()[1]["之前的问答"]], ["谁负责官网？"])
        self.ask(self.private("新对话：官网呢？", message_id="om_p5"))
        self.assertEqual(self.prompt()[1]["要回复的问题"], "官网呢？")
        self.assertNotIn("之前的问答", self.prompt()[1])
        self.assertEqual(len(self.store.drafts.list("sent")), 5)  # 记录都在

    def resume(self, message_id):
        """上次存完并放行了草稿、还没发出就中断，重启后接着处理。"""
        person = self.store.people.find_active(name="王经理")["id"]
        JobQueue(self.dir / "jobs.json").add(InboundMessage(
            "feishu", CHAT, "ou_wang", "问题", message_id), "问题", person)
        saved = self.store.drafts.add(
            f"已存{message_id}", CHAT, "小同", reply_to=message_id, question="问题",
            private_to=person, source_groups=["g1"])
        self.store.drafts.approve_auto(saved["id"], "")
        with contextlib.redirect_stderr(io.StringIO()), self.running_server("--auto-draft"):
            self.wait_for(lambda: self.jobs()[-1]["status"] not in ("queued", "running"))
        return self.jobs()[-1]["status"]

    def test_interrupted_reply_rechecks_membership(self):
        self.grant()
        self.assertEqual(self.resume("om_r1"), "done")
        self.members["g1"].remove("ou_wang")
        self.assertEqual(self.resume("om_r2"), "skipped")
        self.assertEqual((self.replies, self.calls), ([("om_r1", "已存om_r1")], []))

    def test_groups_option_narrows(self):
        self.grant()
        self.members["g2"].append("ou_wang")
        for group in ("g1", "g2"):
            self.store.memory.add("fact", f"记忆{group}", "x", source_group=group)
        self.ask(self.private(), args=("--auto-draft", "--groups", "g2"))
        self.assertIn("记忆g2", self.prompt()[0])
        self.assertNotIn("记忆g1", self.prompt()[0])

    def test_membership_unknown(self):
        self.grant()
        self.members["g2"].append("ou_wang")
        self.store.memory.add("fact", "记忆g1", "x", source_group="g1")
        self.broken = {"g1"}
        self.assertEqual(self.ask(self.private())["status"], "done")  # 只少用这一个群
        self.assertNotIn("记忆g1", self.prompt()[0])
        self.broken = {"g1", "g2"}  # 都查不到就不答，不当作不在任何群里
        self.assertEqual(self.ask(self.private(message_id="om_p2"))["status"], "failed")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sent, [("open_id", "ou_wang", "text", {"text": FAILED_NOTE})])

    def test_quota_note(self):
        self.grant()
        with mock.patch.dict("os.environ", {"COWORKER_MODEL_DAILY_LIMIT": "0"}):
            self.assertEqual(self.ask(self.private())["status"], "skipped")
        self.assertEqual(self.sent[0][:3], ("open_id", "ou_wang", "text"))
        self.assertIn("今天的模型额度用完了", self.sent[0][3]["text"])

    def test_stale_question_not_answered(self):
        self.grant()
        self.assertEqual(self.ask(self.private(age=3600))["status"], "skipped")
        self.assertEqual((self.calls, self.sent[0][3]), ([], {"text": FAILED_NOTE}))

    def test_grant_withdrawn_while_generating(self):
        self.grant()
        inner = feishu.FeishuAdapter.joined_chats

        def withdraw(adapter):
            self.grant("")
            return inner(adapter)

        with mock.patch.object(feishu.FeishuAdapter, "joined_chats", withdraw):
            self.assertEqual(self.ask(self.private())["status"], "skipped")
        self.assertEqual((self.calls, self.replies, self.sent), ([], [], []))  # 也不再私聊

    def test_send_failure_is_not_resendable_from_cli(self):
        self.grant()
        with mock.patch.object(feishu.FeishuAdapter, "send_text",
                               side_effect=feishu.FeishuError("HTTP 500")):
            job = self.ask(self.private())
        self.assertEqual(job["status"], "failed")
        self.assertNotIn("send-draft", job["reason"])
        self.assertEqual(self.cli("feishu", "send-draft", job["draft_id"], "--by", "王经理"), 1)
        self.assertEqual(self.replies, [])

    def test_grant_with_handover(self):
        self.assertEqual(self.cli("handover", "--private-chat", "王经理,李小明"), 0)
        after = self.store.load_onboarding()
        self.assertEqual((after.status, after.profile.private_chat_users),
                         ("pending_supervisor", ["王经理", "李小明"]))
        self.assertEqual(self.cli("handover", "--supervisor", "李小明"), 0)  # 原上级不留权限
        self.assertEqual(self.store.load_onboarding().profile.private_chat_users, ["李小明"])
        self.assertEqual(self.cli("handover", "--private-chat", ""), 0)
        self.assertEqual(self.store.load_onboarding().profile.private_chat_users, [])

    def test_feishu_mode_pins_asker(self):
        self.assertEqual(self.cli("handover", "--department-approver", "李小明",
                                  "--private-chat", "王经理"), 0)
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)
        ids = self.store.load_onboarding().profile.approver_ids
        self.assertEqual(set(ids), {"王经理", "李小明"})
        self.assertEqual(self.cli("handover", "--private-chat", "没绑定的人"), 1)


del AutoDraftEndToEnd  # 避免在本文件里重复运行原用例类

if __name__ == "__main__":
    unittest.main()
