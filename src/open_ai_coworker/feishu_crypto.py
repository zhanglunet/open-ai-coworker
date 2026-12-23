"""飞书加密回调：签名校验与 AES-256-CBC 解密。

算法以飞书官方文档「接收事件：签名校验与解密」为准：
- 签名：sha256(timestamp + nonce + encrypt_key + 原始请求体) 的十六进制；
- 密文：base64(IV(16 字节) + AES-256-CBC 密文)，密钥为
  sha256(encrypt_key)，PKCS7 填充。

标准库没有 AES，解密用可选依赖 cryptography，只在配置了 Encrypt Key
时才导入；不用加密回调的人仍是零依赖。校验失败一律抛 ValueError，
报错不含密钥、签名或请求内容。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Mapping

TIMESTAMP_HEADER = "X-Lark-Request-Timestamp"
NONCE_HEADER = "X-Lark-Request-Nonce"
SIGNATURE_HEADER = "X-Lark-Signature"
# 时间戳与本机时间的最大偏差，超过即拒绝，限制重放窗口
MAX_SKEW_SECONDS = 300
BLOCK = 16


def crypto_available() -> bool:
    """可选依赖 cryptography 是否可用。"""
    try:
        import cryptography.hazmat.primitives.ciphers  # noqa: F401
    except ImportError:
        return False
    return True


def sign(timestamp: str, nonce: str, encrypt_key: str, raw: bytes) -> str:
    return hashlib.sha256((timestamp + nonce + encrypt_key).encode("utf-8") + raw).hexdigest()


def verify_signature(
    headers: Mapping[str, str], raw: bytes, encrypt_key: str, now: float
) -> None:
    """用原始请求体验签，再查时间戳。先验签，时间戳才可信。"""
    timestamp = headers.get(TIMESTAMP_HEADER) or ""
    nonce = headers.get(NONCE_HEADER) or ""
    signature = headers.get(SIGNATURE_HEADER) or ""
    expected = sign(timestamp, nonce, encrypt_key, raw)
    if not hmac.compare_digest(
        signature.encode("utf-8", "replace"), expected.encode("utf-8")
    ):
        raise ValueError("签名不符")
    if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 20):
        raise ValueError("时间戳缺失或格式不对")
    if abs(now - int(timestamp)) > MAX_SKEW_SECONDS:
        raise ValueError(f"时间戳与本机时间相差超过 {MAX_SKEW_SECONDS} 秒，请核对服务器时钟")


def decrypt(encrypted: str, encrypt_key: str) -> bytes:
    """解密回调里的 encrypt 字段，返回明文字节。"""
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    data = base64.b64decode(encrypted, validate=True)
    if len(data) < 2 * BLOCK or len(data) % BLOCK:
        raise ValueError("密文长度不对")
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    decryptor = Cipher(algorithms.AES(key), modes.CBC(data[:BLOCK])).decryptor()
    padded = decryptor.update(data[BLOCK:]) + decryptor.finalize()
    unpadder = padding.PKCS7(BLOCK * 8).unpadder()
    return unpadder.update(padded) + unpadder.finalize()
