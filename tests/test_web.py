"""只读后台：谁能登录、会话何时失效、来源核对、哪些正文不显示、数字和命令行一致。"""
import contextlib
import hashlib
import http.client
import io
import json
import re
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import web_samples  # noqa: E402
from test_approvals import FeishuCase  # noqa: E402
from test_governance import TempDirCase  # noqa: E402

from open_ai_coworker import cli, feishu  # noqa: E402
from open_ai_coworker.audit import AuditLog  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from open_ai_coworker.web import check_host, check_public_url, make_server  # noqa: E402
from open_ai_coworker.web_data import R_FAILED, View  # noqa: E402
from open_ai_coworker.web_login import CODE_TTL_SECONDS, ChatNames, LoginCodes, is_login_command  # noqa: E402
from open_ai_coworker.web_pages import PAGES, tag  # noqa: E402

PUBLIC = "https://coworker.example.com"


def snapshot(directory):
    """每个文件的内容、权限和修改时间，加上目录自己的修改时间。"""
    files = {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mode, p.stat().st_mtime_ns)
             for p in directory.iterdir()}
    return files, directory.stat().st_mtime_ns


class LoginCodesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.now = Path(tmp.name), 1000.0
        self.codes = LoginCodes(self.dir / "web_codes.json", AuditLog(self.dir / "audit.jsonl"), lambda: self.now)

    def test_command(self):
        for text, expected in (("后台登录", True), (" 后台登录。", True), ("后台登录怎么弄", False), ("", False)):
            self.assertEqual(is_login_command(text), expected, text)

    def test_only_hash_is_stored(self):
        code = self.codes.issue("admin")
        plain = code.replace("-", "")
        for path in self.dir.iterdir():
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(plain, text)
            self.assertNotIn(code, text)

    def test_find_tolerates_spacing_and_expires(self):
        code = self.codes.issue("admin")
        self.assertIsNotNone(self.codes.find(f" {code.lower().replace('-', ' ')}\n"))
        for bad in ("", "x", "é" * 16, "A" * 16, code + "A"):
            self.assertIsNone(self.codes.find(bad), bad)
        self.now += CODE_TTL_SECONDS
        self.assertIsNone(self.codes.find(code))

    def test_same_message_issues_once(self):
        self.assertIsNotNone(self.codes.issue("王经理", "p1", "om_1"))
        self.now += CODE_TTL_SECONDS + 1  # 平台过一会儿才重推
        self.assertIsNone(self.codes.issue("王经理", "p1", "om_1"))

    def test_chat_names_only_allowlisted(self):
        names = ChatNames(self.dir / "chat_names.json")
        names.refresh([{"chat_id": "g1", "name": "一群"}, {"chat_id": "g9", "name": "别的群"}], ["g1", "g2"])
        names.refresh([{"chat_id": "g2", "name": "二群"}, {"chat_id": "g1", "name": ""}], ["g1", "g2"])
        self.assertEqual(names.load(), {"g1": "一群", "g2": "二群"})


class PrivateCommandTest(FeishuCase):
    def setUp(self):
        super().setUp()
        self.chats = [{"chat_id": "g1", "name": "一群"}, {"chat_id": "g9", "name": "不在白名单的群"}]
        patcher = mock.patch.object(feishu.FeishuAdapter, "joined_chats", lambda adapter: self.chats)
        patcher.start()
        self.addCleanup(patcher.stop)

    def enable(self):
        self.bind("部门负责人", "ou_dept")
        self.init("--force", "--department-approver", "部门负责人", active=False)
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)

    def say(self, *messages):
        with contextlib.redirect_stdout(io.StringIO()), self.running_server() as post:
            for sender, message_id in messages:
                post("", payload={
                    "header": {"event_type": "im.message.receive_v1", "token": "verify-me"},
                    "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": sender}},
                              "message": {"chat_id": "oc_p2p", "message_id": message_id, "chat_type": "p2p",
                                          "message_type": "text", "content": json.dumps({"text": "后台登录"})}}})

    def test_supervisor_gets_one_code_per_message(self):
        self.enable()
        self.say(("ou_wang", "om_1"), ("ou_wang", "om_1"))
        self.assertEqual([(kind, to) for kind, to, *_ in self.sent], [("open_id", "ou_wang")])
        code = re.search(r"[A-Z2-7]{4}(?:-[A-Z2-7]{4}){3}", self.sent[0][3]["text"])[0]
        self.assertEqual(self.store.login_codes.find(code)["name"], "王经理")
        entry = [e for e in self.store.audit.all() if e["action"] == "web.login_code"]
        self.assertEqual([(e["actor"], e["via"], e["auth"]) for e in entry],
                         [("王经理", "feishu_message", "verified")])
        self.assertEqual(self.store.chat_names.load(), {"g1": "一群"})

    def test_others_get_nothing(self):
        self.enable()
        self.say(("ou_li", "om_1"), ("ou_dept", "om_2"), ("ou_unknown", "om_3"))
        self.assertEqual(self.sent, [])
        self.assertFalse(self.store.login_codes.path.exists())

    def test_local_mode_gets_nothing(self):
        self.say(("ou_wang", "om_1"))
        self.assertEqual(self.sent, [])
        self.assertFalse(self.store.login_codes.path.exists())


class WebCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "data"
        self.dir.mkdir(mode=0o700)
        # 固定在下午，「几小时前」不会跨到昨天
        self.now = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0).timestamp()
        self.store = web_samples.build(self.dir, self.now)
        self.store.login_codes._clock = lambda: self.now
        patcher = mock.patch.dict("os.environ", {"COWORKER_MODEL_DAILY_LIMIT": "10"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def view(self, **env):
        return View(self.store, lambda: self.now, env or None)


class ServerCase(WebCase):
    def setUp(self):
        super().setUp()
        self.start()

    def start(self, public_url=PUBLIC):
        self.server = make_server(self.store, "127.0.0.1", 0, public_url, lambda: self.now)
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        with contextlib.redirect_stderr(io.StringIO()) as self.log:
            connection.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
            response = connection.getresponse()
            return response, response.read().decode("utf-8")

    def login(self, code, **headers):
        headers = {"Origin": self.origin, **headers}
        return self.request("POST", "/login", urlencode({"code": code}), **headers)[0]

    def session(self, person="王经理"):
        person_id = self.store.people.find_active(name=person)["id"] if person else ""
        response = self.login(self.store.login_codes.issue(person or "admin", person_id))
        self.assertEqual(response.status, 303)
        return response.headers["Set-Cookie"].split(";")[0]


class LoginTest(ServerCase):
    def test_nothing_visible_before_login(self):
        for path in (*PAGES, "/nope", "/activity?days=30"):
            response, body = self.request("GET", path)
            self.assertEqual((response.status, response.headers["Location"], body), (303, "/login", ""), path)
        response, body = self.request("GET", "/login")
        self.assertEqual(response.status, 200)
        self.assertNotIn("小同", body)
        self.assertEqual(self.request("GET", "/", Cookie="coworker_web=forged")[0].status, 303)

    def test_code_works_once(self):
        code = self.store.login_codes.issue("admin")
        self.assertEqual(self.login(code).status, 303)
        self.assertEqual(self.login(code).status, 403)

    def test_simultaneous_use_admits_one(self):
        code, results = self.store.login_codes.issue("admin"), []

        def attempt():
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            connection.request("POST", "/login", urlencode({"code": code}), {"Origin": self.origin})
            results.append(connection.getresponse().status)
            connection.close()

        with contextlib.redirect_stderr(io.StringIO()):
            threads = [threading.Thread(target=attempt) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(results), [303] + [403] * 7)

    def test_expired_wrong_or_earlier_code(self):
        code = self.store.login_codes.issue("admin")
        self.now += CODE_TTL_SECONDS
        self.assertEqual(self.login(code).status, 403)
        self.assertEqual(self.login("AAAA-AAAA-AAAA-AAAA").status, 403)
        code = self.store.login_codes.issue("admin")
        self.now += 1
        self.start()  # 重启后不知道这个码用没用过
        self.assertEqual(self.login(code).status, 403)

    def test_code_or_session_of_non_supervisor(self):
        person = self.store.people.find_active(name="李小明")
        self.assertEqual(self.login(self.store.login_codes.issue("李小明", person["id"])).status, 403)

    def assert_supervisor_locked_out(self, change):
        cookie, admin = self.session(), self.session("")
        code = self.store.login_codes.issue("王经理", self.store.people.find_active(name="王经理")["id"])
        self.assertEqual(self.request("GET", "/", Cookie=cookie)[0].status, 200)
        change()
        self.assertEqual(self.request("GET", "/", Cookie=cookie)[0].status, 303)
        self.assertEqual(self.login(code).status, 403)
        self.assertEqual(self.request("GET", "/", Cookie=admin)[0].status, 200)

    def test_disabled_supervisor(self):
        self.assert_supervisor_locked_out(lambda: self.store.people.disable(
            self.store.people.find_active(name="王经理")["id"], "admin"))

    def test_handover(self):
        def change():
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                # 没有飞书凭据，卡片发不出去，所以返回 1；交接本身已生效
                cli.main(["--data-dir", str(self.dir), "handover", "--supervisor", "李小明"])
            self.assertEqual(self.store.load_onboarding().profile.supervisor, "李小明")
        self.assert_supervisor_locked_out(change)

    def test_session_expires_logs_out_and_dies_with_restart(self):
        cookie = self.session("")
        self.now += 8 * 3600 - 1
        self.assertEqual(self.request("GET", "/", Cookie=cookie)[0].status, 200)
        self.now += 1
        self.assertEqual(self.request("GET", "/", Cookie=cookie)[0].status, 303)
        cookie = self.session("")
        response, _ = self.request("POST", "/logout", "", Origin=self.origin, Cookie=cookie)
        self.assertIn("Max-Age=0", response.headers["Set-Cookie"])
        self.assertEqual(self.request("GET", "/", Cookie=cookie)[0].status, 303)
        cookie = self.session("")
        self.start()
        self.assertEqual(self.request("GET", "/", Cookie=cookie)[0].status, 303)


class RequestTest(ServerCase):
    def test_forged_origin_and_host(self):
        code = self.store.login_codes.issue("admin")
        for origin in ("https://evil.example.com", "null", "", f"http://127.0.0.1:{self.port + 1}"):
            self.assertEqual(self.login(code, Origin=origin).status, 403, origin)
        response, _ = self.request("POST", "/login", urlencode({"code": code}))  # 没有 Origin
        self.assertEqual(response.status, 403)
        for host in ("evil.example.com", f"evil.example.com:{self.port}", "127.0.0.1"):
            response, body = self.request("GET", "/login", Host=host)
            self.assertEqual(response.status, 421, host)
            self.assertNotIn("登录码", body)
        self.assertEqual(self.login(code).status, 303)  # 被拒的请求没有用掉登录码

    def test_cookie_flags(self):
        plain = self.login(self.store.login_codes.issue("admin")).headers["Set-Cookie"]
        secure = self.login(self.store.login_codes.issue("admin"), Origin=PUBLIC,
                            Host="coworker.example.com").headers["Set-Cookie"]
        for cookie in (plain, secure):
            self.assertIn("HttpOnly; SameSite=Strict", cookie)
        self.assertNotIn("Secure", plain)
        self.assertTrue(secure.endswith("; Secure"))

    def test_headers_and_no_scripts(self):
        cookie = self.session("")
        for path in PAGES:
            response, body = self.request("GET", path, Cookie=cookie)
            self.assertEqual(response.status, 200, path)
            self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotRegex(body, r"(?i)<script|<img|style=|https?://")

    def test_only_reads(self):
        cookie = self.session("")
        response, _ = self.request("POST", "/pending", "x=1", Origin=self.origin, Cookie=cookie)
        self.assertEqual(response.status, 404)
        for method in ("PUT", "DELETE", "PATCH"):
            self.assertEqual(self.request(method, "/", Cookie=cookie)[0].status, 501)
        for length in ("9999", "-1", "x"):
            response, _ = self.request("POST", "/login", None, Origin=self.origin, Content_Length=length)
            self.assertEqual(response.status, 413, length)

    def test_data_directory_untouched(self):
        cookie = self.session("")
        self.dir.joinpath("audit.jsonl").chmod(0o644)  # 权限不对也不去改
        before = snapshot(self.dir)
        for path in (*PAGES, "/activity?days=30", "/usage?days=30", "/nope"):
            self.request("GET", path, Cookie=cookie)
        self.login("AAAA-AAAA-AAAA-AAAA")
        self.request("POST", "/logout", "", Origin=self.origin, Cookie=cookie)
        self.assertEqual(snapshot(self.dir), before)

    def test_broken_file_gives_plain_error(self):
        cookie = self.session("")
        self.dir.joinpath("todos.json").write_text(f'["{web_samples.SECRET}"', encoding="utf-8")
        response, body = self.request("GET", "/pending", Cookie=cookie)
        self.assertEqual(response.status, 500)
        self.assertNotIn(web_samples.SECRET, body)
        self.assertNotIn("Traceback", body)


class SettingsTest(TempDirCase):
    def test_only_loopback(self):
        for host in ("127.0.0.1", "localhost"):
            self.assertEqual(check_host(host), host)
            make_server(None, host, 0).server_close()  # 接受的地址都要真的能监听
        for host in ("0.0.0.0", "::", "::1", "", "example.com", "8.8.8.8"):
            with self.assertRaises(ValueError, msg=host):
                check_host(host)

    def test_public_url(self):
        self.assertEqual(check_public_url("https://Coworker.example.com/"), PUBLIC)
        for url in ("http://coworker.example.com", PUBLIC + "/x", "coworker.example.com",
                    "https://a@coworker.example.com"):
            with self.assertRaises(ValueError, msg=url):
                check_public_url(url)

    def test_refuses_to_start(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.cli("web", "serve", "--port", "0"), 1)  # 没有档案
            with contextlib.redirect_stdout(io.StringIO()):
                self.init()
            self.assertEqual(self.cli("web", "serve", "--port", "0", "--host", "0.0.0.0"), 1)

    def test_admin_code_works_without_feishu(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.dict("os.environ", {"FEISHU_APP_ID": "", "FEISHU_APP_SECRET": ""}):
            self.init()
            self.assertEqual(self.cli("web", "login-code", "--by", "admin"), 0)
        code = re.search(r"[A-Z2-7]{4}(?:-[A-Z2-7]{4}){3}", out.getvalue())[0]
        self.assertEqual(cli.Store(str(self.dir)).login_codes.find(code)["person_id"], "")


class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = set()

    def handle_starttag(self, name, attrs):
        self.tags.add(name)


class ContentTest(ServerCase):
    def setUp(self):
        super().setUp()
        cookie = self.session("")
        self.pages = {path: self.request("GET", path, Cookie=cookie)[1]
                      for path in (*PAGES, "/activity?days=30", "/usage?days=30")}

    def test_confidential_text_never_shown(self):
        for path, body in self.pages.items():
            self.assertNotIn(web_samples.SECRET, body, path)
            self.assertNotRegex(body, r"\bou_|oc-p2p", path)
        activity = self.pages["/activity"]
        for reason in ("私聊提问，不显示", "限定谁能问的资料，不显示", "敏感群，不显示", "私聊里查邮件，不显示", "已不在档案里", "只显示种类和结果"):
            self.assertIn(reason, activity)
        self.assertIn("私聊 · 李小明", activity)
        self.assertIn("可用的群：项目周会群", activity)
        self.assertIn("用了别的群的记忆：产品讨论群", activity)

    def test_access_lists_mailboxes_and_shared_memory(self):
        self.assertIn("免逐条审批：项目周会群的建任务、约会议", self.pages["/access"])
        self.assertIn("互通团队记忆：项目周会群、产品讨论群", self.pages["/access"])
        self.assertIn("客服邮箱", self.pages["/access"])

    def test_ordinary_text_shown_and_escaped(self):
        activity = self.pages["/activity"]
        self.assertIn("本周值班：李小明，联系 （账号）", activity)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", activity)
        for path, body in self.pages.items():
            parser = TextOnly()
            parser.feed(body)
            self.assertFalse(parser.tags & {"script", "img"}, path)

    def test_document_that_became_restricted_is_hidden(self):
        state = json.loads(self.dir.joinpath("coworker.json").read_text(encoding="utf-8"))
        state["profile"]["documents"] = []
        self.dir.joinpath("coworker.json").write_text(json.dumps(state), encoding="utf-8")
        found = [a for a in self.view().activities(1) if "本周值班" in a.answer]
        self.assertEqual(found, [])

    def test_escape_in_attributes(self):
        self.assertEqual(tag("a", "<b>", title='"><script>'), '<a title="&quot;&gt;&lt;script&gt;">&lt;b&gt;</a>')


class NumbersTest(WebCase):
    def test_waiting(self):
        waiting = {w.title: w for w in self.view().waiting()}
        self.assertEqual(set(waiting), {
            "回复草稿：建议放在周三下午", "回复草稿：这张卡片已经过期", "记住：周报周四 17 点前交", "记住",
            "写资料：「值班表」", "建任务 1：整理接口清单", "约会议 1", "代拟审批单：请假"})
        self.assertEqual((waiting["记住"].note, waiting["约会议 1"].who), ("敏感群，不显示内容", "王经理"))
        self.assertEqual(waiting["代拟审批单：请假"].who, "申请人本人")
        self.assertEqual(waiting["回复草稿：建议放在周三下午"].left, "23 小时")
        self.assertEqual([w.title for w in self.view().waiting() if w.stuck], ["回复草稿：这张卡片已经过期"])
        pending = self.store.drafts.list("pending")  # 与 draft list --status pending 一致
        self.assertEqual(sum(title.startswith("回复草稿") for title in waiting), len(pending))

    def test_expired_filing_is_not_waiting(self):
        self.now += 24 * 3600
        self.assertFalse([w for w in self.view().waiting() if "审批单" in w.title])

    def test_answers_and_failures(self):
        view = self.view()
        week = view.answered()
        self.assertEqual(len(week), 7)
        self.assertEqual(week[-1][1], 7)  # 不含定时任务
        self.assertEqual({a.status for a in view.activities(1) if a.result == R_FAILED}, {"模型超时", "没有成功，管理员可用 model jobs 看原因"})
        mail = [a for a in view.activities(1) if a.kind == "邮件"]
        self.assertEqual([(a.where, a.group, a.who) for a in mail], [("私聊", "", "李小明")])

    def _undelivered(self, status: str, decided: bool, group: str = "g-week", reason: str = "没有发出：超时"):
        """草稿写好了，但卡片或回复没有发出去。"""
        drafts = json.loads((self.dir / "drafts.json").read_text(encoding="utf-8"))
        jobs = json.loads((self.dir / "jobs.json").read_text(encoding="utf-8"))
        drafts, jobs = [d for d in drafts if d["id"] != "d-lost"], [j for j in jobs if j["draft_id"] != "d-lost"]
        sample = next(d for d in drafts if d["id"] == "d-auto")
        at = datetime.fromtimestamp(self.now - 600, timezone.utc).isoformat()
        drafts.append({**sample, "id": "d-lost", "reply_to": "om_lost", "group_id": group, "status": status,
                       "created_at": at, "decided_at": at if decided else None, "sent_at": None})
        jobs.append({**jobs[0], "message_id": "om_lost", "draft_id": "d-lost", "group_id": group,
                     "status": "failed", "reason": reason, "asked_at": self.now - 620,
                     "started_at": self.now - 615, "finished_at": self.now - 590})
        (self.dir / "drafts.json").write_text(json.dumps(drafts), encoding="utf-8")
        (self.dir / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")

    def _lost(self):
        return next(a for a in self.view().activities(1) if a.time == self.now - 620)

    def test_undelivered_draft_counts_as_failure(self):
        before = len(self.view().failed_today())
        for status, decided in (("pending", False), ("sendable", True)):
            with self.subTest(status):
                self._undelivered(status, decided)
                lost = self._lost()
                self.assertEqual((lost.result, lost.status), (R_FAILED, "没有发出：超时"))
                self.assertIn((self.now - 590, "没有发出：超时"), lost.steps)
                self.assertEqual(len(self.view().failed_today()), before + 1)

    def test_undelivered_reason_is_hidden_with_the_content(self):
        self._undelivered("sendable", True, group="g-hr", reason=web_samples.SECRET)
        lost = self._lost()
        self.assertEqual(lost.result, R_FAILED)
        self.assertNotIn(web_samples.SECRET, f"{lost.status}{lost.steps}")

    def test_undelivered_draft_recovers(self):
        self._undelivered("pending", False)
        path = self.dir / "approvals.json"
        requests = json.loads(path.read_text(encoding="utf-8"))
        later = datetime.fromtimestamp(self.now - 300, timezone.utc).isoformat()
        path.write_text(json.dumps([*requests, {**requests[0], "id": "r-lost", "target": "d-lost",
                                                "created_at": later}]), encoding="utf-8")
        self.assertEqual(self._lost().status, "等批准")  # 管理员重发了卡片
        drafts = json.loads((self.dir / "drafts.json").read_text(encoding="utf-8"))
        drafts[-1].update(status="sent", decided_at=later, sent_at=later)
        (self.dir / "drafts.json").write_text(json.dumps(drafts), encoding="utf-8")
        lost = self._lost()
        self.assertEqual(lost.status, "已发出")
        self.assertEqual([at for at, _ in lost.steps], sorted(at for at, _ in lost.steps))

    def test_undelivered_proposals_count_as_failures(self):
        """提议已保存但卡片没送达；卡片重发后回到等批准。"""
        jobs_path, requests_path = self.dir / "jobs.json", self.dir / "approvals.json"
        jobs = json.loads(jobs_path.read_text(encoding="utf-8"))
        requests = json.loads(requests_path.read_text(encoding="utf-8"))
        at, later = self.now - 620, datetime.fromtimestamp(self.now - 300, timezone.utc).isoformat()
        reason = web_samples.SECRET
        for message_id, target, flag, card, status, shown in (
                ("om_c1", "c1", "write_to", "change", "failed", True), ("om_t1", "t1", "todo", "todo", "failed", True),
                ("om_e1", "e1", "meeting", "meeting", "failed", False),
                ("om_e1", "e1", "meeting", "meeting", "skipped", False),
                ("om_f1", "f1", "filing", "filing", "failed", False)):
            with self.subTest(target=target, status=status):
                job = {**jobs[0], "message_id": message_id, "draft_id": "", flag: True, "status": status,
                       "reason": reason, "asked_at": at, "started_at": at + 5, "finished_at": at + 30}
                jobs_path.write_text(json.dumps([job]), encoding="utf-8")
                requests_path.write_text(
                    json.dumps([r for r in requests if r["target"] != target]), encoding="utf-8")
                lost = self._lost()
                self.assertEqual(lost.result, R_FAILED)
                self.assertEqual(reason in lost.status, shown)
                self.assertEqual(reason in str(lost.steps), shown)
                self.assertEqual(len(self.view().failed_today()), 1)
                resent = {**requests[0], "kind": card, "target": target, "created_at": later}
                requests_path.write_text(json.dumps([resent]), encoding="utf-8")
                self.assertEqual(self._lost().result, "等批准")

    def test_activity_has_no_duplicates_and_resolves_people(self):
        found = self.view().activities(1)
        self.assertEqual(sum("d-open" in a.question or "本周值班" in a.answer for a in found), 1)
        self.assertEqual(sum("准备演示环境" in str(a.steps) for a in found), 1)
        self.assertEqual([a.who for a in found if a.status == "正在处理"], ["不在名册里的人"])

    def test_records_from_older_versions(self):
        """旧记录里没有提问人和用途，正文里有飞书的 @ 占位符。"""
        jobs = json.loads((self.dir / "jobs.json").read_text(encoding="utf-8"))
        for job in jobs:
            job.pop("asker", None)
        (self.dir / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")
        drafts = json.loads((self.dir / "drafts.json").read_text(encoding="utf-8"))
        next(d for d in drafts if d["id"] == "d-open")["question"] = "@_user_1 和 @_user_12 谁值班？"
        (self.dir / "drafts.json").write_text(json.dumps(drafts), encoding="utf-8")
        usage = self.dir / "usage.jsonl"
        lines = [json.loads(line) for line in usage.read_text(encoding="utf-8").splitlines()
                 if line.endswith("}")]  # 最后一行故意只写了一半
        for line in lines:
            line.pop("purpose", None)
        usage.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        view = self.view()
        found = view.activities(1)
        self.assertEqual([a.who for a in found if a.status == "正在处理"], ["没有记录提问人"])
        self.assertIn("@某人 和 @某人 谁值班？", [a.question for a in found])
        groups = dict(view.usage_rows("group", 7))
        self.assertIn("私聊提问", groups)
        self.assertNotIn("oc-p2p", groups)

    def test_usage_matches_command(self):
        view = self.view()
        usage = UsageLog.from_env(self.dir / "usage.jsonl")
        usage._clock = lambda: self.now
        self.assertEqual(view.limits(), usage.used())
        self.assertEqual(sum(total["calls"] for _, total in view.usage_rows("group", 1)), usage.today()["calls"])
        self.assertEqual({name for name, _ in view.usage_rows("group", 1)},
                         {"项目周会群", "产品讨论群", "私聊提问", "审批预审", "邮件"})

    def test_bad_limit_setting_is_reported(self):
        view = self.view(COWORKER_MODEL_DAILY_LIMIT="many")
        self.assertIn("COWORKER_MODEL_DAILY_LIMIT", view.usage_error)
        self.assertNotIn("many", view.usage_error)
        PAGES["/"][1](view, {})

    def test_pages_render_without_records_and_with_zero_limit(self):
        for path in self.dir.iterdir():
            if path.name not in ("coworker.json", "people.json", "audit.jsonl"):
                path.unlink()
        view = self.view(COWORKER_MODEL_DAILY_LIMIT="0")
        for _, page in PAGES.values():
            page(view, {})
        self.assertIn("还没有活动记录", PAGES["/"][1](view, {}))

    def test_bad_filters_are_ignored(self):
        view = self.view()
        everything = PAGES["/activity"][1](view, {})
        self.assertEqual(PAGES["/activity"][1](view, {"days": "x", "kind": "<b>", "group": "g-other"}), everything)
        self.assertIn("有 1 条活动", PAGES["/activity"][1](view, {"days": "1", "kind": "审批预审"}))


if __name__ == "__main__":
    unittest.main()
