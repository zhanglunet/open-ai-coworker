"""加密回调单测：官方示例向量、签名、时间戳、防降级、端到端审批。

签名和明文拒绝类测试不需要第三方库；解密类测试需要可选依赖
cryptography（requirements-encrypt.txt），没有安装时跳过。
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_approvals import FeishuCase  # noqa: E402
from test_feishu import message_payload  # noqa: E402

from open_ai_coworker import feishu, feishu_crypto  # noqa: E402
from open_ai_coworker.feishu import FeishuAdapter, FeishuConfigError, FeishuVerificationError  # noqa: E402

KEY = "test key"
NOW = 1_700_000_000
needs_crypto = unittest.skipUnless(
    feishu_crypto.crypto_available(), "未安装可选依赖 cryptography"
)


def encrypt(payload, key=KEY):
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    padder = padding.PKCS7(128).padder()
    iv = os.urandom(16)
    encryptor = Cipher(algorithms.AES(hashlib.sha256(key.encode()).digest()), modes.CBC(iv)).encryptor()
    body = encryptor.update(padder.update(data) + padder.finalize()) + encryptor.finalize()
    return json.dumps({"encrypt": base64.b64encode(iv + body).decode()}).encode()


def signed(raw, timestamp=NOW, key=KEY, nonce="n1"):
    timestamp = str(timestamp)
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": hashlib.sha256((timestamp + nonce + key).encode() + raw).hexdigest(),
    }


def make(key=KEY):
    return FeishuAdapter("cli_fake", "fake", "verify-me", encrypt_key=key, wall_clock=lambda: NOW)


class SignatureTest(unittest.TestCase):
    RAW = b'{"encrypt": "x"}'

    def check(self, headers, raw=RAW):
        feishu_crypto.verify_signature(headers, raw, KEY, NOW)

    def test_valid_within_five_minutes(self):
        for offset in (-300, 0, 300):
            self.check(signed(self.RAW, NOW + offset))

    def test_tampered_or_missing_rejected(self):
        good = signed(self.RAW)
        cases = [
            ({}, self.RAW),
            (good, self.RAW + b" "),  # 按原始字节验签，多一个空格也不行
            (signed(self.RAW, key="other"), self.RAW),
            ({**good, "X-Lark-Request-Nonce": "n2"}, self.RAW),
            ({**good, "X-Lark-Request-Timestamp": str(NOW + 1)}, self.RAW),
            ({**good, "X-Lark-Signature": ""}, self.RAW),
            ({**good, "X-Lark-Signature": "签名"}, self.RAW),
        ]
        for headers, raw in cases:
            with self.subTest(headers=headers), self.assertRaisesRegex(ValueError, "签名不符"):
                self.check(headers, raw)

    def test_stale_or_malformed_timestamp_rejected(self):
        for timestamp in (NOW - 301, NOW + 301, NOW * 1000, "", "abc", "-5", "1e9", "9" * 5000):
            with self.subTest(timestamp=str(timestamp)[:20]), self.assertRaisesRegex(ValueError, "时间戳"):
                self.check(signed(self.RAW, timestamp))


class ConfigTest(unittest.TestCase):
    ENV = {"FEISHU_APP_ID": "a", "FEISHU_APP_SECRET": "b",
           "FEISHU_VERIFICATION_TOKEN": "c", "FEISHU_ENCRYPT_KEY": KEY}

    def test_missing_dependency_blocks_webhook_only(self):
        with mock.patch.object(feishu_crypto, "crypto_available", return_value=False):
            with self.assertRaises(FeishuConfigError) as ctx:
                FeishuAdapter.from_env(self.ENV, require_verification_token=True)
            self.assertIn("requirements-encrypt.txt", str(ctx.exception))
            self.assertNotIn(KEY, str(ctx.exception))
            FeishuAdapter.from_env(self.ENV)  # 只发送时不需要解密
            FeishuAdapter.from_env({**self.ENV, "FEISHU_ENCRYPT_KEY": ""},
                                   require_verification_token=True)

    def test_plaintext_rejected_once_key_is_set(self):
        raw = json.dumps(message_payload()).encode()
        for headers in ({}, signed(raw)):  # 签名有效的明文也不行
            with self.assertRaisesRegex(FeishuVerificationError, "拒绝明文"):
                make().decode_callback(raw, headers)

    def test_without_key(self):
        payload = message_payload()
        self.assertEqual(make(None).decode_callback(json.dumps(payload).encode(), {}), payload)
        with self.assertRaisesRegex(FeishuVerificationError, "FEISHU_ENCRYPT_KEY"):
            make(None).decode_callback(b'{"encrypt": "x"}', {})


@needs_crypto
class DecodeTest(unittest.TestCase):
    def test_official_vector(self):
        """飞书官方文档的示例密文，独立于本文件的加密函数。"""
        encrypted = "P37w+VZImNgPEO1RBhJ6RtKl7n6zymIbEG1pReEzghk="
        self.assertEqual(feishu_crypto.decrypt(encrypted, "test key"), b"hello world")

    def test_signed_event_decoded(self):
        raw = encrypt(message_payload())
        self.assertEqual(make().decode_callback(raw, signed(raw)), message_payload())

    def test_bad_ciphertext_rejected(self):
        bodies = [json.dumps({"encrypt": value}).encode() for value in
                  ("", "不是 base64", "AAAA", base64.b64encode(b"x" * 16).decode(),
                   base64.b64encode(b"x" * 33).decode(), base64.b64encode(b"x" * 48).decode())]
        bodies += [encrypt(message_payload(), key="other"), encrypt(b"\xff\xfe"), encrypt(b"not json")]
        for raw in bodies:
            with self.subTest(raw=raw[:60]), self.assertRaisesRegex(FeishuVerificationError, "解密失败"):
                make().decode_callback(raw, signed(raw))

    def test_url_verification_may_be_unsigned(self):
        raw = encrypt({"type": "url_verification", "challenge": "abc", "token": "verify-me"})
        for headers in ({}, signed(raw)):
            payload = make().decode_callback(raw, headers)
            self.assertEqual(feishu.process_webhook(payload, make(), [], mock.Mock()),
                             (200, {"challenge": "abc"}))
        raw = encrypt({"type": "url_verification", "challenge": "abc", "token": "wrong"})
        payload = make().decode_callback(raw, {})
        self.assertEqual(feishu.process_webhook(payload, make(), [], mock.Mock())[0], 403)

    def test_unsigned_event_rejected(self):
        with self.assertRaisesRegex(FeishuVerificationError, "缺少签名"):
            make().decode_callback(encrypt(message_payload()), {})

    def test_unsigned_exception_cannot_carry_an_event(self):
        """自称 url_verification 的未签名请求，不能夹带消息或卡片点击。"""
        click = FeishuCase.click({"request_id": "r", "decision": "approve"})
        for event in (click, message_payload()):
            raw = encrypt({**event, "type": "url_verification", "token": "verify-me", "challenge": "c"})
            sink, on_card = mock.Mock(), mock.Mock()
            payload = make().decode_callback(raw, {})
            result = feishu.process_webhook(payload, make(), ["oc_group1"], sink, on_card=on_card)
            self.assertEqual(result, (200, {"challenge": "c"}))
            sink.assert_not_called()
            on_card.assert_not_called()


@needs_crypto
class EndToEndTest(FeishuCase):
    """真实 HTTP 服务上的加密卡片审批。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"FEISHU_ENCRYPT_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)

    def assert_rejected(self, post, **request):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post("", **request)
        with ctx.exception as response:
            self.assertEqual(response.code, 403)
            self.assertEqual(json.loads(response.read()), {"error": "verification failed"})

    def test_only_signed_encrypted_click_approves(self):
        draft_id = self.draft()
        self.assertEqual(self.cli("feishu", "request-approval", draft_id), 0)
        click = self.click(self.pop_card()[0])
        raw, now = encrypt(click), int(time.time())
        log = io.StringIO()
        with contextlib.redirect_stderr(log), self.running_server() as post:
            self.assert_rejected(post, payload=click)
            self.assert_rejected(post, raw=raw)
            self.assert_rejected(post, raw=raw, headers=signed(raw, now, key="other"))
            self.assert_rejected(post, raw=raw, headers=signed(raw, now - 600))
            wrong_token = encrypt(self.click({}, token="wrong"))
            self.assert_rejected(post, raw=wrong_token, headers=signed(wrong_token, now))
            self.assertEqual((self.status(draft_id), self.sent), ("pending", []))
            for _ in range(2):  # 第二次模拟 5 分钟内原样重放
                self.assertEqual(post("", raw=raw, headers=signed(raw, now)), 200)
        self.assertEqual(self.status(draft_id), "sent")
        self.assertEqual(self.sent, [("chat_id", "g1", "text", {"text": "收到，明天给结论"})])
        self.assertIn("拒绝明文", log.getvalue())
        self.assertNotIn(KEY, log.getvalue())

    def test_challenge(self):
        with self.running_server() as post:
            raw = encrypt({"type": "url_verification", "challenge": "abc", "token": "verify-me"})
            self.assertEqual(post("", raw=raw), 200)
            self.assertEqual(post.body, {"challenge": "abc"})


if __name__ == "__main__":
    unittest.main()
