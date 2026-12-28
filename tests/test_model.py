"""模型客户端单测：用本地假服务，不调真实接口。"""
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker import FeishuError, ModelClient, ModelConfigError, ModelError  # noqa: E402
from open_ai_coworker.feishu import urllib_transport  # noqa: E402

KEY = "fake-key"
MESSAGES = [{"role": "user", "content": "机密问题"}]


def reply(content="好的", finish="stop", **extra):
    choice = {"message": {"role": "assistant", "content": content}, "finish_reason": finish}
    return 200, {}, {"choices": [choice], **extra}


class FakeServerCase(unittest.TestCase):
    def serve(self, *responses):
        """依次返回 (状态, 响应头, 响应体)；只剩一个时重复返回。"""
        queue, calls = list(responses), []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                calls.append((self.path, dict(self.headers), body))
                status, headers, payload = queue.pop(0) if len(queue) > 1 else queue[0]
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/v1", calls


class ModelClientTest(FakeServerCase):
    def client(self, url, **kwargs):
        self.waits = []
        return ModelClient(url, "m", api_key=KEY, sleep=self.waits.append, **kwargs)

    def refused(self, *responses, **kwargs):
        url, calls = self.serve(*responses)
        with self.assertRaises(ModelError) as ctx:
            self.client(url, **kwargs).complete(MESSAGES)
        self.assertNotIn(KEY, str(ctx.exception))
        self.assertNotIn("机密", str(ctx.exception))
        return str(ctx.exception), calls

    def test_request_and_usage(self):
        url, calls = self.serve(reply(usage={"prompt_tokens": 12, "completion_tokens": 3}))
        result = self.client(url + "/", options={"max_tokens": 500}).complete(MESSAGES)
        self.assertEqual((result.text, result.input_tokens, result.output_tokens), ("好的", 12, 3))
        path, headers, body = calls[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(json.loads(body), {"model": "m", "messages": MESSAGES, "max_tokens": 500})

    def test_missing_usage_is_unknown(self):
        url, _ = self.serve(reply(usage={"prompt_tokens": "12"}))
        result = self.client(url).complete(MESSAGES)
        self.assertEqual((result.input_tokens, result.output_tokens), (None, None))

    def test_redirect_refused_and_key_not_forwarded(self):
        target, target_calls = self.serve(reply())
        for status in (301, 302, 303, 307, 308):
            message, _ = self.refused((status, {"Location": target}, {}))
            self.assertIn("重定向", message)
        self.assertEqual(target_calls, [])

    def test_feishu_transport_refuses_redirect(self):
        target, target_calls = self.serve(reply())
        url, _ = self.serve((302, {"Location": target}, {}))
        with mock.patch.dict("os.environ", {"no_proxy": "127.0.0.1"}):
            with self.assertRaises(FeishuError):
                urllib_transport("POST", url, {"Authorization": "Bearer t-fake"}, {})
        self.assertEqual(target_calls, [])

    def test_loopback_ignores_proxy(self):
        proxy, proxy_calls = self.serve(reply())
        url, _ = self.serve(reply())
        with mock.patch.dict("os.environ", {"http_proxy": proxy, "no_proxy": ""}):
            self.assertEqual(self.client(url).complete(MESSAGES).text, "好的")
        self.assertEqual(proxy_calls, [])

    def test_retries_temporary_errors(self):
        url, calls = self.serve((429, {"Retry-After": "7"}, {}), (503, {}, {}), reply())
        self.assertEqual(self.client(url).complete(MESSAGES).text, "好的")
        self.assertEqual((len(calls), self.waits), (3, [7, 2]))

    def test_gives_up_after_two_retries(self):
        _, calls = self.refused((500, {"Retry-After": "99999"}, {}))
        self.assertEqual((len(calls), self.waits), (3, [30, 30]))

    def test_client_error_not_retried_and_body_not_leaked(self):
        body = {"error": {"code": "invalid_api_key", "message": f"bad {KEY} 机密问题"}}
        message, calls = self.refused((401, {}, body))
        self.assertIn("401", message)
        self.assertIn("invalid_api_key", message)
        self.assertEqual(len(calls), 1)
        self.refused((400, {}, {"error": {"code": KEY}}))
        self.refused((400, {}, b"not json"))

    def test_network_error_retried(self):
        client = self.client("http://127.0.0.1:1/v1")
        with self.assertRaises(ModelError):
            client.complete(MESSAGES)
        self.assertEqual(self.waits, [1, 2])

    def test_slow_response_hits_total_timeout(self):
        class Drip:
            def read1(self, size):
                return b" "

        with self.assertRaises(TimeoutError):
            ModelClient._read(Drip(), deadline=0)

    def slow_failure(self, prefix):
        """服务端先发 prefix，再每 10 毫秒发一个字节；返回 (报错, 耗时)。"""
        stop = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                try:
                    self.wfile.write(prefix)
                    for _ in range(300):  # 间隔远短于超时，总计约 3 秒
                        if stop.wait(0.01):
                            break
                        self.wfile.write(b"x")
                except OSError:
                    pass  # 客户端已放弃

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(stop.set)
        started = time.monotonic()
        with self.assertRaises(ModelError) as ctx:
            self.client(f"http://127.0.0.1:{server.server_port}", timeout=0.2).complete(MESSAGES)
        return str(ctx.exception), time.monotonic() - started

    def test_total_timeout_covers_every_phase(self):
        for phase, prefix, expected in (
            ("状态行", b"", "等了 0.2 秒"),
            ("响应头", b"HTTP/1.0 200 OK\r\nX-Slow: ", "等了 0.2 秒"),
            ("正文", b"HTTP/1.0 200 OK\r\n\r\n", "等了 0.2 秒"),
            ("错误正文", b"HTTP/1.0 400 Bad\r\n\r\n", "HTTP 400"),
        ):
            with self.subTest(phase=phase):
                message, elapsed = self.slow_failure(prefix)
                self.assertIn(expected, message)
                self.assertLess(elapsed, 1.5)
                self.assertEqual(self.waits, [])  # 超时不重试：多半还是超时，还可能重复计费

    def test_connect_timeout_not_retried(self):
        client = self.client("http://127.0.0.1:1/v1")
        with mock.patch.object(client._opener, "open", side_effect=URLError(TimeoutError())) as opened:
            with self.assertRaisesRegex(ModelError, "超时"):
                client.complete(MESSAGES)
        self.assertEqual((opened.call_count, self.waits), (1, []))

    def test_wait_is_longer_when_nobody_is_waiting(self):
        env = {"COWORKER_MODEL_BASE_URL": "https://model.example.com/v1"}
        both = {**env, "COWORKER_MODEL_TIMEOUT": "90", "COWORKER_MODEL_BACKGROUND_TIMEOUT": "600"}
        for values, expected in ((env, (120, 300)), (both, (90, 600))):
            self.assertEqual(tuple(
                ModelClient.from_env("m", values, background=background)._timeout
                for background in (False, True)), expected)
        for name in ("COWORKER_MODEL_TIMEOUT", "COWORKER_MODEL_BACKGROUND_TIMEOUT"):
            for value in ("0", "901", "-1", "1.5", "一分钟"):
                with self.subTest(name=name, value=value), self.assertRaisesRegex(ModelConfigError, name):
                    ModelClient.from_env("m", {**env, name: value})

    def test_unusable_output_rejected(self):
        for response in (
            reply(""), reply("  "), reply(None), reply("半截", "length"),
            reply("x", "content_filter"), reply(None, "tool_calls"), reply("长" * 2001),
            reply("\ud800"), reply('<at user_id="all"></at>'),
            (200, {}, {"choices": []}), (200, {}, []), (200, {}, b"not json"),
        ):
            with self.subTest(response=str(response)[:80]):
                self.refused(response)

    def test_mentions_removed_from_output(self):
        url, _ = self.serve(reply('<at user_id="all">所有人</at> 开会'))
        self.assertEqual(self.client(url).complete(MESSAGES).text, "所有人 开会")

    def test_address_rules(self):
        for url in ("http://model.example.com/v1", "ftp://x", "model.example.com", "",
                    "https://u:p@model.example.com", "https://model.example.com/?k=1",
                    "https://model.example.com:bad", "http://127.0.0.1.example.com"):
            with self.subTest(url=url), self.assertRaises(ModelConfigError):
                ModelClient(url, "m")
        self.assertEqual(ModelClient("https://Model.example.com/v1", "m").host, "model.example.com")
        ModelClient("http://[::1]:8000/v1", "m")

    def test_configuration(self):
        for key in ("a\nb", "a b", "钥匙"):
            with self.assertRaises(ModelConfigError) as ctx:
                ModelClient("https://model.example.com", "m", api_key=key)
            self.assertNotIn(key, str(ctx.exception))
        for option in ("tools", "messages", "stream", "web_search_options"):
            with self.assertRaises(ModelConfigError):
                ModelClient("https://model.example.com", "m", options={option: 1})
        with self.assertRaises(ModelConfigError):
            ModelClient("https://model.example.com", " ")
        with self.assertRaises(ModelConfigError):
            ModelClient.from_env("m", env={})
        env = {"COWORKER_MODEL_BASE_URL": "https://model.example.com/v1"}
        for options in ("[]", "{", '{"tools": []}'):
            with self.assertRaises(ModelConfigError):
                ModelClient.from_env("m", env={**env, "COWORKER_MODEL_OPTIONS": options})
        self.assertEqual(ModelClient.from_env("m", env=env).host, "model.example.com")


if __name__ == "__main__":
    unittest.main()
