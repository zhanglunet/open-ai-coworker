"""治理闸门回归：发送授权、禁止自批、并发写、消息去重、敏感群记忆隔离。"""
import contextlib
import json
import multiprocessing
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker import (  # noqa: E402
    CoworkerProfile,
    Decision,
    DraftQueue,
    Inbox,
    InboundMessage,
    MemoryStore,
    PermissionPolicy,
    feishu,
    send_draft,
)
from open_ai_coworker.cli import Store, main as cli_main  # noqa: E402

FAKE_ENV = {
    "FEISHU_APP_ID": "cli_fake",
    "FEISHU_APP_SECRET": "fake",
    "FEISHU_VERIFICATION_TOKEN": "verify-me",
}


def _add_drafts(path, worker, count):
    queue = DraftQueue(path)
    for i in range(count):
        queue.add(f"{worker}-{i}", "g1", "小同")


def _add_memories(path, worker, count):
    store = MemoryStore(path)
    for i in range(count):
        store.add("fact", f"{worker}-{i}", source="测试")


def _send(path, draft_id, log, barrier):
    class SlowAdapter:
        name = "fake"

        def send_text(self, chat_id, content, dedup_key=""):
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("sent\n")
            time.sleep(0.1)

    queue = DraftQueue(path)
    barrier.wait()
    try:
        send_draft(queue, draft_id, SlowAdapter(), lambda d: Decision(True, ""))
    except ValueError:
        pass


def _run_all(target, args_list):
    procs = [multiprocessing.Process(target=target, args=args) for args in args_list]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
    return [proc.exitcode for proc in procs]


class TempDirCase(unittest.TestCase):
    def setUp(self):
        # 服务停下后，后台线程可能还在写最后一个文件，清理时不因此算失败
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def cli(self, *args):
        return cli_main(["--data-dir", str(self.dir), *args])

    def init(self, *extra, active=True):
        self.assertEqual(self.cli(
            "init", "--name", "小同", "--department", "产品部", "--supervisor", "王经理",
            "--groups", "g1,g2,g-secret", "--sensitive-groups", "g-secret", *extra), 0)
        # 用例常先后两次建档案；当作首次入职，不发开通通知（另见 test_notices）
        (self.dir / "notices.json").unlink(missing_ok=True)
        if active:
            self.activate()

    def activate(self):
        self.assertEqual(self.cli("onboard", "submit", "--actor", "admin"), 0)
        self.assertEqual(self.cli("onboard", "approve-supervisor", "--actor", "王经理"), 0)
        self.assertEqual(self.cli("onboard", "approve-department", "--actor", "部门负责人"), 0)

    @contextlib.contextmanager
    def running_server(self, *extra):
        """启动真实 HTTP 服务，产出 post(chat_id, text, ...) 函数。"""
        servers = []
        ready = threading.Event()

        class CapturingServer(ThreadingHTTPServer):
            def __init__(self, *args):
                super().__init__(*args)
                servers.append(self)
                ready.set()

        def post(chat_id, text="hi", chat_type="group", sender="ou_1", payload=None,
                 raw=None, headers=None):
            payload = payload or {
                "header": {"event_type": "im.message.receive_v1", "token": "verify-me"},
                "event": {
                    "sender": {"sender_id": {"open_id": sender}},
                    "message": {"chat_id": chat_id, "message_id": "om_" + chat_id,
                                "chat_type": chat_type, "content": json.dumps({"text": text})},
                },
            }
            url = f"http://127.0.0.1:{servers[0].server_address[1]}/"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            data = json.dumps(payload).encode() if raw is None else raw
            request = urllib.request.Request(url, data, headers or {})
            with opener.open(request, timeout=10) as resp:
                post.body = json.loads(resp.read())
                return resp.status

        with mock.patch.dict(os.environ, FAKE_ENV), \
                mock.patch("http.server.ThreadingHTTPServer", CapturingServer):
            thread = threading.Thread(target=self.cli, args=("feishu", "serve-webhook", "--port", "0", *extra))
            thread.start()
            self.assertTrue(ready.wait(10))
            try:
                yield post
            finally:
                servers[0].shutdown()
                thread.join(10)
                servers[0].server_close()  # 等待所有请求线程结束


class SendGateTest(TempDirCase):
    def setUp(self):
        super().setUp()
        self.sent = []

        def transport(method, url, headers, body):
            if "tenant_access_token" in url:
                return {"code": 0, "tenant_access_token": "t-fake", "expire": 7200}
            self.sent.append(body["receive_id"])
            return {"code": 0, "data": {}}

        for patcher in (
            mock.patch.dict(os.environ, FAKE_ENV),
            mock.patch.object(feishu, "urllib_transport", transport),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def approved_draft(self, group="g1"):
        queue = DraftQueue(self.dir / "drafts.json")
        draft_id = queue.add("收到", group, "小同")["id"]
        self.assertEqual(self.cli("draft", "approve", draft_id, "--by", "王经理"), 0)
        return draft_id

    def test_active_and_allowlisted_sends_once(self):
        self.init()
        draft_id = self.approved_draft()
        self.assertEqual(self.cli("feishu", "send-draft", draft_id), 0)
        self.assertEqual(self.cli("feishu", "send-draft", draft_id), 1)
        self.assertEqual(self.sent, ["g1"])

    def test_not_onboarded_cannot_draft_or_send(self):
        self.init(active=False)
        self.assertEqual(self.cli("draft", "add", "--group", "g1", "--content", "x", "--by", "小同"), 1)
        self.assertEqual(self.cli("feishu", "send-draft", self.approved_draft()), 1)
        self.assertEqual(self.sent, [])

    def test_group_outside_allowlist_blocked(self):
        self.init()
        self.assertEqual(self.cli("draft", "add", "--group", "gX", "--content", "x", "--by", "小同"), 1)
        self.assertEqual(self.cli("feishu", "send-draft", self.approved_draft("gX")), 1)
        self.assertEqual(self.sent, [])

    def test_suspended_after_approval_blocked(self):
        self.init()
        draft_id = self.approved_draft()
        self.assertEqual(self.cli("onboard", "suspend", "--actor", "admin"), 0)
        self.assertEqual(self.cli("feishu", "send-draft", draft_id), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(DraftQueue(self.dir / "drafts.json").get(draft_id)["status"], "sendable")

    def test_missing_reply_scope_blocked(self):
        self.init("--scopes", "read:group")
        self.assertEqual(self.cli("feishu", "send-draft", self.approved_draft()), 1)
        self.assertEqual(self.sent, [])

    def test_self_approval_blocked(self):
        self.init()
        queue = DraftQueue(self.dir / "drafts.json")
        human = queue.add("人写的", "g1", "李小明")
        with self.assertRaises(ValueError):
            queue.approve(human["id"], " 李小明 ")
        # 起草人写成别人，AI 同事自己也不能批准
        self.assertEqual(self.cli("draft", "approve", human["id"], "--by", "小同"), 1)
        self.assertEqual(queue.get(human["id"])["status"], "pending")
        queue.reject(human["id"], "李小明")  # 撤回自己的草稿可以


class ConcurrencyTest(TempDirCase):
    def test_concurrent_writers_lose_nothing(self):
        for target, name in ((_add_drafts, "drafts.json"), (_add_memories, "memory.json")):
            path = self.dir / name
            codes = _run_all(target, [(path, w, 10) for w in range(4)])
            self.assertEqual(codes, [0] * 4)
            self.assertEqual(len(json.loads(path.read_text(encoding="utf-8"))), 40)

    def test_same_draft_sent_once_across_processes(self):
        path, log = self.dir / "drafts.json", self.dir / "sent.log"
        queue = DraftQueue(path)
        draft_id = queue.add("收到", "g1", "小同")["id"]
        queue.approve(draft_id, "王经理")
        barrier = multiprocessing.Barrier(4)
        codes = _run_all(_send, [(path, draft_id, log, barrier)] * 4)
        self.assertEqual(codes, [0] * 4)
        self.assertEqual(log.read_text(encoding="utf-8"), "sent\n")
        self.assertEqual(queue.get(draft_id)["status"], "sent")


class SharedInstanceTest(TempDirCase):
    """同一实例被多线程共用时，读操作不能冲掉写操作尚未落盘的修改。"""

    def read_before_save(self, store, read):
        original = store._save

        def save(*args):
            read()
            original(*args)

        return mock.patch.object(store, "_save", save)

    def test_draft_read_during_mark_sent(self):
        queue = DraftQueue(self.dir / "drafts.json")
        draft_id = queue.add("收到", "g1", "小同")["id"]
        queue.approve(draft_id, "王经理")
        with self.read_before_save(queue, lambda: (queue.get(draft_id), queue.list())):
            queue.mark_sent(draft_id, "王经理")
        self.assertEqual(DraftQueue(queue.path).get(draft_id)["status"], "sent")

    def test_memory_read_during_add(self):
        store = MemoryStore(self.dir / "memory.json")
        with self.read_before_save(store, store.list):
            store.add("fact", "x", "公告")
        self.assertEqual(len(MemoryStore(store.path).list()), 1)


class InboxTest(TempDirCase):
    def message(self, message_id="om_1"):
        return InboundMessage("feishu", "g1", "ou_1", "你好", message_id=message_id)

    def records(self):
        lines = (self.dir / "inbox.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.startswith("{\"received_at") and line.endswith("}")]

    def test_dedupe_including_after_restart(self):
        inbox = Inbox(self.dir / "inbox.jsonl")
        self.assertTrue(inbox.append(self.message()))
        self.assertFalse(inbox.append(self.message()))
        other = Inbox(self.dir / "inbox.jsonl")
        self.assertFalse(other.append(self.message()))
        self.assertTrue(other.append(self.message("om_2")))
        self.assertFalse(inbox.append(self.message("om_2")))  # 看得到别的进程写入
        self.assertEqual(len(self.records()), 2)

    def test_no_message_id_not_deduped(self):
        inbox = Inbox(self.dir / "inbox.jsonl")
        self.assertTrue(inbox.append(self.message("")))
        self.assertTrue(inbox.append(self.message("")))

    def test_reply_and_sender_type_saved(self):
        inbox = Inbox(self.dir / "inbox.jsonl")
        inbox.append(InboundMessage("feishu", "g1", "ou_1", "周四", message_id="om_2",
                                    sender_type="user", reply_to="om_1"))
        inbox.append(self.message("om_3"))
        self.assertEqual([(r.get("reply_to"), r.get("sender_type")) for r in self.records()],
                         [("om_1", "user"), ("", "")])

    def test_torn_tail_does_not_corrupt_next_record(self):
        (self.dir / "inbox.jsonl").write_text('{"received_at": "2026', encoding="utf-8")
        self.assertTrue(Inbox(self.dir / "inbox.jsonl").append(self.message()))
        self.assertEqual([r["message_id"] for r in self.records()], ["om_1"])


class WebhookGateTest(TempDirCase):
    def test_readable_groups_follow_profile(self):
        self.init(active=False)
        store = Store(str(self.dir))
        self.assertEqual(store.readable_groups(), [])
        self.activate()
        self.assertEqual(store.readable_groups(), ["g1", "g2", "g-secret"])
        self.assertEqual(store.readable_groups(["g1", "gX"]), ["g1"])  # 只能缩小
        self.cli("onboard", "suspend", "--actor", "admin")
        self.assertEqual(store.readable_groups(), [])

    def test_groups_option_cannot_widen_allowlist(self):
        self.init()
        with mock.patch.dict(os.environ, FAKE_ENV):
            self.assertEqual(self.cli("feishu", "serve-webhook", "--port", "0", "--groups", "gX"), 1)

    def test_http_end_to_end(self):
        self.init()
        with self.running_server() as post:
            for chat_id in ("g1", "g1", "gX"):
                self.assertEqual(post(chat_id), 200)
            self.cli("onboard", "suspend", "--actor", "admin")
            self.assertEqual(post("g2"), 200)  # 停用后立即不再接收
        lines = (self.dir / "inbox.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["chat_id"] for line in lines], ["g1"])

    def test_pairing_over_private_chat(self):
        self.init(active=False)  # 入职审批前就要能绑定审批人
        sent = []

        def transport(method, url, headers, body):
            if "tenant_access_token" in url:
                return {"code": 0, "tenant_access_token": "t-fake", "expire": 7200}
            sent.append((url.partition("?")[2], body["receive_id"], json.loads(body["content"])["text"]))
            return {"code": 0, "data": {}}

        store = Store(str(self.dir))
        person, code = store.people.invite("王经理", "admin")
        with mock.patch.object(feishu, "urllib_transport", transport), \
                self.running_server() as post:
            post("oc_group", code, sender="ou_x")  # 群里发配对码无效
            post("oc_p2p", "你好", chat_type="p2p")
            self.assertEqual(store.people.list()[0]["status"], "invited")
            post("oc_p2p", code.lower(), chat_type="p2p", sender="ou_wang")
        self.assertEqual([s[:2] for s in sent], [("receive_id_type=open_id", "ou_wang")])
        check = re.search(r"\d{6}", sent[0][2]).group()
        self.assertEqual(self.cli("people", "confirm", person["id"], "--check", check), 0)
        self.assertEqual(store.people.list()[0]["open_id"], "ou_wang")
        self.assertFalse((self.dir / "inbox.jsonl").exists())  # 私聊不落盘
        stored = "".join(p.read_text(encoding="utf-8") for p in self.dir.glob("*.json*"))
        for secret in (code, code.replace("-", ""), check):
            self.assertNotIn(secret, stored)


class MemoryIsolationTest(TempDirCase):
    def setUp(self):
        super().setUp()
        self.store = MemoryStore(self.dir / "memory.json")
        self.policy = PermissionPolicy(CoworkerProfile(
            name="小同", department="产品部", supervisor="王经理",
            group_allowlist=["g1", "g2", "g-secret"], sensitive_groups=["g-secret"]))

    def usable(self, group):
        return {e["content"] for e in self.store.list_for_group(group, self.policy)}

    def test_isolation_by_source_group(self):
        self.store.add("fact", "通用", "公告")
        self.store.add("fact", "普通群", "公告", source_group="g1")
        self.store.add("fact", "机密", "公告", source_group="g-secret")
        self.assertEqual(self.usable("g1"), {"通用", "普通群"})
        self.assertEqual(self.usable("g2"), {"通用"})
        self.assertEqual(self.usable("g-secret"), {"通用", "机密"})

    def test_group_removed_from_allowlist_stays_isolated(self):
        self.store.add("fact", "机密", "公告", source_group="g-secret")
        # 敏感群须在白名单内，移出白名单必然同时丢掉敏感标记
        self.policy = PermissionPolicy(CoworkerProfile(
            name="小同", department="产品部", supervisor="王经理", group_allowlist=["g1"]))
        self.assertEqual(self.usable("g1"), set())

    def test_correction_keeps_source_group(self):
        old = self.store.add("fact", "机密", "公告", source_group="g-secret")
        with self.assertRaises(ValueError):
            self.store.add("fact", "改挂", "公告", supersedes=old["id"], source_group="g1")
        new = self.store.correct(old["id"], "机密v2", "王经理")
        self.assertEqual(new["source_group"], "g-secret")
        self.assertEqual(self.usable("g1"), set())

    def test_entries_without_field_still_load(self):
        self.store.add("fact", "旧条目", "公告")
        path = self.dir / "memory.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        del data[0]["source_group"]
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.usable("g1"), {"旧条目"})

    def test_cli_group_must_be_allowlisted(self):
        self.init()
        base = ("memory", "add", "--kind", "fact", "--content", "x", "--source", "y", "--group")
        self.assertEqual(self.cli(*base, "gX"), 1)
        self.assertEqual(self.cli(*base, "g-secret"), 0)
        self.assertEqual(self.cli("memory", "list", "--group", "g1"), 0)


if __name__ == "__main__":
    unittest.main()
