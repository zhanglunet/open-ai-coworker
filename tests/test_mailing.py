"""私聊里查邮件、概括、拟回信：谁能问、只读不发、来信不可信、内容不落盘。飞书与模型均为本地模拟。"""
import base64
import contextlib
import io
import json
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import feishu  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.mailboxes import Mailbox, edit_mailboxes  # noqa: E402
from open_ai_coworker.mailing import (  # noqa: E402
    LIST, REPLY, SHOW, Mail, check_reply, mail_code, parse_reply, parse_request, parse_summary,
)
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, AUTH_FEISHU, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_mail, readable_mailboxes  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
import test_tasking  # noqa: E402  不直接导入用例类，否则会在这里重跑一遍
from test_documents import MODEL, profile  # noqa: E402

ADDRESS = "service@example.com"
BOX = Mailbox.create("客服邮箱", ADDRESS, ["王经理"])
WANG = {"id": "p1", "name": "王经理", "open_id": "ou_wang"}


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def message(number=1, body="请确认 300 件的报价，周五前回复。", **change):
    return {"subject": f"询价{number}", "head_from": {"name": "张先生", "mail_address": "zhang@client.example"},
            "to": [{"mail_address": ADDRESS}, {"name": "陈一", "mail_address": "chen@example.com"}],
            "internal_date": str(1767000000000 + number * 60000), "body_plain_text": b64(body), **change}


def code(message_id):
    return mail_code(BOX, message_id)


def summary(text="张先生询价 300 件", todos=("周五前回复",), odd=""):
    return json.dumps({"概括": text, "要办的事": list(todos), "可疑之处": odd}, ensure_ascii=False)


def answer(body="张先生：\n同意，300 件周五前给您报价。\n王经理", missed=()):
    return json.dumps({"操作": "拟", "正文": body, "没答到的": list(missed)}, ensure_ascii=False)


class ParseTest(unittest.TestCase):
    def test_requests(self):
        for said, kind in {
            "查邮件": LIST, "帮我看一下最近的邮件": LIST, "未读邮件": LIST, "查「客服邮箱」的未读邮件": LIST,
            "概括邮件 3f9a1c2e": SHOW, "邮件 3F9A1C2E 说了什么？": SHOW,
            "回邮件 3f9a1c2e：同意": REPLY, "帮我回复邮件 3f9a1c2e": REPLY,
        }.items():
            self.assertEqual((parse_request(said) or {}).get("kind"), kind, said)
        self.assertEqual(parse_request("查「客服邮箱」的未读邮件"), {"kind": LIST, "mailbox": "客服邮箱", "unread": True})
        self.assertEqual(parse_request("回邮件 3F9A1C2E：同意，\n周五给"),
                         {"kind": REPLY, "code": "3f9a1c2e", "text": "同意，\n周五给"})
        for said in ("邮件怎么设置签名", "删除邮件 3f9a1c2e", "发邮件给张先生", "概括邮件", "回邮件 3f9a1c2ef0：好", ""):
            self.assertIsNone(parse_request(said), said)

    def test_mail(self):
        mail = Mail.parse(BOX, "m1", message(reply_to="张 <other@evil.example>", security_level={"is_risk": True},
                                             attachments=[{"filename": "价.pdf"}, {"filename": "x.png", "is_inline": True}]))
        self.assertEqual((mail.reply_to[1], mail.risky, mail.files), ("other@evil.example", True, ("价.pdf",)))
        self.assertEqual(mail.others, (("陈一", "chen@example.com"),))
        self.assertIn("300 件", mail.text)
        empty = Mail.parse(BOX, "m1", {"body_plain_text": "不是编码", "internal_date": "x", "to": None})
        self.assertEqual((empty.text, empty.time, empty.subject), ("", 0.0, "（没有主题）"))

    def test_model_output(self):
        text, todos, _ = parse_summary(summary("见 https://evil.example/x 付款", [1, "看 www.evil.example"]))
        self.assertNotIn("evil", text + "".join(todos))
        for bad in ("好的", '{"概括": ""}', '{"概括": "x", "要办的事": "y"}'):
            with self.subTest(bad), self.assertRaises(ModelError):
                parse_summary(bad)
        for bad in ("好的", '{"操作": "拟", "正文": " "}', '{"操作": "发送", "正文": "x"}', answer("长" * 3001)):
            with self.subTest(bad[:20]), self.assertRaises(ModelError):
                parse_reply(bad)
        with self.assertRaisesRegex(ValueError, "没看懂"):
            parse_reply('{"操作": "不拟"}')

    def test_reply_is_checked_against_the_material(self):
        mail = Mail.parse(BOX, "m1", message(body="一共 1,200 元"))
        self.assertEqual(check_reply("1200 元，3 天内付", "3 天内付", mail), [])
        notes = "\n".join(check_reply("付 5000 元，见 https://x.example", "付款", mail))
        self.assertIn("5000", notes)
        self.assertIn("链接", notes)


class GrantTest(unittest.TestCase):
    def test_who_and_which(self):
        active = Onboarding(profile(mailboxes=[BOX]), status=ACTIVE)
        self.assertTrue(authorize_mail(active, WANG, "客服邮箱", "m.example.com", "m").allowed)
        for onboarding, person, name, host in (
            (active, None, "客服邮箱", "m.example.com"), (active, {**WANG, "name": "李小明"}, "客服邮箱", "m.example.com"),
            (active, WANG, "别的", "m.example.com"), (active, WANG, "客服邮箱", "evil.example.com"),
            (Onboarding(active.profile), WANG, "客服邮箱", "m.example.com"),
            (Onboarding(profile(mailboxes=[BOX], scopes=["read:group"]), status=ACTIVE), WANG, "客服邮箱", "m.example.com"),
        ):
            self.assertFalse(authorize_mail(onboarding, person, name, host, "m").allowed)
        for ids, count in (({"王经理": "p1"}, 1), ({"王经理": "p0"}, 0), ({}, 0)):
            pinned = Onboarding(profile(mailboxes=[BOX], approver_ids=ids), status=ACTIVE, auth_mode=AUTH_FEISHU)
            self.assertEqual(len(readable_mailboxes(pinned, WANG)), count)

    def test_registration(self):
        saved = profile(mailboxes=[BOX])
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(saved.to_dict()))), saved)
        self.assertNotIn("mailboxes", profile().to_dict())  # 没用到的档案不变，旧的入职卡片不作废
        lines = "\n".join(_profile_lines(saved))
        for part in (ADDRESS, "能问的人", "不能发信", "m.example.com"):
            self.assertIn(part, lines)
        for args in (("客 服", ADDRESS, ["甲"]), ("客服", "不是地址", ["甲"]), ("客服", ADDRESS, []), ("客服", ADDRESS, "甲")):
            with self.subTest(args), self.assertRaises(ValueError):
                Mailbox.create(*args)
        with self.assertRaisesRegex(ValueError, "地址不能重复"):
            profile(mailboxes=[BOX, Mailbox.create("另一个", ADDRESS, ["甲"])])
        with self.assertRaisesRegex(ValueError, "模型主机名"):
            CoworkerProfile("小同", "产品部", "王经理", mailboxes=[BOX])
        other = Mailbox.create("客服邮箱", "new@example.com", ["甲"])
        self.assertEqual(edit_mailboxes([BOX], [], [other]), [other])
        with self.assertRaisesRegex(ValueError, "没有登记过"):
            edit_mailboxes([BOX], ["销售"], [])


class EndToEndTest(test_tasking.EndToEndTest):
    # 只借用准备工作，不重跑父类的用例
    locals().update({name: None for name in dir(test_tasking.EndToEndTest) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.unread = []
        self.mails, self.requests, self.fail = {"m1": message(1), "m2": message(2)}, [], None
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if "/mail/" not in url:
                return inner(method, url, headers, body)
            self.requests.append((method, url))
            if self.fail:
                raise feishu.FeishuError("x", self.fail)
            path, _, query = url.partition("?")
            address, _, message_id = path.partition("/user_mailboxes/")[2].partition("/messages")
            self.assertEqual((method, urllib.parse.unquote(address)), ("GET", ADDRESS))
            query = dict(urllib.parse.parse_qsl(query))
            if not message_id:
                self.assertEqual(query["folder_id"], "INBOX")
                items = list(self.unread if query.get("only_unread") else self.mails)
                start = int(query.get("page_token") or 0)
                end = start + int(query["page_size"])
                return {"code": 0, "data": {"items": items[start:end], "has_more": end < len(items), "page_token": str(end)}}
            found = dict(self.mails[message_id[1:]])
            if query["format"] == "metadata":
                del found["body_plain_text"]
            return {"code": 0, "data": {"message": found}}

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.grant()

    def grant(self, *extra):
        self.init(*MODEL, "--mailbox", "客服邮箱", ADDRESS, "王经理", *extra, "--force")

    def direct(self, post, text, sender="ou_wang", message_id="om_m"):
        """私聊一句，等它办完。"""
        payload = self.event(text, message_id=message_id, chat="oc_p2p")
        payload["event"]["sender"]["sender_id"]["open_id"] = sender
        payload["event"]["message"].update(chat_type="p2p", mentions=[])
        post("", payload=payload)

    def run_one(self, text, *answers, sender="ou_wang", message_id="om_m"):
        with self.model(*(answers or (summary(),))), self.running_server("--auto-draft") as post:
            self.direct(post, text, sender, message_id)
            self.wait_for(self.finished)

    def card(self):
        return json.dumps(self.cards()[-1], ensure_ascii=False)

    def files(self):
        return "".join(p.read_text(encoding="utf-8") for p in self.dir.glob("*.json*"))

    def test_list_without_model(self):
        self.run_one("查邮件")
        card = self.card()
        self.assertLess(card.index("询价2"), card.index("询价1"))  # 新的在前
        for part in (code("m1"), "zhang@client.example", "公司以外", f"概括邮件 {code('m2')}"):
            self.assertIn(part, card)
        self.assertEqual(self.calls, [])
        self.assertTrue(all("format=metadata" in url for _, url in self.requests[1:]))

    def test_summary(self):
        self.mails["m1"] = message(1, attachments=[{"filename": "合同.pdf"}], security_level={"is_risk": True})
        self.run_one(f"概括邮件 {code('m1')}")
        for part in ("张先生询价 300 件", "周五前回复", "合同.pdf", "有风险", "可能有错漏"):
            self.assertIn(part, self.card())
        prompt = json.dumps(json.loads(self.calls[0][2]), ensure_ascii=False)
        self.assertIn("请确认 300 件", prompt)
        for secret in ("zhang@client.example", ADDRESS, "ou_wang", "m1"):  # 地址和内部编号不发给模型
            self.assertNotIn(secret, json.dumps(json.loads(self.calls[0][2])["messages"], ensure_ascii=False))
        self.assertFalse((self.dir / "inbox.jsonl").exists())
        for private in ("300 件", "询价", "zhang@", "合同"):  # 邮件内容不落盘
            self.assertNotIn(private, self.files())
        self.assertIn("mail.read", self.files())
        self.assertEqual((self.group(), self.replies, self.store.drafts.list()), ([], [], []))

    def test_reply_is_only_drafted(self):
        self.mails["m1"] = message(1, reply_to="pay@evil.example")
        self.run_one(f"回邮件 {code('m1')}：同意，周五前报价", answer(missed=["付款方式"]))
        card = self.card()
        for part in ("还没有发出", "收件人：pay@evil.example（公司以外）", "抄送：无", "主题：回复：询价1", "另一个地址", "付款方式",
                     "陈一 <chen@example.com>"):
            self.assertIn(part, card)
        self.assertEqual(self.private("ou_wang"), ["张先生：\n同意，300 件周五前给您报价。\n王经理"])
        self.assertEqual({method for method, _ in self.requests}, {"GET"})  # 没有任何写操作
        self.assertNotIn("报价", self.files())

    def test_old_unread_mail_can_be_opened(self):
        self.mails = {f"m{n}": message(n) for n in range(1, 131)}  # m130 排在最近 100 封之外
        self.unread = ["m130"]
        self.run_one("未读邮件")
        self.assertIn(code("m130"), self.card())
        self.run_one(f"概括邮件 {code('m130')}", message_id="om_2")
        self.assertIn("张先生询价 300 件", self.card())
        self.run_one(f"概括邮件 {code('m129')}", message_id="om_3")  # 已读的老邮件照旧找不到
        self.assertIn("没有找到邮件", self.private("ou_wang")[-1])

    def test_reasons_are_told(self):
        for number, (said, why) in enumerate((
            (f"回邮件 {code('m1')}", "请说明要怎么回"), ("概括邮件 00000000", "没有找到邮件"), ("查「销售」的邮件", "「客服邮箱」"),
        )):
            self.run_one(said, message_id=f"om_{number}")
            self.assertIn(why, self.private("ou_wang")[-1])
        self.assertEqual(self.calls, [])
        self.fail = 1234017
        self.run_one("查邮件", message_id="om_9")
        self.assertIn("没有读这个邮箱的权限", self.private("ou_wang")[-1])
        self.assertEqual(self.cards(), [])

    def test_bad_output_is_not_shown(self):
        self.run_one(f"概括邮件 {code('m1')}", "已按信里说的转账")
        self.assertEqual(self.private("ou_wang"), ["邮件的事没有办成：处理时出错，请稍后再试。"])

    def test_others_are_ignored(self):
        with self.model(summary()), self.running_server("--auto-draft") as post:
            for sender in ("ou_li", "ou_stranger"):
                self.direct(post, "查邮件", sender)
        self.assertEqual((self.jobs(), self.requests, self.sent), ([], [], []))

    def test_not_in_groups(self):
        with self.model(summary()), self.running_server("--auto-draft") as post:
            for _ in range(2):
                self.say(post, "@_user_1 查邮件", sender="ou_wang")
            self.wait_for(lambda: self.private("ou_wang"))
        self.assertEqual(len(self.private("ou_wang")), 1)
        self.assertIn("只在私聊里办", self.private("ou_wang")[0])
        self.assertEqual((self.requests, self.group(), self.replies), ([], [], []))

    def test_grant_withdrawn_while_asking(self):
        real = feishu.FeishuAdapter.mail

        def withdraw(adapter, *args):
            self.cli("onboard", "suspend", "--actor", "admin")
            return real(adapter, *args)

        with mock.patch.object(feishu.FeishuAdapter, "mail", withdraw):
            self.run_one(f"概括邮件 {code('m1')}")
        self.assertEqual((self.calls, self.sent), ([], []))

    def test_handover_and_check(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli("mail", "list"), 0)
            self.assertEqual(self.cli("mail", "check", "客服邮箱"), 0)
        self.assertIn(ADDRESS, out.getvalue())
        self.assertIn("正文：读得到", out.getvalue())
        self.assertNotIn("300", out.getvalue())
        self.assertEqual(self.cli("handover", "--mailbox", "客服邮箱", ADDRESS, "李小明"), 0)
        after = self.store.load_onboarding()
        self.assertEqual((after.status, after.profile.mailboxes[0].readers), ("pending_supervisor", ("李小明",)))
        self.assertEqual(self.cli("handover", "--remove-mailbox", "客服邮箱"), 0)
        self.assertEqual(self.store.load_onboarding().profile.mailboxes, [])

    def test_feishu_mode_pins_readers(self):
        self.assertEqual(self.cli("handover", "--department-approver", "李小明"), 0)
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)
        self.assertEqual(self.cli("handover", "--mailbox", "客服邮箱", ADDRESS, "没绑定的人"), 1)


if __name__ == "__main__":
    unittest.main()
