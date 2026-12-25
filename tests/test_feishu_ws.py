"""飞书长连接单测：真实 SDK 连接本机的模拟飞书服务端。

模拟服务端按 SDK 1.10.0 的帧格式编写，没有连过真实飞书。
没有安装可选依赖（requirements-ws.txt）时，需要 SDK 的测试跳过。
"""
import base64
import contextlib
import functools
import io
import json
import os
import queue
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_approvals import FeishuCase  # noqa: E402

from open_ai_coworker import cli, feishu_ws  # noqa: E402
from open_ai_coworker.feishu import FeishuAdapter, FeishuVerificationError  # noqa: E402

ENV = {"FEISHU_APP_ID": "cli_fake", "FEISHU_APP_SECRET": "fake",
       "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

try:
    HAS_SDK = version("lark-oapi") == feishu_ws.SDK_VERSION
except PackageNotFoundError:
    HAS_SDK = False


def wait_for(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("等待超时")
        time.sleep(0.02)


def message(text="hi", message_id="om_1", app_id="cli_fake"):
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1", "app_id": app_id},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_1"}},
            "message": {"chat_id": "g1", "message_id": message_id, "chat_type": "group",
                        "message_type": "text", "content": json.dumps({"text": text})},
        },
    }


class FakeFeishu:
    """发放连接地址的 HTTP 服务，加上推送事件的 WebSocket 服务。"""

    def __init__(self, code=0):
        from websockets.sync.server import serve

        self.connections, self.answers = [], queue.Queue()
        self.ws = serve(self._session, "127.0.0.1", 0)
        port = self.ws.socket.getsockname()[1]
        body = json.dumps({"code": code, "msg": "fake", "data": {
            "URL": f"ws://127.0.0.1:{port}/?device_id=1&service_id=1&access_key=KEY-IN-URL",
            "ClientConfig": {"ReconnectCount": -1, "ReconnectInterval": 1,
                             "ReconnectNonce": 0, "PingInterval": 120},
        }}).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.domain = f"http://127.0.0.1:{self.http.server_address[1]}"
        for server in (self.ws, self.http):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def _session(self, connection):
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame

        self.connections.append(connection)
        for raw in connection:
            frame = Frame()
            frame.ParseFromString(raw)
            if frame.method == 1:  # 0 是心跳
                self.answers.put(json.loads(frame.payload))

    def push(self, payload):
        """推送一个事件，返回（状态码, 响应内容）。"""
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame

        frame = Frame(service=1, method=1, SeqID=1, LogID=1, payload=json.dumps(payload).encode())
        for key, value in {"type": "event", "message_id": "m", "trace_id": "t",
                           "sum": "1", "seq": "0"}.items():
            header = frame.headers.add()
            header.key, header.value = key, value
        self.connections[-1].send(frame.SerializeToString())
        answer = self.answers.get(timeout=10)
        data = answer.get("data")
        return answer["code"], json.loads(base64.b64decode(data)) if data else None

    def close(self):
        self.ws.shutdown()
        self.http.shutdown()
        self.http.server_close()


class LongConnectionAdapterTest(unittest.TestCase):
    def test_app_id_replaces_token(self):
        adapter = FeishuAdapter.from_env(ENV, long_connection=True)
        self.assertEqual(adapter.parse_event(message()).text, "hi")
        for bad in (message(app_id="cli_other"), {"type": "url_verification", "token": "x"},
                    {"header": ["x"]}):
            with self.assertRaises(FeishuVerificationError):
                adapter.parse_event(bad)

    def test_webhook_still_needs_token(self):
        with self.assertRaises(FeishuVerificationError):
            FeishuAdapter.from_env(ENV).parse_event(message())

    def test_missing_or_wrong_sdk_reported(self):
        for patch in ({"side_effect": PackageNotFoundError()}, {"return_value": "0.0.1"}):
            with mock.patch("importlib.metadata.version", **patch):
                with self.assertRaises(feishu_ws.LongConnectionError):
                    feishu_ws.LongConnection("cli_fake", "fake", lambda payload: None)


@unittest.skipUnless(HAS_SDK, "未安装可选依赖 requirements-ws.txt")
class ServeWsTest(FeishuCase):
    def setUp(self):
        super().setUp()
        self.feishu = FakeFeishu()
        self.addCleanup(self.feishu.close)
        self.out = io.StringIO()

    @contextlib.contextmanager
    def running(self, *extra):
        servers, codes = [], []

        def connect(*args):
            servers.append(feishu_ws.LongConnection(
                *args, domain=self.feishu.domain, poll=0.02))
            return servers[0]

        with mock.patch.dict(os.environ, ENV), mock.patch.object(cli, "LongConnection", connect), \
                contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out):
            thread = threading.Thread(
                target=lambda: codes.append(self.cli("feishu", "serve-ws", *extra)))
            thread.start()
            try:
                wait_for(lambda: servers and servers[0].connected and self.feishu.connections)
                yield
            finally:
                servers[0].stop()
                thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(codes, [0])

    def inbox(self):
        path = self.dir / "inbox.jsonl"
        return [json.loads(line)["text"] for line in path.read_text(encoding="utf-8").splitlines()
                ] if path.exists() else []

    def test_message_stored_and_nothing_sensitive_printed(self):
        with self.running():
            self.assertEqual(self.feishu.push(message("虚构正文")), (200, None))
            self.assertEqual(self.feishu.push(message("虚构正文")), (200, None))  # 重复推送
            code, _ = self.feishu.push(message("别的应用", "om_2", app_id="cli_other"))
            self.assertEqual(code, 500)
        self.assertEqual(self.inbox(), ["虚构正文"])
        for secret in ("虚构正文", "KEY-IN-URL"):
            self.assertNotIn(secret, self.out.getvalue())

    def test_card_approval_sends_draft_once(self):
        draft_id = self.draft()
        self.assertEqual(self.cli("feishu", "request-approval", draft_id), 0)
        approve, _ = self.pop_card()
        with self.running():
            _, body = self.feishu.push(self.click(approve, open_id="ou_li"))
            self.assertEqual(body["toast"]["type"], "warning")
            code, body = self.feishu.push(self.click(approve))
            self.assertEqual((code, body["toast"]["type"]), (200, "success"))
            self.assertEqual(body["card"]["type"], "raw")
            self.feishu.push(self.click(approve))
        # 停止时等后台发送完成，所以这里不用再等
        self.assertEqual(self.sent, [("chat_id", "g1", "text", {"text": "收到，明天给结论"})])
        self.assertEqual(self.status(draft_id), "sent")

    def test_reconnects_after_drop(self):
        with self.running():
            self.feishu.push(message("断线前", "om_1"))
            self.feishu.connections[0].close()
            wait_for(lambda: len(self.feishu.connections) == 2)
            self.feishu.push(message("重连后", "om_2"))
        self.assertEqual(self.inbox(), ["断线前", "重连后"])


@unittest.skipUnless(HAS_SDK, "未安装可选依赖 requirements-ws.txt")
class GiveUpTest(unittest.TestCase):
    def run_against(self, domain, **options):
        with mock.patch.dict(os.environ, ENV), contextlib.redirect_stdout(io.StringIO()):
            server = feishu_ws.LongConnection(
                "cli_fake", "fake", lambda payload: None, domain=domain, poll=0.02, **options)
            with self.assertRaises(feishu_ws.LongConnectionError) as caught:
                server.run()
        return str(caught.exception)

    def test_rejected_credentials_exit_at_once(self):
        fake = FakeFeishu(code=1000040344)
        self.addCleanup(fake.close)
        self.assertIn("连接飞书失败", self.run_against(fake.domain))

    def test_unreachable_gives_up(self):
        self.assertIn("没有连上飞书", self.run_against("http://127.0.0.1:1", max_offline=0.5))


if __name__ == "__main__":
    unittest.main()
