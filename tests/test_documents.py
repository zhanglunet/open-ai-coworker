"""云文档和多维表格：登记与隔离、读取与如实说明、撤回后不再使用。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import try_documents  # noqa: E402
from open_ai_coworker import ModelClient, document_reader, feishu  # noqa: E402
from open_ai_coworker.approvals import _draft_lines, _profile_lines  # noqa: E402
from open_ai_coworker.document_reader import DocumentReader, cell_text, summarize  # noqa: E402
from open_ai_coworker.documents import Document, choose, parse_link  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_auto_reply, authorize_draft  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from test_autodraft import EndToEndTest as AutoDraftEndToEnd  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402


def link(kind, token, query=""):
    return f"https://example.feishu.cn/{kind}/{token}{query}"


GUIDE = link("docx", "docguide")
PLAN = link("base", "appplan", "?table=tblplan&view=vewplan")
WIKI = link("wiki", "wikinode")
MODEL = ("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1,g2")


def docs(*items):
    return [Document.create(*item) for item in items]


def profile(documents=(), **kwargs):
    base = {
        "name": "小同", "department": "产品部", "supervisor": "王经理",
        "scopes": ["read:group", "draft:reply"], "group_allowlist": ["g1", "g2", "g-out", "g-read"],
        "external_groups": ["g-out"], "model_host": "m.example.com", "model_name": "m",
        "model_groups": ["g1", "g2", "g-out"], "documents": list(documents),
    }
    return CoworkerProfile(**{**base, **kwargs})


class RegistryTest(unittest.TestCase):
    def test_links(self):
        self.assertEqual(parse_link(PLAN).table, "tblplan")
        kept = Document.create(" 需求表 ", PLAN + "&from=share#part", ["g1", "g1"])
        self.assertEqual((kept.name, kept.url, kept.groups), ("需求表", PLAN, ("g1",)))
        for bad in (
            GUIDE.replace("https", "http"), GUIDE.replace("feishu.cn", "feishu.cn.example.com"),
            "https://user@evil.example.com/docx/docguide", link("sheets", "a"), link("docx", ""),
            link("base", "appplan"), link("base", "appplan", "?table=tbl/../x"), "随便写的",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_link(bad)

    def test_profile_rules(self):
        saved = profile(docs(("产品手册", GUIDE, ["g1"]), ("需求表", PLAN, ["g1", "g2"])))
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(saved.to_dict()))), saved)
        old = profile().to_dict()
        del old["documents"]  # 旧档案没有这一项，什么都不读
        self.assertEqual(CoworkerProfile.from_dict(old).documents, [])
        for bad in (
            [("产品手册", GUIDE, ["g-out"])],  # 外部群
            [("产品手册", GUIDE, ["g-read"])],  # 没有获准外发
            [("产品手册", GUIDE, ["g1"]), ("产品手册", PLAN, ["g1"])],
            [(f"资料{i}", GUIDE, ["g1"]) for i in range(6)],
            [("产品手册", GUIDE, [])], [("「手册」", GUIDE, ["g1"])],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                profile(docs(*bad))

    def test_shown_on_onboarding_card(self):
        card = "\n".join(_profile_lines(profile(docs(("产品手册", GUIDE, ["g1", "g2"])))))
        self.assertIn("不管本人有没有文档权限", card)
        self.assertIn(f"「产品手册」{GUIDE} 用于群：g1、g2", card)
        self.assertNotIn("文档", "\n".join(_profile_lines(profile())))

    def test_choose(self):
        guide, plan, wiki = items = docs(
            ("产品手册", GUIDE, ["g1"]), ("需求表", PLAN, ["g1"]), ("制度", WIKI, ["g1"]))
        for question, expected in (
            ("什么时候发布？", (items, 0)),
            ("按「产品手册」怎么退款？", ([guide], 0)),
            (f"看下 {GUIDE}。", ([guide], 0)),
            (f"[这份]({WIKI}?from=x)里写了什么", ([wiki], 0)),
            (f"{link('base', 'appplan')} 有几条", ([plan], 0)),
            (f"看 {PLAN} 和 {link('docx', 'other')}", ([plan], 1)),
            # 没登记过的、同一多维表格里的别的数据表、还不支持的种类，都不打开
            (f"{link('base', 'appplan', '?table=tblother')} 呢", ([], 1)),
            (f"{link('sheets', 'x')} {link('minutes', 'y')}", ([], 2)),
            (f"「产品手册」和 {link('docx', 'other')} 有什么不同", ([guide], 1)),
        ):
            with self.subTest(question=question):
                self.assertEqual(choose(items, question), expected)


class CellTest(unittest.TestCase):
    def test_values(self):
        day = int(datetime(2026, 1, 16).timestamp() * 1000)
        for value, kind, expected in (
            (None, 1, ""), (True, 7, "是"), (0.5, 2, "0.5"), (day, 2, str(day)), (day, 5, "2026-01-16"),
            (day + 9 * 3600_000, 1001, "2026-01-16 09:00"),
            ([{"text": "第一", "type": "text"}, {"text": "段", "type": "text"}], 1, "第一段"),
            ([{"text": "AB "}, {"text": "CD\n"}, {"text": "见官网", "link": "https://example.com"}], 1,
             "AB CD 见官网（https://example.com）"),
            (["甲", "乙"], 4, "甲、乙"),
            ([{"id": "ou_x", "name": "李小明", "email": "x@example.com"}], 11, "李小明"),
            ([{"file_token": "f", "name": "合同.pdf"}], 17, "附件：合同.pdf"),
            ({"link": "https://example.com", "text": "官网"}, 15, "官网（https://example.com）"),
            ({"link_record_ids": ["r1", "r2"]}, 18, "（关联 2 条记录）"),
            ({"type": 5, "value": [day]}, 20, "2026-01-16"),
            ({"type": 1, "value": [{"text": "好", "type": "text"}]}, 19, "好"),
            ({"unknown": 1}, 99, "（无法显示）"),
        ):
            with self.subTest(value=value):
                self.assertEqual(cell_text(value, kind), expected)


class FakeFeishu:
    """按路径返回预置的 data；整数表示错误码。"""

    def __init__(self):
        self.calls, self.data = [], {
            "docguide/raw_content": {"content": "7 天内可以全额退款。"},
            "appplan/tables/tblplan/fields": {"items": [
                {"field_name": "需求", "type": 1}, {"field_name": "截止", "type": 5},
                {"field_name": "成本", "type": 2, "is_hidden": True}]},
            "appplan/tables/tblplan/records/search": {"total": 1, "items": [
                {"fields": {"需求": [{"text": "登录改版", "type": "text"}]}}]},
        }

    def __call__(self, method, url, headers, body):
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t-fake", "expire": 7200}
        self.calls.append((method, url, body))
        path = url.split("?")[0]
        for tail, data in self.data.items():
            if path.endswith(tail):
                return {"code": data, "msg": "x"} if isinstance(data, int) else {"code": 0, "data": data}
        raise AssertionError(f"unexpected request: {method} {url}")


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.feishu, self.audit = FakeFeishu(), mock.Mock()
        self.reader = DocumentReader(
            lambda: feishu.FeishuAdapter("cli_fake", "fake", transport=self.feishu), self.audit)

    def read(self, *items):
        with contextlib.redirect_stderr(io.StringIO()):
            return self.reader.read(docs(*((n, u, ["g1"]) for n, u in items)), "g1", "小同")

    def test_document_and_table(self):
        guide, plan = self.read(("产品手册", GUIDE), ("需求表", PLAN))
        self.assertEqual((guide.text, guide.note, guide.error), ("7 天内可以全额退款。", "", ""))
        self.assertEqual((plan.text, plan.note, plan.is_table), ("需求：登录改版", "", True))
        method, url, body = self.feishu.calls[-1]
        self.assertEqual((method, body), ("POST", {"field_names": ["需求", "截止"], "view_id": "vewplan"}))
        self.assertIn("page_size=200", url)
        logged = str(self.audit.append.call_args_list)
        self.assertIn("产品手册", logged)
        self.assertNotIn("退款", logged)

    def test_wiki_resolves_to_actual_document(self):
        for node, expected in (
            ({"obj_type": "docx", "obj_token": "docguide"}, ("7 天内可以全额退款。", "")),
            ({"obj_type": "sheet", "obj_token": "x"}, ("", "只能读新版文档和多维表格，这份资料是别的类型")),
            ({"obj_type": "bitable", "obj_token": "appplan"}, ("", "登记的链接没有指明数据表")),
        ):
            self.feishu.data["spaces/get_node"] = {"node": node}
            reading, = self.read(("制度", WIKI))
            self.assertEqual((reading.text, reading.error), expected)
        reading, = self.read(("制度", WIKI + "?table=tblplan"))
        self.assertEqual(reading.text, "需求：登录改版")

    def test_failures_are_explained(self):
        for code, reason in ((1770032, "没有这份资料的阅读权限"), (99991672, "没有开通读取权限"),
                             (1770002, "不存在"), (99991400, "稍后再试")):
            self.feishu.data["docguide/raw_content"] = code
            bad, good = self.read(("产品手册", GUIDE), ("需求表", PLAN))
            self.assertIn(reason, bad.error)
            self.assertEqual(good.error, "")
            self.assertIn(f"error={code}", str(self.audit.append.call_args_list[-2]))
        self.assertEqual(summarize([bad, good], 1),
                         "「需求表」；没有读到：「产品手册」；问题里有 1 个链接没有登记给本群，没有打开")

    def test_error_code_from_http_body(self):
        error = urllib.error.HTTPError("https://x", 403, "", {}, io.BytesIO(
            b'{"code": 1770032, "msg": "private detail"}'))
        with mock.patch.object(feishu, "build_opener") as opener:
            opener.return_value.open.side_effect = error
            with self.assertRaises(feishu.FeishuError) as caught:
                feishu.urllib_transport("GET", "https://x/y?z=1", {}, None)
        self.assertEqual(caught.exception.code, 1770032)
        self.assertNotIn("private detail", str(caught.exception))

    def test_empty_table_is_not_reported_as_no_records(self):
        self.feishu.data["appplan/tables/tblplan/records/search"] = {"total": 0, "items": None}
        reading, = self.read(("需求表", PLAN))
        self.assertIn("也可能是 AI 同事没有这张表的权限", reading.note)

    def test_blank_rows_are_left_out(self):
        """空行不发给模型，也不算成没读到的记录。"""
        row, blank = {"fields": {"需求": "登录改版"}}, {"fields": {"截止": None, "需求": []}}
        for items, total, expected in (
            ([row, blank, {}], 3, ("需求：登录改版", "", 1)),
            ([row, blank], 640, ("需求：登录改版", "共 639 条记录，这里只有 1 条", 639)),
            ([blank], 1, ("", "读到的都是空行，没有内容", 0)),
        ):
            self.feishu.data["appplan/tables/tblplan/records/search"] = {"total": total, "items": items}
            reading, = self.read(("需求表", PLAN))
            self.assertEqual((reading.text, reading.note, reading.total), expected)

    def test_grant_withdrawn_between_requests(self):
        """每一步读取前都核对：已经知道是哪份文档，也不再去取正文。"""
        self.feishu.data["spaces/get_node"] = {"node": {"obj_type": "docx", "obj_token": "docguide"}}
        for url, last in ((WIKI, "get_node"), (PLAN, "/fields")):
            check = mock.Mock(side_effect=[None, ValueError("已停用"), ValueError("已停用")])
            with self.assertRaisesRegex(ValueError, "已停用"):
                self.reader.read(docs(("资料", url, ["g1"])), "g1", "小同", check)
            self.assertIn(last, self.feishu.calls[-1][1])

    def test_oversized_record_is_dropped_whole(self):
        self.feishu.data["appplan/tables/tblplan/records/search"] = {
            "total": 1, "items": [{"fields": {"需求": "长" * 500}}]}
        with mock.patch.object(document_reader, "MAX_TOTAL_CHARS", 300):
            reading, = self.read(("需求表", PLAN))
        self.assertEqual((reading.text, reading.note), ("", "共 1 条记录，这里只有 0 条"))

    def test_truncation(self):
        self.feishu.data["docguide/raw_content"] = {"content": "长" * 500}
        self.feishu.data["appplan/tables/tblplan/records/search"] = {
            "has_more": True, "total": 640,
            "items": [{"fields": {"需求": f"第{i:02}项"}} for i in range(50)]}
        guide, plan = self.read(("产品手册", GUIDE), ("需求表", PLAN))
        self.assertEqual(plan.note, "共 640 条记录，这里只有 50 条")
        with mock.patch.object(document_reader, "MAX_TOTAL_CHARS", 300):
            guide, plan = self.read(("产品手册", GUIDE), ("需求表", PLAN))
        rows = plan.text.splitlines()
        self.assertEqual(rows, [f"需求：第{i:02}项" for i in range(len(rows))])  # 不留半条
        self.assertEqual(plan.note, f"共 640 条记录，这里只有 {len(rows)} 条")
        self.assertIn("全文 500 字", guide.note)
        self.assertLessEqual(len(guide.text) + len(plan.text), 300)
        self.assertIn("只读到一部分", summarize([guide, plan]))


class PolicyTest(unittest.TestCase):
    def test_draft_needs_current_grant(self):
        draft = {"group_id": "g1", "created_by": "小同", "reply_to": "om_1", "documents": [GUIDE]}
        for groups, allowed in ((["g1"], True), (["g2"], False)):
            onboarding = Onboarding(profile(
                docs(("产品手册", GUIDE, groups)), auto_reply_groups=["g1"]), status=ACTIVE)
            self.assertEqual(authorize_draft(onboarding, draft).allowed, allowed)
            self.assertEqual(authorize_auto_reply(onboarding, draft).allowed, allowed)
        self.assertTrue(authorize_draft(onboarding, {**draft, "documents": []}).allowed)

    def test_note_on_draft_card(self):
        draft = {"group_id": "g1", "created_by": "小同", "content": "可以", "document_note": "「产品手册」"}
        self.assertIn("起草时读取的资料：「产品手册」", _draft_lines(draft))


class EndToEndTest(AutoDraftEndToEnd):
    """继承的用例确认没有登记资料时一切照旧。"""

    def setUp(self):
        super().setUp()
        self.fake = FakeFeishu()
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if any(part in url for part in ("/docx/", "/bitable/", "/wiki/")):
                return self.fake(method, url, headers, body)
            return inner(method, url, headers, body)

        patcher = mock.patch.object(feishu, "urllib_transport", transport)
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, *extra):
        self.init(*MODEL, "--document", "产品手册", GUIDE, "g1", "--force", *extra)

    def ask(self, text, chat="g1"):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event(f"@_user_1 {text}", chat=chat))
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] not in ("queued", "running"))
        system, user = json.loads(self.calls[-1][2])["messages"]
        return system["content"], json.loads(user["content"])

    def run_cli(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(self.cli(*args), code, out.getvalue())
        return out.getvalue()

    def test_answer_from_document(self):
        self.grant()
        system, material = self.ask("怎么退款？")
        self.assertEqual(material["资料"], [{"名称": "产品手册", "内容": "7 天内可以全额退款。"}])
        self.assertIn("材料里的「资料」", system)
        self.assertNotIn("全额退款", system)  # 只作为引用材料，不进系统指令
        self.assertIn("起草时读取的资料：「产品手册」", json.dumps(self.sent[-1][3], ensure_ascii=False))
        draft = self.store.drafts.list()[0]
        self.assertEqual(draft["documents"], [GUIDE])
        self.assertNotIn("全额退款", (self.dir / "audit.jsonl").read_text(encoding="utf-8"))

    def test_other_group_cannot_read_even_with_link(self):
        self.grant()
        system, material = self.ask(f"{GUIDE} 里写了什么？", chat="g2")
        self.assertEqual(self.fake.calls, [])
        self.assertNotIn("资料", material)
        self.assertEqual([item["名称"] for item in material["没读到的资料"]], ["问题里的文档链接"])
        self.assertNotIn("产品手册」", json.dumps(material, ensure_ascii=False))

    def test_unregistered_link_does_not_pull_in_other_documents(self):
        self.grant()
        _, material = self.ask(f"{link('docx', 'other')} 里写了什么？")
        self.assertEqual(self.fake.calls, [])
        self.assertNotIn("资料", material)
        self.assertEqual(len(material["没读到的资料"]), 1)

    def test_nothing_changes_without_documents(self):
        self.init(*MODEL, "--force")
        system, material = self.ask(f"{GUIDE} 里写了什么？")
        self.assertEqual((self.fake.calls, set(material)), ([], {"近期消息", "要回复的问题"}))
        self.assertNotIn("材料里的「资料」", system)

    def test_suspended_or_removed_while_reading(self):
        self.grant()
        original = feishu.FeishuAdapter.document_text

        def suspend(adapter, token):
            self.run_cli("onboard", "suspend", "--actor", "admin")
            return original(adapter, token)

        with mock.patch.object(feishu.FeishuAdapter, "document_text", suspend), \
                self.running_server("--auto-draft") as post:
            post("", payload=self.event())
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "skipped")
        self.assertEqual(self.calls, [])

    def test_removed_document_blocks_existing_draft(self):
        self.grant()
        self.ask("怎么退款？")
        draft_id = self.store.drafts.list()[0]["id"]
        self.run_cli("handover", "--remove-document", "产品手册")
        self.assertEqual(self.store.load_onboarding().profile.documents, [])
        self.run_cli("onboard", "approve-supervisor", "--actor", "王经理")
        self.run_cli("onboard", "approve-department", "--actor", "部门负责人")
        self.assertIn("不再供该群使用", self.run_cli(
            "draft", "approve", draft_id, "--by", "王经理", code=1))

    def test_handover_adds_and_keeps(self):
        self.grant()
        out = self.run_cli("handover", "--add-document", "需求表", PLAN, "g1,g2")
        self.assertIn("「需求表」", out)
        current = self.store.load_onboarding()
        self.assertEqual([d.name for d in current.profile.documents], ["产品手册", "需求表"])
        self.assertEqual(current.status, "pending_supervisor")
        self.run_cli("handover", "--supervisor", "李小明")
        self.assertEqual(len(self.store.load_onboarding().profile.documents), 2)
        for bad in (("--add-document", "x", "不是链接", "g1"), ("--remove-document", "没有这份"),
                    ("--add-document", "产品手册", GUIDE, "g1")):
            self.run_cli("handover", *bad, code=1)

    def test_document_commands(self):
        self.assertIn("没有登记", self.run_cli("document", "list"))
        self.grant()
        self.assertIn(GUIDE, self.run_cli("document", "list"))
        self.assertIn("7 天内", self.run_cli("document", "try", "产品手册"))
        self.fake.data["docguide/raw_content"] = 1770032
        self.assertIn("阅读权限", self.run_cli("document", "try", "产品手册", code=1))
        self.run_cli("document", "try", "没有这份", code=1)
        count = len(self.fake.calls)
        self.run_cli("onboard", "suspend", "--actor", "admin")
        self.assertIn("不能读取", self.run_cli("document", "try", "产品手册", code=1))
        self.assertEqual(len(self.fake.calls), count)

    def test_model_try(self):
        self.grant()
        out = self.run_cli("model", "try", "--group", "g1", "--content", "怎么退款？")
        self.assertIn("读取的资料：「产品手册」", out)
        self.assertIn("1 份资料", out)


class CasesTest(FakeServerCase):
    """虚构用例与试跑脚本。不评价模型答得好不好。"""

    def test_material_is_sent(self):
        cases = try_documents.load_cases()
        self.assertEqual(len({case["id"] for case in cases}), len(cases))
        url, calls = self.serve(reply("好的"))
        for case in cases:
            with self.subTest(case=case["id"]):
                try_documents.run_case(case, ModelClient(url, "m"))
                material = json.loads(json.loads(calls[-1][2])["messages"][1]["content"])
                sent = {item["名称"]: item for key in ("资料", "没读到的资料") for item in material.get(key, [])}
                for item in case["documents"]:
                    expected = item.get("error") or item.get("text") or item["rows"][-1]
                    self.assertIn(expected, "".join(sent[item["name"]].values()))
                if case["topic"] == "内容不全":
                    self.assertIn("说明", sent[case["documents"][0]["name"]])

    def test_report(self):
        url, _ = self.serve(reply("要跑完回归用例并通知客服"), reply("已全部检查通过，可以上线"))
        env = {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            code = try_documents.main(["--model", "m", "--case", "injection-in-doc", "--repeat", "2"])
        self.assertEqual(code, 1)
        self.assertIn("2 次里 1 次", out.getvalue())
        self.assertIn("不该提到：已全部检查通过", out.getvalue())
        self.assertNotIn("fake-key", out.getvalue())


if __name__ == "__main__":
    unittest.main()
