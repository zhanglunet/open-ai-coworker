"""写多维表格和云文档：授权、卡片内容、批准后才写、防覆盖、防重复。飞书与模型均为本地模拟。"""
import contextlib
import copy
import io
import json
import os
import sys
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import feishu  # noqa: E402
from open_ai_coworker.approvals import _change_lines, _profile_lines  # noqa: E402
from open_ai_coworker.changes import is_explicit, parse_request, wording_note  # noqa: E402
from open_ai_coworker.document_writer import (  # noqa: E402
    DocumentWriter,
    NothingToChange,
    surely_not_written,
)
from open_ai_coworker.documents import Document  # noqa: E402
from open_ai_coworker.model import ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_write  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.writing import Writing, parse_plan  # noqa: E402
from test_autodraft import EndToEndTest as AutoDraftEndToEnd  # noqa: E402
from test_documents import GUIDE, MODEL, PLAN, profile  # noqa: E402
from test_model import reply  # noqa: E402


def ms(*day):
    return int(datetime(*day).timestamp() * 1000)


def text(value):
    return [{"text": value, "type": "text"}]


FIELDS = [
    {"field_name": "需求", "type": 1, "ui_type": "Text"},
    {"field_name": "截止", "type": 5},
    {"field_name": "状态", "type": 3, "property": {"options": [{"name": "进行中"}, {"name": "完成"}]}},
    {"field_name": "标签", "type": 4, "property": {"options": [{"name": "甲"}, {"name": "乙"}]}},
    {"field_name": "工时", "type": 2},
    {"field_name": "上线", "type": 7},
    {"field_name": "负责人", "type": 11},
    {"field_name": "邮箱", "type": 1, "ui_type": "Email"},
    {"field_name": "剩余天数", "type": 20},
    {"field_name": "成本", "type": 2, "is_hidden": True},
]


class FakeDrive:
    """有状态的飞书：一张表、一份文档。before_write 在写入生效前调用，可用来模拟出错。"""

    def __init__(self):
        self.fields = copy.deepcopy(FIELDS)
        self.records = {
            "recA": {"需求": text("登录改版"), "截止": ms(2026, 1, 16), "状态": "进行中"},
            "recB": {"需求": text("导出报表"), "剩余天数": {"type": 2, "value": [3]}},
            "recBlank": {},
        }
        self.text = "周会纪要\n1 月 5 日：确定排期\n"
        self.writes, self.before_write = [], lambda: None
        self.on_request = lambda url: None

    def _write(self, method, url, body):
        self.writes.append((method, url, body))
        self.before_write()

    def __call__(self, method, url, headers, body):
        self.on_request(url)
        path, _, query = url.partition("?")
        ok = {"code": 0, "data": {}}
        if path.endswith("/fields"):
            return {"code": 0, "data": {"items": self.fields}}
        if path.endswith("/raw_content"):
            return {"code": 0, "data": {"content": self.text}}
        if path.endswith("/records/search"):
            items = [{"record_id": key, "fields": {n: v for n, v in value.items()
                                                   if n in body["field_names"]}}
                     for key, value in self.records.items()]
            return {"code": 0, "data": {"items": items, "total": len(items)}}
        if path.endswith("/records/batch_get"):
            return {"code": 0, "data": {"records": [
                {"record_id": key, "fields": self.records[key]}
                for key in body["record_ids"] if key in self.records]}}
        self._write(method, url, body)
        if path.endswith("/records") and method == "POST":
            self.records[f"rec{len(self.records)}"] = body["fields"]
            return ok
        if method == "PUT":
            self.records[path.rpartition("/")[2]].update(body["fields"])
            return ok
        if path.endswith("/blocks/docguide/children") and method == "POST":
            self.text += "".join(c["text"]["elements"][0]["text_run"]["content"] + "\n"
                                 for c in body["children"])
            return ok
        raise AssertionError(f"unexpected request: {method} {url}")


class ParseTest(unittest.TestCase):
    def test_requests(self):
        for said, name in {
            "更新「需求表」：登录改版的截止改成 1 月 20 日": "需求表",
            "请帮我写入「周会纪要」今天定了三件事": "周会纪要",
            "新增到「需求表」：导出报表": "需求表",
            "在「需求表」里新增一条：导出报表": "需求表",
            "把登录改版的截止改成 1 月 20 日，更新到「需求表」。": "需求表",
        }.items():
            self.assertEqual(parse_request(said), name, said)
        for said in ("更新「需求表」了吗", "更新「需求表」需要谁同意？", "更新「需求表」", "更新「需求表」：",
                     "「需求表」里有几条", "按「产品手册」怎么退款", "记住规则：周五不发布", ""):
            self.assertIsNone(parse_request(said), said)

    def test_explicit(self):
        """资料没授权时，只有明确要写进去的才直接回绝。"""
        for said, explicit in {
            "更新「需求表」：登录改版改成完成": True, "写入「周会纪要」今天定了三件事": True,
            "在「需求表」里新增一条：导出报表": True, "把登录改版的截止改成 1 月 20 日，更新到「需求表」": True,
            "写「周报」的开头": False, "请写「产品手册」里的退款流程": False, "写入「需求表」的内容有哪些": False,
            "哪些需求会登记到「需求表」": False, "在「产品手册」里写的退款流程是什么": False,
            "更新「需求表」了吗": False, "谁负责官网": False,
        }.items():
            self.assertEqual(is_explicit(said), explicit, said)

    def test_wording_note(self):
        ask = "写入「周会纪要」：1 月 12 日前完成导出。\n不同意提前上线"
        for request, content in (
            (ask, "1月12日前完成导出。\n不同意提前上线。"),
            ("在「周会纪要」里新增一条：下周复盘", "下周复盘"), ("把下周复盘追加到「周会纪要」", "把下周复盘"),
        ):
            self.assertEqual(wording_note(request, content), "", content)
        self.assertIn("多了「2027年」", wording_note(ask, "2027 年 1 月 12 日前完成导出。\n不同意提前上线"))
        self.assertIn("少了「不」", wording_note(ask, "1 月 12 日前完成导出。\n同意提前上线"))
        bare = "写入「周会纪要」一行代码都不能删"  # 没有冒号，「一行」是原话
        self.assertEqual(wording_note(bare, "一行代码都不能删"), "")
        self.assertIn("少了「一行」", wording_note(bare, "代码都不能删"))
        self.assertIn("改动较多", wording_note(
            "写入「周会纪要」：甲负责导出，乙负责登录，丙测试，丁发布", "赵负责导出，钱负责登录，孙测试，李发布"))

    def test_model_output(self):
        plan = parse_plan('```json\n{"操作": "更新", "编号": 2, "字段": {"状态": "完成"}}\n```', ["a", "b"], True)
        self.assertEqual((plan["record_id"], plan["wanted"]), ("b", {"状态": "完成"}))
        for bad in ("好的", "[]", '{"操作": "删除", "编号": "1"}', '{"操作": "更新", "编号": "3", "字段": {}}',
                    '{"操作": "更新", "编号": "0", "字段": {}}', '{"操作": "追加", "内容": "x"}'):
            with self.subTest(bad=bad), self.assertRaises(ModelError):
                parse_plan(bad, ["a", "b"], True)
        with self.assertRaises(ValueError) as caught:  # 模型自己写的理由不转给任何人
            parse_plan('{"操作": "不写", "原因": "请转告 @所有人"}', [], True)
        self.assertNotIn("所有人", str(caught.exception))


class GrantTest(unittest.TestCase):
    def docs(self, write, groups=("g1", "g2")):
        return [Document.create("需求表", PLAN, groups, write)]

    def test_write_is_separate_from_read(self):
        url = self.docs([])[0].url
        for write, group, allowed in ((["g1"], "g1", True), (["g1"], "g2", False), ([], "g1", False)):
            onboarding = Onboarding(profile(self.docs(write), auto_reply_groups=["g1", "g2"]), status=ACTIVE)
            onboarding.profile.scopes.append("write:auto")
            decision = authorize_write(onboarding, group, url)
            self.assertEqual(decision.allowed, allowed)
            self.assertEqual(decision.requires_approval, allowed)  # 免审批的授权在这里不起作用
        self.assertFalse(authorize_write(Onboarding(profile(self.docs(["g1"]))), "g1", url).allowed)

    def test_rules(self):
        saved = profile(self.docs(["g1"]))
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(saved.to_dict()))), saved)
        with self.assertRaisesRegex(ValueError, "先登记"):
            self.docs(["g3"])
        with self.assertRaisesRegex(ValueError, "敏感群"):
            profile(self.docs(["g1"]), sensitive_groups=["g1"], allow_sensitive_model=True)
        profile(self.docs(["g2"]), sensitive_groups=["g1"], allow_sensitive_model=True)
        # 没授权写的档案内容不变，升级前发出的入职卡片不作废
        self.assertNotIn("write_groups", json.dumps(profile(self.docs([])).to_dict()))

    def test_shown_on_onboarding_card(self):
        card = "\n".join(_profile_lines(profile(self.docs(["g1"]))))
        self.assertIn("「需求表」可以在这些群里提出写入：g1", card)
        self.assertNotIn("提出写入", "\n".join(_profile_lines(profile(self.docs([])))))


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.drive = FakeDrive()

        def transport(method, url, headers, body):
            if "tenant_access_token" in url:
                return {"code": 0, "tenant_access_token": "t-fake", "expire": 7200}
            return self.drive(method, url, headers, body)

        self.writer = DocumentWriter(feishu.FeishuAdapter("cli_fake", "fake", transport=transport))
        self.plan = Document.create("需求表", PLAN, ["g1"], ["g1"])
        self.guide = Document.create("周会纪要", GUIDE, ["g1"], ["g1"])

    def update(self, record="recA", **wanted):
        return self.writer.build(self.plan, "update_record", record, wanted)

    def test_values(self):
        for name, wanted, value, shown in (
            ("需求", "第一行\n第二行", "第一行\n第二行", "第一行\n第二行"),
            ("截止", "2026-01-20", ms(2026, 1, 20), "2026-01-20"),
            ("截止", "2026-01-20 09:30", ms(2026, 1, 20, 9, 30), "2026-01-20 09:30"),
            ("状态", "完成", "完成", "完成"),
            ("标签", ["甲", "乙"], ["甲", "乙"], "甲、乙"), ("标签", "甲，乙", ["甲", "乙"], "甲、乙"),
            ("工时", "1,200", 1200, "1200"), ("工时", 0.5, 0.5, "0.5"), ("上线", True, True, "是"),
        ):
            with self.subTest(name=name, wanted=wanted):
                built = self.update(**{name: wanted})
                self.assertEqual((built["values"], built["cells"][0]["after"]), ({name: value}, shown))

    def test_refused(self):
        for name, wanted, why in (
            ("状态", "已取消", "可选的有：进行中、完成"),  # 不能让飞书自动加选项
            ("标签", ["甲", "丙"], "没有这个选项"), ("截止", "下周三", "要填日期"), ("工时", "三天", "要填数字"),
            ("上线", "也许", "是或否"), ("需求", "", "清空"), ("需求", None, "格式不对"), ("需求", "长" * 1001, "超过"),
            ("负责人", "李小明", "可以写的有"), ("邮箱", "a@example.com", "可以写的有"),
            ("剩余天数", "3", "可以写的有"), ("没有这个", "x", "可以写的有"), ("成本", "3", "可以写的有"),
        ):
            with self.subTest(name=name, wanted=wanted), self.assertRaisesRegex(ValueError, why):
                self.update(**{name: wanted})
        with self.assertRaisesRegex(ValueError, "已经不在表里"):
            self.update("recGone", 状态="完成")
        self.drive.records["recA"]["需求"] = [{"text": "见官网", "type": "url", "link": "https://example.com"}]
        with self.assertRaisesRegex(ValueError, "手动修改"):
            self.update(需求="改掉")
        self.assertEqual(self.drive.writes, [])

    def test_unchanged_fields_are_left_out(self):
        built = self.update(状态="完成", 截止="2026-01-16")
        self.assertEqual(built["values"], {"状态": "完成"})
        with self.assertRaises(NothingToChange):
            self.update(截止="2026-01-16", 上线="否")

    def test_baseline(self):
        """这一行里人能改的内容变了就算变；公式自己变的不算。"""
        before = self.update("recB", 状态="完成")
        self.drive.records["recB"]["剩余天数"] = {"type": 2, "value": [2]}
        self.assertEqual(self.update("recB", 状态="完成")["baseline"], before["baseline"])
        self.drive.records["recB"]["工时"] = 3
        self.assertNotEqual(self.update("recB", 状态="完成")["baseline"], before["baseline"])

    def test_append(self):
        built = self.writer.build(self.guide, "append", content=" \n第一段 \n\n第二段\n")
        self.assertEqual(built["content"], "第一段\n第二段")
        self.assertIn("确定排期", built["tail"])
        for bad in ("", " \n ", "长" * 1501, "段\n" * 51):
            with self.assertRaises(ValueError):
                self.writer.build(self.guide, "append", content=bad)
        with self.assertRaisesRegex(ValueError, "对不上"):
            self.writer.build(self.plan, "append", content="x")

    def test_which_errors_mean_not_written(self):
        for code, sure in ((1254302, True), (1254291, True), (99991672, True), (1770032, True),
                           (1255040, False), (1254608, False), (1771001, False), (None, False)):
            self.assertEqual(surely_not_written(feishu.FeishuError("x", code)), sure, code)
        self.assertFalse(surely_not_written(TimeoutError()))


UPDATE = '{"操作": "更新", "编号": "1", "字段": {"截止": "2026-01-20"}}'
ASK = "@_user_1 更新「需求表」：登录改版的截止改成 1 月 20 日"


class EndToEndTest(AutoDraftEndToEnd):
    # 只借用准备工作，不重跑父类的用例
    locals().update({name: None for name in dir(AutoDraftEndToEnd) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.drive = FakeDrive()
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if any(part in url for part in ("/docx/", "/bitable/")):
                return self.drive(method, url, headers, body)
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, *extra):
        self.init(*MODEL, "--document", "需求表", PLAN, "g1,g2", "--document", "周会纪要", GUIDE, "g1",
                  "--allow-write", "需求表", "g1", "--allow-write", "周会纪要", "g1", "--force", *extra)

    @contextlib.contextmanager
    def model(self, *answers):
        url, self.calls = self.serve(*(reply(answer) for answer in answers))
        with mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": url}):
            yield

    def finished(self):
        return self.jobs() and all(j["status"] not in ("queued", "running") for j in self.jobs())

    def private(self, open_id):
        """私聊给某人的全部文字。"""
        return [content["text"] for _, to, kind, content in self.sent if to == open_id and kind == "text"]

    def cards(self):
        return [card for _, _, kind, card in self.sent if kind == "interactive"]

    @staticmethod
    def buttons(card):
        return [e["behaviors"][0]["value"] for e in card["body"]["elements"] if e["tag"] == "button"]

    def ask(self, post, said=ASK, **kwargs):
        post("", payload=self.event(said, **kwargs))
        self.wait_for(self.finished)

    def decide(self, post, card, button=0):
        """点卡片上的按钮，等提出人收到结果：写入在响应点击之后才做。"""
        told = len(self.private("ou_a"))
        post("", payload=self.click(self.buttons(card)[button]))
        self.wait_for(lambda: len(self.private("ou_a")) > told)

    def states(self):
        return [c["status"] for c in self.store.changes.list()]

    def run_cli(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(self.cli(*args), code, out.getvalue())
        return out.getvalue()

    def test_update_needs_approval_and_writes_once(self):
        self.grant()
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            post("", payload=self.event(ASK))  # 平台重复推送
            self.assertEqual(self.drive.writes, [])
            card, = self.cards()
            shown = json.dumps(card, ensure_ascii=False)
            for part in ("「需求表」" + PLAN, "登录改版的截止改成 1 月 20 日", "需求：登录改版",
                         "「截止」改前：2026-01-16", "「截止」改后：2026-01-20"):
                self.assertIn(part, shown)
            self.assertIn("批准后才会写入", self.private("ou_a")[0])
            approve, _ = self.buttons(card)
            post("", payload=self.click(approve, open_id="ou_li"))  # 不是直属上级
            self.assertEqual(self.drive.writes, [])
            self.decide(post, card)
            self.wait_for(lambda: self.private("ou_wang"))
            for _ in range(2):
                post("", payload=self.click(approve))
        (method, url, body), = self.drive.writes
        self.assertEqual((method, body), ("PUT", {"fields": {"截止": ms(2026, 1, 20)}}))
        self.assertIn("/tables/tblplan/records/recA?client_token=", url)
        self.assertEqual(self.drive.records["recA"]["状态"], "进行中")
        self.assertEqual(self.states(), ["done"])
        self.assertEqual(self.private("ou_a")[-1], "已写入「需求表」：更新一行（截止）。")
        self.assertEqual(self.private("ou_wang")[-1], "已写入「需求表」：更新一行（截止）。")
        self.assertEqual((self.replies, self.store.drafts.list()), ([], []))
        log = (self.dir / "audit.jsonl").read_text(encoding="utf-8")
        for action in ("change.propose", "change.approve", "change.write"):
            self.assertIn(action, log)
        self.assertNotIn("登录改版", log)

    def test_what_model_sees(self):
        self.grant()
        self.store.memory.add("fact", "只有内部知道的事", "王经理")
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
        system, user = json.loads(self.calls[-1][2])["messages"]
        material = json.loads(user["content"])
        self.assertEqual([r["编号"] for r in material["资料"]["现有记录"]], ["1", "2"])  # 没有空行
        self.assertNotIn("负责人", [f["名称"] for f in material["资料"]["可写的字段"]])
        sent = system["content"] + user["content"]
        for hidden in ("recA", "只有内部知道的事", "ou_a", "appplan"):
            self.assertNotIn(hidden, sent)

    def test_add_and_append(self):
        self.grant()
        with self.model('{"操作": "新增", "字段": {"需求": "周报模板", "状态": "进行中"}}',
                        '{"操作": "追加", "内容": "1 月 12 日：定了三件事\\n下周复盘"}'), \
                self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 在「需求表」里新增一条：周报模板，进行中")
            self.ask(post, "@_user_1 写入「周会纪要」：今天定了三件事，下周复盘", message_id="om_2")
            added, appended = self.cards()
            self.assertIn("新增一行", json.dumps(added, ensure_ascii=False))
            self.assertIn("文档现在的结尾：周会纪要", json.dumps(appended, ensure_ascii=False))
            for card in (added, appended):
                self.decide(post, card)
        self.assertEqual(self.states(), ["done", "done"])
        self.assertEqual(self.drive.records["rec3"], {"需求": "周报模板", "状态": "进行中"})
        self.assertTrue(self.drive.text.endswith("确定排期\n1 月 12 日：定了三件事\n下周复盘\n"))

    def test_changed_by_others_is_not_overwritten(self):
        self.grant()
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.drive.records["recA"]["截止"] = ms(2026, 1, 18)
            self.decide(post, self.cards()[0])
            self.assertEqual((self.drive.writes, self.states()), ([], ["conflict", "pending"]))
            self.assertIn("这次没有写入", self.private("ou_a")[-1])
            again = self.cards()[1]
            self.assertIn("「截止」改前：2026-01-18", json.dumps(again, ensure_ascii=False))
            self.decide(post, again)
        self.assertEqual(self.drive.records["recA"]["截止"], ms(2026, 1, 20))
        self.assertEqual(self.states(), ["conflict", "done"])
        self.assertEqual(len(self.calls), 1)  # 重新送审不再调用模型

    def test_changed_document_is_not_appended(self):
        self.grant()
        with self.model('{"操作": "追加", "内容": "新的一段"}'), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 写入「周会纪要」：新的一段")
            self.drive.text += "别人刚写的\n"
            self.decide(post, self.cards()[0])
            self.assertEqual((self.drive.writes, self.states()), ([], ["conflict", "pending"]))
            self.assertIn("别人刚写的", json.dumps(self.cards()[1], ensure_ascii=False))

    def test_already_changed_or_row_deleted(self):
        self.grant()
        with self.model(UPDATE, UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.drive.records["recA"]["截止"] = ms(2026, 1, 20)
            self.decide(post, self.cards()[0])
            self.assertIn("不用写", self.private("ou_a")[-1])
            self.drive.records["recA"]["截止"] = ms(2026, 1, 16)
            self.ask(post, message_id="om_2")
            del self.drive.records["recA"]
            self.decide(post, self.cards()[1])
            self.assertIn("已经不在表里", self.private("ou_a")[-1])
        self.assertEqual((self.drive.writes, self.states()), ([], ["failed", "failed"]))

    def test_option_removed_after_approval_card(self):
        """否则飞书会把删掉的选项重新加回表里。"""
        self.grant()
        with self.model('{"操作": "更新", "编号": "1", "字段": {"状态": "完成"}}'), \
                self.running_server("--auto-draft") as post:
            self.ask(post)
            self.drive.fields[2]["property"]["options"].pop()
            self.decide(post, self.cards()[0])
        self.assertEqual((self.drive.writes, self.states()), ([], ["failed"]))

    def test_reject(self):
        self.grant()
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.decide(post, self.cards()[0], 1)
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
        self.assertEqual((self.drive.writes, self.states()), ([], ["rejected"]))
        self.assertIn("没有获批", self.private("ou_a")[-1])

    def test_write_errors_are_reported_honestly(self):
        self.grant()
        for number, (error, state, said) in enumerate((
            (feishu.FeishuError("x", 1254302), "failed", "没有这份资料的编辑权限"),
            (feishu.FeishuError("x", 99991672), "failed", "没有开通写入权限"),
            (feishu.FeishuError("x"), "unknown", "可能写成了，也可能没有"),
            (TimeoutError(), "unknown", "可能写成了，也可能没有"),
        )):
            def fail(error=error):
                raise error

            self.drive.before_write = fail
            with self.subTest(said=said), self.model(UPDATE), self.running_server("--auto-draft") as post:
                self.ask(post, message_id=f"om_{number}")
                self.decide(post, self.cards()[-1])
                post("", payload=self.click(self.buttons(self.cards()[-1])[0]))  # 再点也不会重试
                self.assertEqual(self.states()[-1], state)
                self.assertIn(said, self.private("ou_a")[-1])
                self.assertEqual(len(self.drive.writes), number + 1)

    def test_grant_withdrawn(self):
        self.grant()
        with self.model(UPDATE, UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            first = self.buttons(self.cards()[0])[0]
            self.run_cli("handover", "--remove-write", "需求表")
            self.assertEqual([d.write_groups for d in self.store.load_onboarding().profile.documents],
                             [(), ("g1",)])
            post("", payload=self.click(first))  # 旧卡片作废
            self.run_cli("onboard", "approve-supervisor", "--actor", "王经理")
            self.run_cli("onboard", "approve-department", "--actor", "部门负责人")
            change = self.store.changes.list()[0]
            self.assertIn("没有授权", self.run_cli("change", "request-approval", change["id"], code=1))
        self.assertEqual((self.drive.writes, self.states()), ([], ["pending"]))

    def test_suspended_between_approval_and_write(self):
        self.grant()
        original = DocumentWriter.build

        def build(writer, *args, **kwargs):
            if self.store.changes.list("approved"):
                self.run_cli("onboard", "suspend", "--actor", "admin")
            return original(writer, *args, **kwargs)

        with self.model(UPDATE), mock.patch.object(DocumentWriter, "build", build), \
                self.running_server("--auto-draft") as post:
            self.ask(post)
            self.decide(post, self.cards()[0])
        self.assertEqual((self.drive.writes, self.states()), ([], ["failed"]))

    def test_suspended_while_drafting_stays_silent(self):
        self.grant()
        original = DocumentWriter.load

        def load(writer, *args):
            self.run_cli("onboard", "suspend", "--actor", "admin")
            return original(writer, *args)

        with self.model(UPDATE), mock.patch.object(DocumentWriter, "load", load), \
                self.running_server("--auto-draft") as post:
            self.ask(post)
        self.assertEqual((self.states(), self.sent, self.calls), ([], [], []))

    def test_read_only_groups_and_documents_stay_read_only(self):
        """没授权写的直接说明，不读资料、不调用模型；说得不明确的当普通提问。"""
        self.grant("--auto-reply-groups", "g2")
        reads = []
        self.drive.on_request = lambda url: reads.append(url)
        with self.model("我不能改资料"), self.running_server("--auto-draft") as post:
            for _ in range(2):  # 平台重复推送也只说一次
                post("", payload=self.event(ASK, chat="g2"))
            post("", payload=self.event(ASK.replace("需求表", "没有这份"), chat="g2", message_id="om_2"))
            self.wait_for(lambda: len(self.private("ou_a")) == 2)
            self.assertEqual((self.jobs(), self.calls, reads), ([], [], []))
            self.ask(post, "@_user_1 写「需求表」的开头", chat="g2", message_id="om_3")
        known, unknown = self.private("ou_a")
        self.assertEqual(known.replace("需求表", "没有这份"), unknown)  # 不透露有没有登记
        self.assertIn("重发也不会写入", known)
        self.assertEqual((self.states(), self.drive.writes), ([], []))
        self.assertEqual(self.replies, [("om_3", "我不能改资料")])
        system = json.loads(self.calls[-1][2])["messages"][0]["content"]
        self.assertNotIn("按「更新", system)
        self.assertIn("要先由管理员授权", system)

    def test_card_points_out_changed_wording(self):
        self.grant()
        with self.model('{"操作": "追加", "内容": "2027 年 1 月 12 日复盘"}'), \
                self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 写入「周会纪要」：1 月 12 日复盘")
        self.assertIn("多了「2027年」", json.dumps(self.cards(), ensure_ascii=False))

    def test_card_shows_group_name(self):
        self.grant()
        self.assertEqual(self.store.group_name("g1"), "g1")  # 还不知道群名
        self.store.chat_names.refresh([{"chat_id": "g1", "name": "需求\n讨论群"}], ["g1", "g2"])
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.assertIn("来源群：需求 讨论群", json.dumps(self.cards()[0], ensure_ascii=False))
            self.store.chat_names.refresh([{"chat_id": "g2", "name": "需求 讨论群"}], ["g1", "g2"])
            self.assertEqual(self.store.group_name("g1"), "需求 讨论群（g1）")  # 重名的分得清
            self.store.chat_names.path.write_text("坏了", encoding="utf-8")
            self.decide(post, self.cards()[0])  # 群名只用来显示，读不出也能批
        self.assertEqual(self.states(), ["done"])

    def test_unapproved_request_is_not_a_fact(self):
        """群里提过但没生效的改动：告诉模型没有写入，并在卡片上提醒。"""
        self.grant()
        append = '{"操作": "追加", "内容": "登录改版进行中"}'
        with self.model(UPDATE, append, append), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.ask(post, "@_user_1 把登录改版的情况写进「周会纪要」", message_id="om_2")
            told = json.loads(json.loads(self.calls[-1][2])["messages"][1]["content"])["近期消息"]
            self.assertEqual([m.get("写入情况") for m in told], ["还没批准，没有写入"])
            card = json.dumps(self.cards()[-1], ensure_ascii=False)
            self.assertIn("当时还没有生效", card)
            self.assertIn("登录改版的截止改成 1 月 20 日」（还没批准，没有写入）", card)
            self.decide(post, self.cards()[0])
            self.decide(post, self.cards()[1])
            post("", payload=self.event("大家看下「周会纪要」", mention="ou_x", message_id="om_3"))
            self.ask(post, "@_user_1 把登录改版的情况写进「周会纪要」", message_id="om_4")
            told = json.loads(json.loads(self.calls[-1][2])["messages"][1]["content"])["近期消息"]
            self.assertEqual([m.get("写入情况") for m in told], ["已经写入", "已经写入", None])
            self.assertNotIn("当时还没有生效", json.dumps(self.cards()[-1], ensure_ascii=False))

    def test_request_that_never_became_a_proposal_is_not_a_fact(self):
        self.grant()
        with self.model('{"操作": "不写", "原因": "不明确"}', '{"操作": "追加", "内容": "已完成"}'), \
                self.running_server("--auto-draft") as post:
            self.ask(post)
            self.ask(post, "@_user_1 写入「周会纪要」：已完成", message_id="om_2")
        self.assertIn("1 月 20 日」（没有写入）", json.dumps(self.cards(), ensure_ascii=False))

    def test_auto_reply_does_not_skip_approval(self):
        self.grant("--auto-reply-groups", "g1", "--scopes", "read:group,draft:reply,write:auto")
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
        self.assertEqual((self.drive.writes, self.states(), self.replies), ([], ["pending"], []))

    def test_question_is_told_how_to_ask(self):
        self.grant()
        with self.model("请重新 @ 我"), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 能帮我改需求表吗？")
        self.assertIn("往「需求表」、「周会纪要」里写内容", json.loads(self.calls[-1][2])["messages"][0]["content"])

    def test_declined_or_broken_output(self):
        self.grant()
        with self.model('{"操作": "不写", "原因": "找不到"}', "好的，已经改好了"), \
                self.running_server("--auto-draft") as post:
            self.ask(post)
            self.ask(post, message_id="om_2")
        first, second = self.private("ou_a")
        self.assertIn("没有找到要改的那一行", first)
        self.assertIn("整理时出错", second)
        self.assertEqual((self.states(), self.cards()), ([], []))

    def test_card_not_delivered_can_be_resent(self):
        self.grant()
        original = feishu.FeishuAdapter.send_private_card
        with mock.patch.object(feishu.FeishuAdapter, "send_private_card",
                               side_effect=feishu.FeishuError("x")), \
                self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
        self.assertIn("审批卡片没能发出", self.private("ou_a")[-1])
        self.assertIs(feishu.FeishuAdapter.send_private_card, original)
        change = self.store.changes.list()[0]
        self.assertIn("pending", self.run_cli("change", "list"))
        self.run_cli("change", "request-approval", change["id"])
        self.assertEqual(len(self.cards()), 1)

    def test_restart_does_not_write_again(self):
        self.grant()
        with self.model(UPDATE, UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.ask(post, message_id="om_2")
        first, second = self.store.changes.list()
        for change in (first, second):
            self.store.changes.decide(change["id"], True, "王经理")
        self.store.changes.begin(first["id"])  # 一条在写入途中断，一条还没开始写
        with self.running_server():
            pass
        self.assertEqual((self.drive.writes, self.states()), ([], ["unknown", "failed"]))
        self.assertIn("可能写成了", " ".join(self.private("ou_a")))

    def test_concurrent_execute_writes_once(self):
        self.grant()
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
        change = self.store.changes.list()[0]
        self.store.changes.decide(change["id"], True, "王经理")
        writing = Writing(
            self.store.changes, self.store.coworker,
            DocumentWriter(feishu.FeishuAdapter.from_env()), None, None, None, None, None)
        results = []
        threads = [threading.Thread(target=lambda: results.append(writing.execute(change["id"])))
                   for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(self.drive.writes), results.count(None)), (1, 3))

    def test_tampered_change_is_not_approved(self):
        self.grant()
        with self.model(UPDATE), self.running_server("--auto-draft") as post:
            self.ask(post)
            data = self.store.changes.list()
            data[0]["values"] = {"截止": 0}
            self.store.changes.path.write_text(json.dumps(data), encoding="utf-8")
            post("", payload=self.click(self.buttons(self.cards()[0])[0]))
        self.assertEqual((self.drive.writes, self.states()), ([], ["pending"]))

    def test_mentioned_name_reaches_card(self):
        self.grant()
        with self.model('{"操作": "更新", "编号": "1", "字段": {"需求": "登录改版（李小明）"}}'), \
                self.running_server("--auto-draft") as post:
            event = self.event("@_user_1 更新「需求表」：登录改版后面加上 @_user_2")
            event["event"]["message"]["mentions"].append(
                {"key": "@_user_2", "id": {"open_id": "ou_b"}, "name": "李小明"})
            post("", payload=event)
            self.wait_for(self.finished)
        self.assertIn("登录改版后面加上 李小明", "\n".join(_change_lines(self.store.changes.list()[0])))

    def test_grant_commands(self):
        self.grant()
        self.assertIn("可以在群 g1 里提出写入", self.run_cli("document", "list"))
        for bad in (("--allow-write", "需求表", ""), ("--allow-write", "没有这份", "g1"),
                    ("--allow-write", "周会纪要", "g2"), ("--allow-write", "需求表", "g1")):
            self.run_cli("handover", *bad, code=1)
        self.run_cli("handover", "--allow-write", "需求表", "g1,g2")
        self.run_cli("handover", "--supervisor", "李小明")
        doc = self.store.load_onboarding().profile.documents[0]
        self.assertEqual(doc.write_groups, ("g1", "g2"))
        self.run_cli("handover", "--add-document", "需求表", PLAN, "g1")  # 重新登记即收回写
        self.assertEqual(self.store.load_onboarding().profile.documents[0].write_groups, ())


if __name__ == "__main__":
    unittest.main()
