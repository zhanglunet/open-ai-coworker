"""群里提出的记忆：识别「记住……」、上级审批、写入、隔离。飞书为本地模拟。"""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import InboundMessage, PermissionPolicy, feishu  # noqa: E402
from open_ai_coworker.proposals import (  # noqa: E402
    MAX_CONTENT_CHARS,
    MAX_PENDING_PER_DAY,
    parse_remember,
)
from test_approvals import ApprovalCase, FeishuCase  # noqa: E402

BOT = "ou_bot"


def message(message_id="om_1", group="g1", sender="ou_a"):
    return InboundMessage("feishu", group, sender, "", message_id)


class ParseTest(unittest.TestCase):
    def test_requests(self):
        for text, expected in {
            "记住周报周四 17 点前交": ("fact", "周报周四 17 点前交"),
            "请记住：发布前先跑回归": ("fact", "发布前先跑回归"),
            "帮我记住一下，周五不发布": ("fact", "周五不发布"),
            "记住没有审批不能发布": ("fact", "没有审批不能发布"),
            "记住：了解客户再报价": ("fact", "了解客户再报价"),
            "记住规则：周五不发布": ("rule", "周五不发布"),
            "记住方法: 先看日志\n再重启": ("skill", "先看日志\n再重启"),
            "记住规则很重要": ("fact", "规则很重要"),
            "记住": ("fact", ""),
        }.items():
            self.assertEqual(parse_remember(text), expected, text)

    def test_not_requests(self):
        for text in ("", "记住了吗？", "你记住了什么", "记住没有？", "记住吗", "怎么才能让你记住这件事",
                     "什么时候发布？"):
            self.assertIsNone(parse_remember(text), text)


class ProposalCase(ApprovalCase):
    def propose(self, content="周报周四交", **kwargs):
        return self.store.proposals.add(message(**kwargs), "fact", content)

    def request(self, proposal):
        return self.store.approvals.create_memory(proposal["id"], "ou_a").request["id"]

    def decide(self, request_id, decision="approve", open_id="ou_wang"):
        return self.store.approvals.decide(request_id, decision, open_id, "ev_1")


class StoreTest(ProposalCase):
    def test_limits_and_dedup(self):
        for content in ("", " <at user_id=\"all\"></at> ", "长" * (MAX_CONTENT_CHARS + 1)):
            with self.assertRaises(ValueError):
                self.propose(content)
        first = self.propose()
        self.assertEqual(self.propose("别的"), first)
        for i in range(1, MAX_PENDING_PER_DAY):
            self.propose(message_id=f"om_x{i}")
        with self.assertRaises(ValueError):
            self.propose(message_id="om_more")
        self.store.proposals._clock = lambda: time.time() + 86400
        self.propose(message_id="om_more")  # 前一天的不再计入

    def test_retry_after_interruption_writes_once(self):
        proposal = self.propose()
        request_id = self.request(proposal)
        with mock.patch("open_ai_coworker.proposals.write_json", side_effect=OSError):
            with self.assertRaises(OSError):  # 已写记忆，未及更新提议状态
                self.decide(request_id)
        self.assertEqual(self.store.proposals.get(proposal["id"])["status"], "pending")
        self.assertTrue(self.decide(request_id).approved)
        self.assertEqual(len(self.store.memory.list()), 1)

    def test_reject_after_interrupted_approval_withdraws_memory(self):
        proposal = self.propose()
        request_id = self.request(proposal)
        write = "open_ai_coworker.proposals.write_json"
        with mock.patch(write, side_effect=OSError), self.assertRaises(OSError):
            self.decide(request_id)
        with mock.patch(write, side_effect=OSError), self.assertRaises(OSError):
            self.decide(request_id, "reject")  # 撤回后又中断，仍可改为批准
        self.assertEqual(self.store.memory.list(), [])
        with mock.patch(write, side_effect=OSError), self.assertRaises(OSError):
            self.decide(request_id)
        self.assertEqual(len(self.store.memory.list()), 1)
        self.assertTrue(self.decide(request_id, "reject").decided)
        self.assertEqual(self.store.memory.list(), [])
        kept = self.store.memory.list(include_superseded=True)
        self.assertEqual([e["status"] for e in kept], ["withdrawn", "withdrawn"])


class DecideTest(ProposalCase):
    def test_not_effective_until_supervisor_approves(self):
        proposal = self.propose()
        request_id = self.request(proposal)
        self.assertEqual(self.store.memory.list(), [])
        for open_id in ("ou_a", "ou_li", ""):  # 提出人和其他人都不能批准
            self.assertFalse(self.decide(request_id, open_id=open_id).decided)
        self.assertEqual(self.store.memory.list(), [])
        self.assertTrue(self.decide(request_id).approved)
        self.assertFalse(self.decide(request_id).decided)
        [entry] = self.store.memory.list()
        self.assertEqual((entry["content"], entry["source_group"]), ("周报周四交", "g1"))
        self.assertEqual(entry["source"], "ou_a 在群里提出，王经理 批准")
        propose, audit = [e for e in self.store.audit.all() if e["action"].startswith("memory.")]
        self.assertEqual((propose["action"], propose["actor"]), ("memory.propose", "ou_a"))
        self.assertEqual((audit["action"], audit["actor"], audit["auth"], audit["via"]),
                         ("memory.approve", "王经理", "verified", "feishu_card"))
        self.assertIn(entry["id"], audit["detail"])
        self.assertNotIn("周报", json.dumps([propose, audit], ensure_ascii=False))

    def test_reject(self):
        proposal = self.propose()
        self.assertTrue(self.decide(self.request(proposal), "reject").decided)
        self.assertEqual(self.store.memory.list(), [])
        with self.assertRaises(ValueError):
            self.request(proposal)

    def test_changed_content_denied(self):
        request_id = self.request(self.propose())
        path = self.store.proposals.path
        data = json.loads(path.read_text(encoding="utf-8"))
        data[0]["content"] = "别的内容"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(self.decide(request_id).decided)
        self.assertEqual(self.store.memory.list(), [])

    def test_suspended_or_group_removed(self):
        proposal = self.propose()
        request_id = self.request(proposal)
        self.cli("onboard", "suspend", "--actor", "admin")
        self.assertFalse(self.decide(request_id).decided)
        with self.assertRaises(ValueError):
            self.request(proposal)
        self.init("--force", "--groups", "g2", "--sensitive-groups", "")
        self.assertFalse(self.decide(request_id).decided)
        self.assertEqual(self.store.memory.list(), [])

    def test_sensitive_group_stays_isolated(self):
        ticket = self.store.approvals.create_memory(
            self.propose(group="g-secret")["id"], "ou_a")
        self.assertIn("来自敏感群，只在该群使用", ticket.lines)
        self.assertTrue(self.decide(ticket.request["id"]).approved)
        policy = PermissionPolicy(self.store.load_onboarding().profile)
        self.assertEqual(self.store.memory.list_for_group("g1", policy), [])
        self.assertEqual(len(self.store.memory.list_for_group("g-secret", policy)), 1)

    def test_extra_draft_approver_cannot_approve_memory(self):
        self.init("--force", "--draft-approvers", "李小明")
        self.assertFalse(self.decide(self.request(self.propose()), open_id="ou_li").decided)


class TeachCase(FeishuCase):
    def setUp(self):
        super().setUp()
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if url.endswith("/bot/v3/info"):
                return {"code": 0, "bot": {"open_id": BOT}}
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def event(text, message_id="om_q", sender="ou_a", chat="g1", mention=BOT):
        return {
            "header": {"event_type": "im.message.receive_v1", "token": "verify-me"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": sender}},
                "message": {
                    "chat_id": chat, "message_id": message_id, "chat_type": "group",
                    "content": json.dumps({"text": text}),
                    "mentions": [
                        {"key": "@_user_1", "id": {"open_id": mention}, "name": "小同"},
                        {"key": "@_user_2", "id": {"open_id": "ou_li"}, "name": "李小明"},
                    ],
                },
            },
        }

    def wait_sent(self, count):
        """卡片和通知在响应飞书之后才发，须等一下。"""
        deadline = time.monotonic() + 30
        while len(self.sent) < count:
            self.assertLess(time.monotonic(), deadline, "等待超时")
            time.sleep(0.01)

    def texts(self):
        return [(s[1], s[3]["text"]) for s in self.sent if s[2] == "text"]


class EndToEndTest(TeachCase):
    def test_teach_approve_and_notify(self):
        event = self.event("@_user_1 记住 @_user_2 负责发布")
        with self.running_server("--teach") as post:
            post("", payload=event)
            self.wait_sent(2)
            post("", payload=event)  # 平台重复推送，不再发卡片
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.store.memory.list(), [])
            [(to, text)] = self.texts()
            self.assertEqual(to, "ou_a")
            self.assertIn("李小明 负责发布", text)
            self.assertIn("批准后才会记住", text)
            self.sent.pop()
            self.assertEqual(self.sent[-1][3]["body"]["elements"][0],
                             {"tag": "person", "user_id": "ou_a", "size": "small", "show_name": True})
            approve, _ = self.pop_card()
            post("", payload=self.click(approve))
            self.assertEqual(post.body["toast"]["content"], "已批准（王经理）")
        self.assertEqual([e["content"] for e in self.store.memory.list()], ["李小明 负责发布"])
        [(to, text)] = self.texts()
        self.assertEqual(to, "ou_a")
        self.assertIn("已记入团队记忆", text)
        self.assertEqual({s[0] for s in self.sent}, {"open_id"})  # 群里没有任何消息

    def test_external_group_not_told_supervisor_name(self):
        self.init("--force", "--groups", "g1", "--sensitive-groups", "",
                  "--external-groups", "g1")
        with self.running_server("--teach") as post:
            post("", payload=self.event("@_user_1 记住周五交付"))
            self.wait_sent(2)
            [(_, text)] = self.texts()
        self.assertIn("已提交给 负责人 审批", text)
        self.assertNotIn("王经理", text)

    def test_teach_with_rich_text(self):
        event = self.event("")
        event["event"]["message"].update(message_type="post", content=json.dumps({
            "title": "", "content": [
                [{"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " 记住方法："}],
                [{"tag": "text", "text": "1. 先看日志"}],
                [{"tag": "text", "text": "2. 再找"}, {"tag": "at", "user_id": "@_user_2"}]]}))
        with self.running_server("--teach") as post:
            post("", payload=event)
            self.wait_sent(2)
        [proposal] = self.store.proposals.list()
        self.assertEqual((proposal["kind"], proposal["content"]),
                         ("skill", "1. 先看日志\n2. 再找李小明"))

    def test_reject_notifies(self):
        with self.running_server("--teach") as post:
            post("", payload=self.event("@_user_1 记住周五发布"))
            self.wait_sent(2)
            self.sent.pop()
            _, reject = self.pop_card()
            post("", payload=self.click(reject))
            self.assertIn("不会记入团队记忆", json.dumps(post.body, ensure_ascii=False))
        self.assertIn("没有获批", self.texts()[0][1])
        self.assertEqual(self.store.memory.list(), [])

    def test_supervisor_also_confirms_on_card(self):
        with self.running_server("--teach") as post:
            post("", payload=self.event("@_user_1 记住周五不发布", sender="ou_wang"))
            self.wait_sent(2)
            self.sent.pop()
            approve, _ = self.pop_card()
            post("", payload=self.click(approve))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.memory.list()[0]["source"], "王经理 在群里提出，王经理 批准")

    def test_ignored(self):
        with self.running_server("--teach") as post:
            for event in (
                self.event("@_user_1 记住了吗？", "om_a"),
                self.event("@_user_1 记住周五发布", "om_b", chat="gX"),
                self.event("@_user_1 记住周五发布", "om_c", mention="ou_other"),
                self.event("记住周五发布", "om_d", mention="ou_other"),
            ):
                post("", payload=event)
        with self.running_server() as post:  # 默认关闭
            post("", payload=self.event("@_user_1 记住周五发布", "om_e"))
        self.assertEqual((self.sent, self.store.proposals.list()), ([], []))

    def test_refused_content_told_privately(self):
        with self.running_server("--teach") as post:
            post("", payload=self.event("@_user_1 记住"))
        self.assertEqual(self.texts(), [("ou_a", "没有记下：没有写要记住的内容。")])

    def test_undelivered_card_can_be_resent(self):
        self.store.people.disable(self.store.people.find_active(name="王经理")["id"], "admin")
        with self.running_server("--teach") as post:
            post("", payload=self.event("@_user_1 记住周五不发布"))
        self.assertIn("联系管理员", self.texts()[0][1])
        self.bind("王经理", "ou_wang")
        [proposal] = self.store.proposals.list(status="pending")
        self.assertEqual(self.cli("memory", "proposals"), 0)
        self.assertEqual(self.cli("memory", "request-approval", proposal["id"]), 0)
        self.pop_card()
        self.assertEqual(self.cli("memory", "request-approval", "nope"), 1)

    def test_refuses_to_start_without_bot_id(self):
        with mock.patch.object(feishu.FeishuAdapter, "bot_open_id",
                               side_effect=feishu.FeishuError("x")):
            self.assertEqual(self.cli("feishu", "serve-webhook", "--port", "0", "--teach"), 1)


if __name__ == "__main__":
    unittest.main()
