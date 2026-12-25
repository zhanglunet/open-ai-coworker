"""飞书适配器单测：mock transport，不真连飞书。

覆盖 token 缓存/提前刷新、send_text 请求形状、challenge、
verification token 校验、事件解析、白名单忽略、草稿门。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker import AuditLog, Decision, DraftQueue, FeishuAdapter, send_draft  # noqa: E402
from open_ai_coworker.cli import main as cli_main  # noqa: E402
from open_ai_coworker.feishu import (  # noqa: E402
    FeishuConfigError,
    FeishuError,
    FeishuVerificationError,
    process_webhook,
)
from open_ai_coworker.im import IMAdapter  # noqa: E402

VERIFY = "verify-me"


def allow(draft):
    return Decision(True, "测试放行")


class FakeTransport:
    """记录请求并按队列返回预置响应。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        return self.responses.pop(0)


def token_resp(expire=7200):
    return {"code": 0, "tenant_access_token": "t-fake", "expire": expire}


def make_adapter(transport, clock=None, verify=VERIFY):
    return FeishuAdapter(
        app_id="cli_fake",
        app_secret="fake",
        verification_token=verify,
        transport=transport,
        clock=clock or (lambda: 0.0),
    )


def message_payload(chat_id="oc_group1", token=VERIFY, text="你好 @_user_1"):
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1", "token": token},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_sender"}},
            "message": {
                "message_id": "om_1",
                "chat_id": chat_id,
                "chat_type": "group",
                "message_type": "text",
                "content": json.dumps({"text": text}),
                "mentions": [
                    {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "小同"}
                ],
            },
        },
    }


def post_text(rows, title=""):
    """富文本消息解析出的文字。结构按飞书「接收消息内容结构」文档。"""
    payload = message_payload()
    payload["event"]["message"].update(
        message_type="post", content=json.dumps({"title": title, "content": rows}))
    return make_adapter(FakeTransport([])).parse_event(payload).text


class RichTextTest(unittest.TestCase):
    AT = {"tag": "at", "user_id": "@_user_1", "user_name": "小同"}

    def test_lines_and_mentions(self):
        text = post_text([
            [self.AT, {"tag": "text", "text": " 记住方法："}],
            [{"tag": "text", "text": "1. 先看", "style": ["bold"]}, {"tag": "text", "text": "日志"}],
            [{"tag": "hr"}],
            [{"tag": "code_block", "language": "GO", "text": "a\nb"}],
        ], title="排查")
        self.assertEqual(text, "排查\n@_user_1 记住方法：\n1. 先看日志\na\nb")

    def test_links_like_plain_text_messages(self):
        self.assertEqual(post_text([[{"tag": "a", "text": "说明", "href": "https://example.com"}]]),
                         "[说明](https://example.com)")
        self.assertEqual(post_text([[{"tag": "a", "text": "https://example.com",
                                      "href": "https://example.com"}]]), "https://example.com")

    def test_images_marked_only_beside_text(self):
        image, video = {"tag": "img", "image_key": "k"}, {"tag": "media", "file_key": "f"}
        self.assertEqual(post_text([[{"tag": "text", "text": "看这个"}], [image], [video]]),
                         "看这个\n（图片）\n（视频）")
        self.assertEqual(post_text([[image]]), "")
        self.assertEqual(post_text([[self.AT], [image]]), "@_user_1")  # 没有写字，不算提问

    def test_malformed_content(self):
        for rows in (None, "x", [None, "x", {}], [["x", None, {"tag": "text"}]],
                     [[{"tag": "text", "text": 1}, {"tag": [], "text": None}]]):
            with self.subTest(rows=rows):
                self.assertEqual(post_text(rows), "")
        payload = message_payload()
        for content in ("[]", "{", '"x"', "null"):
            payload["event"]["message"].update(message_type="post", content=content)
            self.assertEqual(make_adapter(FakeTransport([])).parse_event(payload).text, "")


class ConfigTest(unittest.TestCase):
    def test_from_env_missing_lists_names_not_values(self):
        with self.assertRaises(FeishuConfigError) as ctx:
            FeishuAdapter.from_env({})
        self.assertIn("FEISHU_APP_ID", str(ctx.exception))
        self.assertIn("FEISHU_APP_SECRET", str(ctx.exception))

    def test_from_env_ok_and_token_required_for_webhook(self):
        env = {"FEISHU_APP_ID": "cli_fake", "FEISHU_APP_SECRET": "fake"}
        adapter = FeishuAdapter.from_env(env)
        self.assertEqual(adapter.name, "feishu")
        with self.assertRaises(FeishuConfigError):
            FeishuAdapter.from_env(env, require_verification_token=True)

    def test_adapter_satisfies_im_protocol(self):
        self.assertIsInstance(make_adapter(FakeTransport([])), IMAdapter)


class TokenAndSendTest(unittest.TestCase):
    def test_token_cached(self):
        transport = FakeTransport([token_resp()])
        adapter = make_adapter(transport)
        self.assertEqual(adapter.tenant_access_token(), "t-fake")
        self.assertEqual(adapter.tenant_access_token(), "t-fake")
        self.assertEqual(len(transport.calls), 1)

    def test_token_refreshed_before_expiry(self):
        now = [0.0]
        transport = FakeTransport([token_resp(expire=100), token_resp(expire=100)])
        adapter = make_adapter(transport, clock=lambda: now[0])
        adapter.tenant_access_token()
        now[0] = 30.0  # 距过期 70s > 提前量 60s，仍用缓存
        adapter.tenant_access_token()
        self.assertEqual(len(transport.calls), 1)
        now[0] = 50.0  # 距过期 50s < 提前量，刷新
        adapter.tenant_access_token()
        self.assertEqual(len(transport.calls), 2)

    def test_token_failure_raises(self):
        transport = FakeTransport([{"code": 999, "msg": "bad app"}])
        with self.assertRaises(FeishuError):
            make_adapter(transport).tenant_access_token()

    def test_send_text_request_shape(self):
        transport = FakeTransport(
            [token_resp(), {"code": 0, "data": {"message_id": "om_out"}}]
        )
        adapter = make_adapter(transport)
        data = adapter.send_text("oc_group1", "收到，明天给结论")
        self.assertEqual(data, {"message_id": "om_out"})
        method, url, headers, body = transport.calls[1]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/open-apis/im/v1/messages?receive_id_type=chat_id"))
        self.assertEqual(headers["Authorization"], "Bearer t-fake")
        self.assertEqual(body["receive_id"], "oc_group1")
        self.assertEqual(body["msg_type"], "text")
        self.assertEqual(json.loads(body["content"]), {"text": "收到，明天给结论"})

    def test_send_text_api_error_raises(self):
        transport = FakeTransport([token_resp(), {"code": 230002, "msg": "bot not in chat"}])
        with self.assertRaises(FeishuError):
            make_adapter(transport).send_text("oc_group1", "hi")


class EventTest(unittest.TestCase):
    def setUp(self):
        self.adapter = make_adapter(FakeTransport([]))

    def test_url_verification_challenge(self):
        status, body, message = self.adapter.handle_event(
            {"type": "url_verification", "challenge": "abc123", "token": VERIFY}
        )
        self.assertEqual((status, body, message), (200, {"challenge": "abc123"}, None))

    def test_wrong_token_rejected(self):
        with self.assertRaises(FeishuVerificationError):
            self.adapter.handle_event(message_payload(token="wrong"))

    def test_unconfigured_token_rejects_events(self):
        adapter = make_adapter(FakeTransport([]), verify=None)
        with self.assertRaises(FeishuVerificationError):
            adapter.handle_event(message_payload())

    def test_parse_message_event(self):
        message = self.adapter.parse_event(message_payload())
        self.assertEqual(message.platform, "feishu")
        self.assertEqual(message.chat_id, "oc_group1")
        self.assertEqual(message.sender_id, "ou_sender")
        self.assertEqual(message.text, "你好 @_user_1")
        self.assertEqual(message.message_id, "om_1")
        self.assertEqual(message.mentions, ("ou_bot",))

    def test_other_event_type_ignored(self):
        payload = message_payload()
        payload["header"]["event_type"] = "im.chat.member.bot.added_v1"
        self.assertIsNone(self.adapter.parse_event(payload))

    def test_webhook_allowlist_and_sink(self):
        received = []
        status, _ = process_webhook(
            message_payload(chat_id="oc_outside"), self.adapter,
            ["oc_group1"], received.append,
        )
        self.assertEqual(status, 200)
        self.assertEqual(received, [])  # 白名单外忽略，不落盘
        status, _ = process_webhook(
            message_payload(), self.adapter, ["oc_group1"], received.append
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(received), 1)
        # token 错 -> 403
        status, _ = process_webhook(
            message_payload(token="wrong"), self.adapter,
            ["oc_group1"], received.append,
        )
        self.assertEqual(status, 403)


class DraftGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = AuditLog(Path(self.tmp.name) / "audit.jsonl")
        self.queue = DraftQueue(Path(self.tmp.name) / "drafts.json", audit=self.audit)

    def tearDown(self):
        self.tmp.cleanup()

    def _adapter(self, responses):
        return make_adapter(FakeTransport(responses))

    def test_pending_and_rejected_not_sent(self):
        draft = self.queue.add("草稿", group_id="oc_group1", created_by="小同")
        with self.assertRaises(ValueError):
            send_draft(self.queue, draft["id"], self._adapter([]), allow)
        self.queue.reject(draft["id"], actor="王经理")
        with self.assertRaises(ValueError):
            send_draft(self.queue, draft["id"], self._adapter([]), allow)

    def test_sendable_sent_marked_and_audited_no_resend(self):
        draft = self.queue.add("收到", group_id="oc_group1", created_by="小同")
        self.queue.approve(draft["id"], actor="王经理")
        adapter = self._adapter([token_resp(), {"code": 0, "data": {}}])
        sent = send_draft(self.queue, draft["id"], adapter, allow, actor="王经理")
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(sent["sent_by"], "王经理")
        self.assertEqual(self.queue.list(status="sent")[0]["id"], draft["id"])
        actions = [e["action"] for e in self.audit.all()]
        self.assertIn("draft.send", actions)
        with self.assertRaises(ValueError):  # 防重复发
            send_draft(self.queue, draft["id"], self._adapter([]), allow)

    def test_send_failure_keeps_sendable(self):
        draft = self.queue.add("收到", group_id="oc_group1", created_by="小同")
        self.queue.approve(draft["id"], actor="王经理")
        adapter = self._adapter([token_resp(), {"code": 1, "msg": "boom"}])
        with self.assertRaises(FeishuError):
            send_draft(self.queue, draft["id"], adapter, allow)
        self.assertEqual(self.queue.get(draft["id"])["status"], "sendable")


class CliFeishuTest(unittest.TestCase):
    def test_send_draft_without_env_errors_clearly(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {}, clear=True):
                code = cli_main(["--data-dir", tmp, "feishu", "send-draft", "whatever"])
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
