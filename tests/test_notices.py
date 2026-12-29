"""开通功能的群通知：批准后才发、每项只发一次、权限没开好先等着。飞书为本地模拟。"""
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

from open_ai_coworker import feishu, notices as module  # noqa: E402
from open_ai_coworker.abilities import FILES, MEETINGS, READ_DOCS, TASKS  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from open_ai_coworker.documents import Document  # noqa: E402
from open_ai_coworker.feishu import FeishuAdapter, FeishuError  # noqa: E402
from open_ai_coworker.notices import DIRECT_REPLY, Announcer, granted, needed_scopes, notice_text  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, DRAFT, Onboarding  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from test_approvals import FeishuCase  # noqa: E402
from test_governance import TempDirCase  # noqa: E402

URL = "https://example.feishu.cn/"  # 路径另拼，免得脱敏检查当成内部链接
TASK_SCOPES = {"task:task:writeonly", "task:task:read", "im:chat:readonly"}


def profile(**kwargs):
    groups = ["g1", "g2", "g-out"]
    return CoworkerProfile("小同", "产品部", "王经理", **{
        "scopes": ["read:group", "draft:reply"], "group_allowlist": groups, "model_groups": groups,
        "external_groups": ["g-out"], "model_host": "h", "model_name": "m", **kwargs})


class FakeAdapter:
    def __init__(self):
        self.sent, self.scopes, self.error, self.asked = [], set(), None, 0

    def granted_scopes(self):
        self.asked += 1
        if isinstance(self.scopes, Exception):
            raise self.scopes
        return self.scopes

    def send_text(self, chat_id, content, dedup_key=""):
        self.sent.append((chat_id, content, dedup_key))
        if self.error:
            raise self.error


class AnnouncerCase(TempDirCase):
    def setUp(self):
        super().setUp()
        self.now = 1_000_000.0
        self.adapter, self.alerts, self.alert_works = FakeAdapter(), [], True
        self.start()
        self.activate()
        self.step()

    def start(self, groups=()):
        """相当于重启服务。"""
        self.store = Store(str(self.dir))
        self.store.notices._clock = lambda: self.now
        self.worker = Announcer(self.store.notices, self.store.coworker, self.adapter, lambda: True,
                                self.alert, groups, clock=lambda: self.now)

    def alert(self, text):
        self.alerts.append(text)
        return self.alert_works

    def activate(self, status=ACTIVE, **kwargs):
        self.store.coworker.save(Onboarding(profile(**kwargs), status=status))

    def step(self, after=0):
        self.now += after
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.worker.step()

    def groups(self):
        return [group for group, _, _ in self.adapter.sent]


class AnnouncerTest(AnnouncerCase):
    def test_sent_once_only_to_the_changed_group(self):
        self.activate(file_groups=["g1"], auto_reply_groups=["g1"])
        self.step()
        self.assertEqual(self.groups(), ["g1"])
        text = self.adapter.sent[0][1]
        self.assertIn(FILES, text)
        self.assertIn(DIRECT_REPLY, text)
        for other in ("g1", "g2", TASKS):
            self.assertNotIn(other, text)
        self.step(3600)
        self.start()
        self.step()
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(self.adapter.asked, 0)  # 这些功能不用另开权限，不必查
        self.assertEqual(self.store.audit.tail(1)[0]["action"], "notice.send")

    def test_first_run_is_silent(self):
        (self.dir / "notices.json").unlink()
        self.activate(file_groups=["g1", "g2"])
        self.step()
        self.assertEqual(self.adapter.sent, [])
        self.activate(file_groups=["g1", "g2"], auto_reply_groups=["g2"])
        self.step()
        self.assertEqual(self.groups(), ["g2"])

    def test_nothing_before_approval(self):
        for status in (DRAFT, "pending_supervisor", "pending_department", "suspended"):
            self.activate(status, file_groups=["g1"])
            self.step()
        self.assertEqual(self.adapter.sent, [])

    def test_waits_for_feishu_permissions(self):
        self.activate(file_groups=["g1"], task_groups=["g1"])
        self.step()
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertNotIn(TASKS, self.adapter.sent[0][1])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("task:task:writeonly", self.alerts[0])
        self.start()  # 重启后接着等，不重复提醒
        self.adapter.scopes = TASK_SCOPES - {"task:task:read"}  # 只开了一部分
        self.step(601)
        self.assertEqual((len(self.adapter.sent), len(self.alerts)), (1, 1))
        self.adapter.scopes = TASK_SCOPES
        self.step(30)
        self.assertEqual(len(self.adapter.sent), 1)  # 每 10 分钟才查一次
        self.step(601)
        self.assertEqual(len(self.adapter.sent), 2)
        self.assertIn(TASKS, self.adapter.sent[1][1])
        self.assertNotIn(FILES, self.adapter.sent[1][1])
        self.assertEqual(self.store.notices.pending(), [])

    def test_unknown_permissions_count_as_missing(self):
        self.adapter.scopes = FeishuError("查询失败")
        self.activate(task_groups=["g1"])
        self.step()
        self.assertEqual(self.adapter.sent, [])
        self.assertIn("查不到", self.alerts[0])
        self.store.notices.release(self.store.notices.pending()[0]["id"], "admin")
        self.step()
        self.assertEqual(self.groups(), ["g1"])

    def test_fresh_check_for_new_grants(self):
        self.activate(task_groups=["g1"])
        self.step()
        self.adapter.scopes = TASK_SCOPES
        self.activate(task_groups=["g1", "g2"])
        self.step(10)
        self.assertEqual(sorted(self.groups()), ["g1", "g2"])
        self.assertEqual(len(self.alerts), 1)

    def test_revoked_while_waiting(self):
        self.activate(task_groups=["g1"])
        self.step()
        self.activate()
        self.adapter.scopes = TASK_SCOPES
        self.step(601)
        self.assertEqual((self.adapter.sent, self.store.notices.pending()), ([], []))
        self.activate(task_groups=["g1"])  # 收回后重新开通，算新开通
        self.step(601)
        self.assertEqual(self.groups(), ["g1"])

    def test_retries_share_one_key_then_give_up(self):
        self.adapter.error = OSError("断网")
        self.activate(file_groups=["g1"])
        self.step()
        self.step(10)
        self.assertEqual(len(self.adapter.sent), 1)
        self.start()  # 发到一半重启
        for _ in range(3):
            self.step(301)
        self.assertEqual(len(self.adapter.sent), 4)
        self.assertEqual(len({key for _, _, key in self.adapter.sent}), 1)
        self.assertLessEqual(len(self.adapter.sent[0][2]), 50)
        self.adapter.error = None
        self.step(3600)  # 平台不再去重，不能再发
        self.assertEqual(len(self.adapter.sent), 4)
        self.assertIn("没能确认发出", self.alerts[0])
        self.assertEqual(self.store.notices.pending(), [])

    def test_undelivered_alerts_are_repeated(self):
        self.alert_works = False
        self.activate(task_groups=["g1"])
        self.step()
        self.step(10)
        self.assertEqual((len(self.alerts), self.adapter.asked), (1, 1))
        self.alert_works = True
        self.step(301)
        self.step(301)
        self.assertEqual(len(self.alerts), 2)

    def test_give_up_alert_is_repeated_without_sending(self):
        self.adapter.error, self.alert_works = OSError("断网"), False
        self.activate(file_groups=["g1"])
        self.step()
        self.step(3600)
        self.step(10)
        self.assertEqual((len(self.adapter.sent), len(self.alerts)), (1, 1))
        self.alert_works = True
        self.step(301)
        self.step(301)
        self.assertEqual((len(self.adapter.sent), len(self.alerts)), (1, 2))
        self.assertEqual(self.store.notices.pending(), [])

    def test_new_grant_during_retry_is_not_lost(self):
        self.adapter.error = OSError("断网")
        self.activate(file_groups=["g1"])
        self.step()
        self.adapter.error = None
        self.activate(file_groups=["g1"], auto_reply_groups=["g1"])
        self.step(301)
        self.assertEqual(len({key for _, _, key in self.adapter.sent}), 2)
        self.assertEqual([DIRECT_REPLY in text for _, text, _ in self.adapter.sent], [False, False, True])

    def test_only_selected_groups(self):
        self.start(groups=["g2"])
        self.activate(file_groups=["g1", "g2"])
        self.step()
        self.assertEqual(self.groups(), ["g2"])

    def test_new_document(self):
        self.adapter.scopes = {"docx:document:readonly"}
        first = Document.create("产品手册", URL + "docx/abc", ["g1"])
        secret = Document.create("薪酬表", URL + "docx/def", ["g1"], askers=["李小明"])
        self.activate(documents=[first])
        self.step()
        self.activate(documents=[first, secret])  # 限定了谁能问的，不能让群里知道有
        self.step()
        self.assertEqual(len(self.adapter.sent), 1)
        self.activate(documents=[first, secret, Document.create("发版记录", URL + "docx/ghi", ["g1"])])
        self.step()
        self.assertIn("（新增「发版记录」）", self.adapter.sent[1][1])
        self.assertNotIn("薪酬表", "".join(text for _, text, _ in self.adapter.sent) + str(self.alerts))


class RuleTest(unittest.TestCase):
    def test_document_scopes_follow_the_kind(self):
        docs = [Document.create("文档", URL + "docx/a", ["g1"], ["g1"]),
                Document.create("表", URL + "base/b?table=tbl1", ["g1"], ["g1"]),
                Document.create("库里的表", URL + "wiki/c?table=tbl2", ["g1"])]
        need = lambda feature, name: needed_scopes(profile(documents=docs), "g1", feature, [name])  # noqa: E731
        self.assertEqual(need(READ_DOCS, "文档"), {"docx:document:readonly"})
        self.assertEqual(need(READ_DOCS, "表"), {"base:field:read", "base:record:retrieve"})
        self.assertEqual(need(READ_DOCS, "库里的表"), {"base:field:read", "base:record:retrieve", "wiki:node:read"})
        self.assertEqual(need(module.WRITE_DOCS, "文档"), {"docx:document:readonly", "docx:document:write_only"})
        self.assertEqual(need(module.WRITE_DOCS, "表"), {  # 写之前要先读
            "base:field:read", "base:record:retrieve", "base:record:create", "base:record:update", "base:record:read"})

    def test_scopes_are_the_documented_ones(self):
        """要查的权限，文档里都写了要开；否则会一直等。"""
        text = (Path(__file__).resolve().parents[1] / "docs" / "FEISHU.md").read_text(encoding="utf-8")
        docs = [Document.create("文档", URL + "wiki/a", ["g1"], ["g1"]),
                Document.create("表", URL + "base/b?table=tbl1", ["g1"], ["g1"])]
        for feature in module.FEATURES:
            for scope in needed_scopes(profile(documents=docs), "g1", feature, ["文档", "表"]):
                self.assertIn(f"`{scope}`", text)

    def test_external_group_text(self):
        p = profile(meeting_groups=["g-out"])
        self.assertEqual(list(granted(p, "g-out")), [MEETINGS])
        self.assertIn("只有本公司的同事", notice_text(p, "g-out", {MEETINGS: []}, True))

    def test_no_mentions(self):
        p = profile(documents=[Document.create('<at user_id="all">', URL + "docx/a", ["g1"])])
        self.assertNotIn("<at", notice_text(p, "g1", granted(p, "g1"), True))

    def test_granted_scopes(self):
        def answer(data):
            return FeishuAdapter("a", "b", "", transport=lambda method, url, *_: (
                {"code": 0, "tenant_access_token": "t", "expire": 7200} if "token" in url
                else {"code": 0, "data": data})).granted_scopes()
        self.assertEqual(answer({"scopes": [
            {"scope_name": "a", "grant_status": 1, "scope_type": "tenant"}, {"scope_name": "b", "grant_status": 2},
            {"scope_name": "c", "grant_status": 1, "scope_type": "user"}, {"scope_name": "d", "grant_status": 1}]}),
            {"a", "d"})
        with self.assertRaises(FeishuError):
            answer({})


class CardTest(FeishuCase):
    """真实启动服务：交接、两张卡片、批准后自动发。"""

    def setUp(self):
        super().setUp()
        self.bind("部门负责人", "ou_dept")
        self.init("--force", "--department-approver", "部门负责人", "--model-host", "127.0.0.1",
                  "--model-name", "m", "--model-groups", "g1", active=False)
        self.assertEqual(self.run_cli("auth", "set", "feishu")[0], 0)
        self.assertEqual(self.run_cli("onboard", "submit", "--actor", "admin")[0], 0)
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if url.endswith("/bot/v3/info"):
                return {"code": 0, "bot": {"open_id": "ou_bot"}}
            if method == "GET":
                return {"code": 0, "data": {"scopes": []}}
            return inner(method, url, headers, body)

        for patcher in (mock.patch.object(feishu, "urllib_transport", transport),
                        mock.patch.object(module, "TICK_SECONDS", 0.05),
                        mock.patch.dict("os.environ", {"COWORKER_MODEL_BASE_URL": "http://127.0.0.1:9"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            return self.cli(*args), out.getvalue()

    def wait_for(self, condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(condition())

    def approve(self, post):
        """点两张卡片，返回卡片上的字。"""
        cards = []
        for open_id in ("ou_wang", "ou_dept"):
            self.wait_for(lambda: self.sent)
            cards.append(json.dumps(self.sent[-1][3], ensure_ascii=False))
            value, _ = self.pop_card(open_id)
            post("", payload=self.click(value, open_id=open_id))
        self.assertTrue(self.store.load_onboarding().is_active)
        return cards

    def test_card_names_the_notice_and_approval_sends_it(self):
        with self.running_server("--auto-draft") as post:
            for card in self.approve(post):
                self.assertNotIn("自动通知新开通", card)  # 首次入职没有可比的
            self.wait_for((self.dir / "notices.json").exists)
            code, out = self.run_cli("handover", "--file-groups", "g1")
            self.assertEqual(code, 0, out)
            self.assertIn(f"g1：{FILES}", out)
            for card in self.approve(post):
                self.assertIn("自动通知新开通", card)
                self.assertIn(f"g1：{FILES}", card)
            self.wait_for(lambda: self.sent)
            time.sleep(0.3)
        self.assertEqual([(kind, to) for kind, to, _, _ in self.sent], [("chat_id", "g1")])
        self.assertIn(FILES, self.sent[0][3]["text"])

    def test_rejected_or_revoked_sends_nothing(self):
        with self.running_server("--auto-draft") as post:
            self.approve(post)
            self.wait_for((self.dir / "notices.json").exists)
            self.run_cli("handover", "--file-groups", "g1")
            _, reject = self.pop_card()
            post("", payload=self.click(reject))
            code, out = self.run_cli("handover", "--file-groups", "")
            self.assertEqual(code, 0, out)
            self.assertNotIn("自动在群里通知", out)
            self.approve(post)
            time.sleep(0.3)
        self.assertEqual(self.sent, [])

    def test_rebuilt_profile(self):
        with self.running_server("--auto-draft") as post:
            self.approve(post)
        code, out = self.run_cli(
            "init", "--force", "--name", "小同", "--department", "产品部", "--supervisor", "王经理",
            "--department-approver", "部门负责人", "--groups", "g1,g2", "--model-host", "127.0.0.1",
            "--model-name", "m", "--model-groups", "g1", "--file-groups", "g1")
        self.assertEqual(code, 0, out)
        self.assertIn(f"g1（{FILES}）", out)

    def test_commands(self):
        with self.running_server() as post:  # 没开自动起草，不发
            self.approve(post)
        code, out = self.run_cli("notice", "queue", "g1")
        self.assertEqual(code, 1)
        self.assertIn("没有可以通知的功能", out)
        self.store.coworker.save(Onboarding(
            CoworkerProfile.from_dict({**self.store.load_onboarding().profile.to_dict(),
                                       "file_groups": ["g1"], "task_groups": ["g1"]}), status=ACTIVE))
        (self.dir / "notices.json").unlink(missing_ok=True)  # 升级前就开通了的，用 queue 补发
        self.assertEqual(self.run_cli("notice", "queue", "g9")[0], 1)
        self.assertEqual(self.run_cli("notice", "queue", "g1", "--feature", TASKS)[0], 0)
        self.assertEqual(self.run_cli("notice", "queue", "g1")[0], 1)  # 已有同样的在等
        entry, = self.store.notices.pending()
        self.assertEqual(entry["items"], {TASKS: []})
        self.assertEqual(self.run_cli("notice", "release", entry["id"])[0], 0)
        self.assertIn("不再查权限", self.run_cli("notice", "list")[1])
        self.assertEqual(self.run_cli("notice", "drop", entry["id"])[0], 0)
        self.assertEqual(self.run_cli("notice", "drop", entry["id"])[0], 1)
        self.assertIn("没有等着发", self.run_cli("notice", "list")[1])


if __name__ == "__main__":
    unittest.main()
