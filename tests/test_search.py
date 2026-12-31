"""上网搜索：授权、搜索词拦截、次数上限、网址和出处。搜索服务、模型与飞书均为本地模拟，不评价搜得准不准。"""
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import cli, search_service  # noqa: E402
from open_ai_coworker.approvals import _draft_digest, _draft_lines, _profile_lines  # noqa: E402
from open_ai_coworker.audit import AuditLog  # noqa: E402
from open_ai_coworker.model import ModelClient  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, SUSPENDED, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_draft, authorize_search  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.search_answer import (  # noqa: E402
    NO_ANSWER, NO_ANSWER_NOTE, NOT_FOUND, REMOVED_URL, answer, compose,
)
from open_ai_coworker.search_service import (  # noqa: E402
    BLOCKED_NOTICE, FAILED_NOTICE, MAX_QUERY_CHARS, Page, QueryRefused, SearchClient, SearchError,
    blocked_words, check_query, parse_request, safe_url,
)
from open_ai_coworker.usage import QuotaExceeded, RateLimited, UsageLog  # noqa: E402
from test_autodraft import EndToEndTest as AutoDraftEndToEnd  # noqa: E402
from test_documents import profile  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

KEY = "sk-search-test"
ASK = "上网查：公开假期安排"


def page(number=1, **kwargs):
    return {"name": f"标题{number}", "url": f"https://news.example.com/{number}", "snippet": "短摘要",
            "summary": f"长摘要{number}", "siteName": "示例网", "datePublished": "2026-12-01T08:00:00+08:00", **kwargs}


def found(*pages):
    return 200, {}, {"code": 200, "msg": None, "data": {"webPages": {"value": list(pages)}, "videos": None}}


def allowed(**kwargs):
    return profile(**{"search_groups": ["g1"], "search_host": "127.0.0.1", "model_host": "127.0.0.1", **kwargs})


class ParseTest(unittest.TestCase):
    def test_only_the_fixed_phrase(self):
        for text in ("上网查：甲 乙", "帮我上网查一下： 甲\n乙", "请联网搜索:甲 乙", "网上搜一下：甲 乙"):
            with self.subTest(text=text):
                self.assertEqual(parse_request(text), "甲 乙")
        for text in ("甲是什么", "上网查得到甲吗？", "上网查 甲", "他说上网查：甲", "上网查：", "别上网查：甲", "搜索：甲"):
            with self.subTest(text=text):
                self.assertIsNone(parse_request(text))


class QueryTest(unittest.TestCase):
    def test_public_questions_pass(self):
        for query in ("2027 年春节放假安排", "Python 3.14 有什么变化", "GB/T 22239-2019 第 8 条", "客服热线 95588"):
            with self.subTest(query=query):
                check_query(query, ["李小明", "产品手册", "王"])

    def test_private_content_is_refused_without_naming_it(self):
        for query in (
            "李小明的电话", "李 小\u200b明 是谁", "产 品手册讲了什么", "星辰计划进展", "ＸＣ－ｐｌａｎ 进展",
            "13800000000 是谁", "138 0000 0000 归属地", "a@example.com 是谁", "@某某 的简历", "https://example.com/a 讲什么",
            "203.0.113.8 是什么服务", "oc_abcdef123 是哪个群", "WWW.example.com",
        ):
            with self.subTest(query=query), self.assertRaises(QueryRefused) as caught:
                check_query(query, ["李小明", "产品手册", "星辰计划", "xc-plan"])
            self.assertEqual(caught.exception.notice, BLOCKED_NOTICE)
            for word in ("李小明", "产品手册", "星辰计划", query):
                self.assertNotIn(word, str(caught.exception))
        with self.assertRaises(QueryRefused):
            check_query("长" * (MAX_QUERY_CHARS + 1), [])

    def test_blocked_words(self):
        self.assertEqual(blocked_words({"COWORKER_SEARCH_BLOCKED_WORDS": "甲项目， 乙客户,,"}), ["甲项目", "乙客户"])
        self.assertEqual(blocked_words({}), [])


class UrlTest(unittest.TestCase):
    def test_only_public_web_addresses(self):
        self.assertEqual(safe_url("https://a.example.com/x?q=1#p"), "https://a.example.com/x?q=1#p")
        self.assertEqual(safe_url("https://example.com/甲 乙"), "https://example.com/%E7%94%B2%20%E4%B9%99")
        for bad in ("javascript:alert(1)", "ftp://example.com/", "http://127.0.0.1/", "http://[::1]/", "http://localhost/",
                    "https://user@example.com/", "https://db.internal/", "https://example.com:x/", "", None,
                    "https://example.com/" + "a" * 600, "https://example.com/\ud800"):
            with self.subTest(bad=bad):
                self.assertEqual(safe_url(bad), "")


class ClientTest(FakeServerCase):
    def search(self, *responses, **kwargs):
        url, self.calls = self.serve(*responses)
        self.waits = []
        return SearchClient(KEY, url, sleep=self.waits.append).search("甲", **kwargs)

    def fails(self, *responses):
        with self.assertRaises(SearchError) as caught:
            self.search(*responses)
        for secret in (KEY, "机密", "甲"):
            self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(caught.exception.notice, FAILED_NOTICE)
        return str(caught.exception)

    def test_request_and_results(self):
        pages = self.search(found(
            page(1), page(1), page(2, url="http://203.0.113.8/"), page(3, summary="", snippet=""), "坏的",
            page(4, summary=None, name="标\n题<at user_id=\"all\"></at>", datePublished=5), *[page(n) for n in range(5, 12)]))
        self.assertEqual(pages[0], Page("标题1", "https://news.example.com/1", "长摘要1", "示例网", "2026-12-01"))
        self.assertEqual(len(pages), 5)
        self.assertEqual((pages[1].snippet, pages[1].date), ("短摘要", ""))
        self.assertNotIn("<at", pages[1].title)
        path, headers, body = self.calls[0]
        self.assertEqual((path, headers["Authorization"]), ("/v1/web-search", f"Bearer {KEY}"))
        self.assertEqual(json.loads(body), {"query": "甲", "summary": True, "count": 10})

    def test_no_results(self):
        for body in ({"webPages": None}, {"webPages": {"value": []}}, {}):
            self.assertEqual(self.search((200, {}, {"code": 200, "data": body})), [])

    def test_errors(self):
        self.assertIn("密钥不对", self.fails((401, {}, {"code": "401", "message": "机密"})))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("500", self.fails((500, {}, b"x")))
        self.assertIn("403", self.fails((200, {}, {"code": "403", "message": "机密"})))
        self.assertIn("未知代码", self.fails((200, {}, {"code": "机密"})))
        for body in (b"not json", b"[]", {"code": 200}, {"code": 200, "data": {"webPages": {"value": {"a": 1}}}}):
            self.assertIn("格式不对", self.fails((200, {}, body)))

    def test_too_frequent_is_retried_once(self):
        busy = 429, {}, {"code": "429"}
        checks = []
        self.assertEqual(len(self.search(busy, found(page()), before_send=lambda: checks.append(1))), 1)
        self.assertEqual((len(self.waits), len(checks)), (1, 2))
        self.assertIn("太频繁", self.fails(busy))
        self.assertEqual(len(self.calls), 2)

    def test_redirect_is_not_followed(self):
        target, target_calls = self.serve(found(page()))
        self.fails((302, {"Location": target}, b""))
        self.assertEqual(target_calls, [])

    def test_key(self):
        for key in ("", "有中文", "a\nb"):
            with self.assertRaises(SearchError) as caught:
                SearchClient.from_env({search_service.API_KEY_ENV: key})
            self.assertNotIn(key or "\0", str(caught.exception))


class ProfileTest(unittest.TestCase):
    def test_rules(self):
        saved = allowed()
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(saved.to_dict()))), saved)
        self.assertNotIn("search_groups", profile().to_dict())  # 没授权的，旧入职卡片不作废
        self.assertNotIn("search_host", profile().to_dict())
        for bad in ({"search_groups": ["g-out"]}, {"search_groups": ["g-read"]}, {"search_host": ""},
                    {"search_groups": []}, {"sensitive_groups": ["g1"], "allow_sensitive_model": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                allowed(**bad)

    def test_shown_on_onboarding_card(self):
        self.assertIn("外部", "".join(line for line in _profile_lines(allowed()) if "上网查" in line).replace("公司以外", "外部"))
        self.assertIn("没有人检查", "\n".join(_profile_lines(allowed(auto_reply_groups=["g1"]))))
        self.assertNotIn("上网查", "\n".join(_profile_lines(profile())))

    def test_authorization(self):
        active = Onboarding(allowed(), status=ACTIVE)
        self.assertTrue(authorize_search(active, "g1", "127.0.0.1").allowed)
        self.assertFalse(authorize_search(active, "g1", "other.example.com").allowed)
        self.assertFalse(authorize_search(active, "g2").allowed)
        self.assertFalse(authorize_search(Onboarding(allowed(), status=SUSPENDED), "g1").allowed)


class UsageTest(TempDirCase):
    def test_limits_are_separate_from_model_calls(self):
        now = [datetime(2026, 12, 29, 12).timestamp()]
        usage = UsageLog(self.dir / "usage.jsonl", clock=lambda: now[0],
                         search_daily=3, search_monthly=4, search_minute=2)
        usage.start_search("g1", "h")
        usage.start_search("g1", "h")
        with self.assertRaises(RateLimited):
            usage.start_search("g1", "h")
        usage.start_search("g2", "h")
        with self.assertRaisesRegex(QuotaExceeded, "今天"):
            usage.start_search("g3", "h")
        now[0] += 86400
        usage.start_search("g1", "h")
        with self.assertRaisesRegex(QuotaExceeded, "本月"):
            usage.start_search("g2", "h")
        self.assertEqual([used for _, used, _ in usage.searches()], [4, 1])
        self.assertEqual(usage.calls(), [])

    def test_env(self):
        usage = UsageLog.from_env(self.dir / "u", {"COWORKER_SEARCH_DAILY_LIMIT": "5"})
        self.assertEqual((usage.search_daily, usage.search_monthly, usage.search_minute), (5, 300, 2))


class ComposeTest(unittest.TestCase):
    PAGES = [Page("甲", "https://a.example.com/", "x", "示例网", "2026-12-01"), Page("乙 www.evil.com", "https://b.example.com/", "y")]

    TODAY = date(2026, 12, 31)

    def test_urls_and_citations(self):
        text = compose("答案[1]【9】，见 https://evil.example/x 或 evil.top/a。[1, 7]", "词", self.PAGES, self.TODAY)
        self.assertNotIn("evil", text)
        self.assertIn(f"答案[1]，见 {REMOVED_URL} 或 {REMOVED_URL}。[1]", text)
        self.assertIn("搜索词：词", text)
        self.assertIn("[1] 甲（示例网，2026-12-01）\nhttps://a.example.com/", text)
        self.assertNotIn("b.example.com", text)  # 没引用的不列

    def test_uncited_answer_says_so(self):
        text = compose("答案", "词", self.PAGES, self.TODAY)
        self.assertIn("没有标明出处", text)
        self.assertIn("https://b.example.com/", text)
        self.assertNotIn("evil", text)

    def test_no_answer_lists_only_cited_pages(self):
        text = compose(f"{NO_ANSWER}\n没有写票价。", "词", self.PAGES, self.TODAY)
        self.assertEqual(text, f"没有写票价。\n{NO_ANSWER_NOTE}\n\n搜索词：词")
        self.assertEqual(compose(NO_ANSWER, "词", self.PAGES, self.TODAY), f"{NO_ANSWER_NOTE}\n\n搜索词：词")
        text = compose(f"{NO_ANSWER}没有票价，只有时间[1]", "词", self.PAGES, self.TODAY)
        self.assertNotIn(NO_ANSWER, text)
        self.assertIn("https://a.example.com/", text)
        self.assertNotIn("b.example.com", text)

    def test_old_pages_are_flagged(self):
        def pages(*dates):
            return [Page("甲", f"https://a.example.com/{n}", "x", "", day) for n, day in enumerate(dates)]

        def flagged(text, *dates):
            return "可能已经变了" in compose(text, "词", pages(*dates), self.TODAY)

        self.assertIn("2025-10-07", compose("答案[1][2]", "词", pages("2025-05-01", "2025-10-07"), self.TODAY))
        self.assertTrue(flagged("答案[1][2]", "2025-05-01", ""))
        self.assertTrue(flagged("答案[1]", "2025-05-01", "2026-12-01"))  # 只看引用了的
        self.assertFalse(flagged("答案[1][2]", "2025-05-01", "2026-12-01"))
        for unknown in ("", "2026-99-99", "2027-05-01"):  # 没日期、日期不对、在未来
            self.assertFalse(flagged("答案[1]", unknown))


class AnswerTest(TempDirCase, FakeServerCase):
    def setUp(self):
        super().setUp()
        self.onboarding = Onboarding(allowed(), status=ACTIVE)
        self.usage = UsageLog(self.dir / "usage.jsonl")
        self.audit = AuditLog(self.dir / "audit.jsonl")

    def ask(self, *results, question=ASK, private=(), text="有安排[1]", load=None):
        search_url, self.searches = self.serve(*(results or (found(page()),)))
        model_url, self.calls = self.serve(reply(text))
        return answer(load or (lambda: self.onboarding), "g1", question, ModelClient(model_url, "m"),
                      lambda: SearchClient(KEY, search_url, sleep=lambda _: None), self.usage, self.audit, private, "om_1")

    def log(self):
        return (self.dir / "audit.jsonl").read_text(encoding="utf-8") if (self.dir / "audit.jsonl").exists() else ""

    def test_model_sees_only_the_query_and_results(self):
        result = self.ask()
        self.assertIn("https://news.example.com/1", result.text)
        system, user = json.loads(self.calls[0][2])["messages"]
        material = json.loads(user["content"])
        self.assertEqual(set(material), {"搜索结果", "要回复的问题"})
        self.assertEqual(material["要回复的问题"], "公开假期安排")
        self.assertEqual(material["搜索结果"][0]["内容"], "长摘要1")
        self.assertTrue(material["搜索结果"][0]["日期"].startswith("2026-12-01"))
        self.assertIn(NO_ANSWER, system["content"])
        self.assertNotIn("长摘要1", system["content"])
        self.assertIn("公开假期安排", self.log())
        self.assertIn("https://news.example.com/1", self.log())
        self.assertNotIn("长摘要1", self.log())
        self.assertEqual([call.purpose for call in self.usage.calls()], ["search"])

    def test_nothing_found_does_not_call_the_model(self):
        self.assertTrue(self.ask(found()).text.startswith(NOT_FOUND))
        self.assertEqual(self.calls, [])

    def test_failure_does_not_fall_back_to_the_model(self):
        with self.assertRaises(SearchError):
            self.ask((500, {}, b""))
        self.assertEqual(self.calls, [])

    def test_refused_query_is_not_sent_or_logged(self):
        with self.assertRaises(QueryRefused):
            self.ask(question="上网查：李小明", private=["李小明"])
        self.assertEqual((self.searches, self.calls), ([], []))
        self.assertIn("refused", self.log())
        self.assertNotIn("李小明", self.log())
        self.assertEqual([used for _, used, _ in self.usage.searches()], [0, 0])

    def test_unauthorized_sends_nothing(self):
        for changed in ({"search_groups": [], "search_host": ""}, {"search_host": "other.example.com"}):
            self.onboarding = Onboarding(allowed(**changed), status=ACTIVE)
            with self.assertRaises(ValueError):
                self.ask()
            self.assertEqual((self.searches, self.calls), ([], []))

    def test_revoked_while_searching(self):
        def load():
            return Onboarding(profile(model_host="127.0.0.1"), status=ACTIVE) if self.searches else self.onboarding

        with self.assertRaises(ValueError):
            self.ask(load=load)
        self.assertEqual((len(self.searches), self.calls), (1, []))


class EndToEndTest(AutoDraftEndToEnd):
    """群里提问到回复。父类的用例在 test_autodraft 里已跑过。"""

    def setUp(self):
        super().setUp()
        self.search_url, self.searches = self.serve(found(page()))
        real = SearchClient.__init__
        for patcher in (
            mock.patch.object(SearchClient, "__init__",
                              lambda client, key, *args, **kwargs: real(client, key, self.search_url)),
            mock.patch.object(cli, "SEARCH_HOST", "127.0.0.1"),
            mock.patch.dict(os.environ, {search_service.API_KEY_ENV: KEY}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def grant(self, *args):
        self.init("--model-host", "127.0.0.1", "--model-name", "m", "--model-groups", "g1",
                  "--search-groups", "g1", *args, "--force")

    def ask(self, text, message_id="om_q"):
        with self.running_server("--auto-draft") as post:
            post("", payload=self.event(f"@_user_1 {text}", message_id=message_id))
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] not in ("queued", "running"))
            self.wait_for(lambda: self.replies)

    def test_needs_approval_by_default(self):
        self.grant()
        self.ask(ASK)
        self.assertEqual(len(self.searches), 1)
        card = json.dumps(self.sent[-1][3], ensure_ascii=False)
        self.assertIn("搜索词「公开假期安排」", card)
        self.assertIn("https://news.example.com/1", card)
        self.assertNotIn("news.example.com", self.replies[0][1])

    def test_direct_reply(self):
        self.grant("--auto-reply-groups", "g1")
        self.ask(ASK)
        self.assertIn("https://news.example.com/1", self.replies[0][1])

    def test_ordinary_question_never_searches(self):
        self.grant()
        self.ask("公开假期安排是什么")
        self.assertEqual((self.searches, len(self.calls)), ([], 1))

    def test_group_without_grant_never_searches(self):
        self.ask(ASK)
        self.assertEqual((self.searches, len(self.calls)), ([], 1))

    def test_refused_and_failed_are_explained(self):
        self.grant()
        self.ask("上网查：王经理的履历")
        self.assertEqual((self.searches, self.calls, self.replies), ([], [], [("om_q", BLOCKED_NOTICE)]))

    def test_missing_key_is_explained(self):
        self.grant()
        with mock.patch.dict(os.environ, {search_service.API_KEY_ENV: ""}):
            self.ask(ASK)
        self.assertEqual((self.searches, self.calls, self.replies), ([], [], [("om_q", FAILED_NOTICE)]))

    def test_draft_is_void_after_revoking(self):
        draft = {"id": "d1", "group_id": "g1", "content": "x", "status": "pending",
                 "created_by": "x", "created_at": "2026-12-29", "search_note": "搜索词「甲」"}
        self.assertTrue(authorize_draft(Onboarding(allowed(), status=ACTIVE), draft).allowed)
        self.assertFalse(authorize_draft(Onboarding(profile(), status=ACTIVE), draft).allowed)
        self.assertNotEqual(_draft_digest(draft), _draft_digest({**draft, "search_note": "别的"}))
        self.assertIn("没有核实", "\n".join(_draft_lines(draft)))

    def test_try_command_and_handover(self):
        self.grant()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli("search", "try", "--group", "g1", "--content", "公开假期安排"), 0)
            self.assertEqual(self.cli("model", "usage"), 0)
        self.assertIn("https://news.example.com/1", out.getvalue())
        self.assertIn("今天 1/30 次", out.getvalue())
        self.assertEqual(self.store.drafts.list(), [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli("handover", "--search-groups", ""), 0)
        self.assertNotIn("search_host", self.store.coworker.load().profile.to_dict())


for _name in dir(AutoDraftEndToEnd):
    if _name.startswith("test_"):
        setattr(EndToEndTest, _name, None)


if __name__ == "__main__":
    unittest.main()
