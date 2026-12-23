"""飞书真接入（公网开源版口径）：企业自建应用机器人。

- 凭据只从环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET /
  FEISHU_VERIFICATION_TOKEN 读取（FeishuAdapter.from_env），
  绝不写文件、日志或提交进仓库；报错只报变量名，不报值。
- 发送：tenant_access_token（缓存 + 提前刷新）+
  POST /open-apis/im/v1/messages?receive_id_type=chat_id。
- 接收：事件订阅 webhook（明文 + verification token 校验），
  解析 im.message.receive_v1 为 InboundMessage。
  加密模式（Encrypt Key / AES）本期不做：请在开放平台后台选
  明文模式并配置 verification token，或等后续期支持加密。
- HTTP 层可注入（transport callable），单测用 mock，不真连飞书；
  真实租户验收清单见 docs/FEISHU.md（本代码未经真实租户验收）。

发送必须过草稿门：用 drafts.send_draft(queue, draft_id, adapter, authorize)，
只发 sendable 且通过授权检查的草稿，发完标记 sent 并写审计。
"""
from __future__ import annotations

import hmac
import json
import os
import time
import urllib.error
import urllib.request
from typing import Callable, Mapping

from .im import InboundMessage

DEFAULT_BASE_URL = "https://open.feishu.cn"
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
SEND_PATH = "/open-apis/im/v1/messages?receive_id_type="
# token 过期前提前刷新的秒数，避免临界过期导致发送失败
TOKEN_REFRESH_MARGIN_SECONDS = 60

# transport(method, url, headers, body) -> 解析后的 JSON dict
Transport = Callable[[str, str, dict, "dict | None"], dict]


class FeishuError(RuntimeError):
    """飞书 API 调用失败（不含任何凭据信息）。"""


class FeishuConfigError(FeishuError):
    """缺少必要的环境变量配置。"""


class FeishuVerificationError(FeishuError):
    """事件回调 verification token 校验失败或未配置。"""


def urllib_transport(method: str, url: str, headers: dict, body: dict | None) -> dict:
    """默认 HTTP 传输：纯标准库 urllib，超时 15 秒。"""
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise FeishuError(f"飞书 API HTTP {exc.code}（{method} {url.split('?')[0]}）") from exc
    except urllib.error.URLError as exc:
        raise FeishuError(f"飞书 API 网络错误：{exc.reason}") from exc


class FeishuAdapter:
    """飞书企业自建应用机器人适配器，实现 im.IMAdapter。"""

    name = "feishu"

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        verification_token: str | None = None,
        transport: Transport | None = None,
        base_url: str = DEFAULT_BASE_URL,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not app_id or not app_secret:
            raise FeishuConfigError("app_id / app_secret 不能为空")
        self._app_id = app_id
        self._app_secret = app_secret
        self._verification_token = verification_token or None
        self._transport = transport or urllib_transport
        self._base_url = base_url.rstrip("/")
        self._clock = clock
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        transport: Transport | None = None,
        require_verification_token: bool = False,
    ) -> "FeishuAdapter":
        """从环境变量建适配器。缺变量时报错只列变量名，不泄露值。"""
        env = os.environ if env is None else env
        required = ["FEISHU_APP_ID", "FEISHU_APP_SECRET"]
        if require_verification_token:
            required.append("FEISHU_VERIFICATION_TOKEN")
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise FeishuConfigError(
                "缺少环境变量：" + ", ".join(missing)
                + "（在飞书开放平台建企业自建应用后配置，见 docs/FEISHU.md）"
            )
        return cls(
            app_id=env["FEISHU_APP_ID"],
            app_secret=env["FEISHU_APP_SECRET"],
            verification_token=env.get("FEISHU_VERIFICATION_TOKEN") or None,
            transport=transport,
        )

    # ---- 发送 ----

    def tenant_access_token(self) -> str:
        """取 tenant_access_token，缓存并在过期前提前刷新。"""
        now = self._clock()
        if self._token and now < self._token_expires_at - TOKEN_REFRESH_MARGIN_SECONDS:
            return self._token
        resp = self._transport(
            "POST",
            self._base_url + TOKEN_PATH,
            {"Content-Type": "application/json; charset=utf-8"},
            {"app_id": self._app_id, "app_secret": self._app_secret},
        )
        if resp.get("code") != 0 or not resp.get("tenant_access_token"):
            raise FeishuError(
                f"获取 tenant_access_token 失败：code={resp.get('code')} msg={resp.get('msg')}"
            )
        self._token = resp["tenant_access_token"]
        expire = resp.get("expire") or 7200
        self._token_expires_at = now + float(expire)
        return self._token

    def send_text(self, chat_id: str, content: str) -> dict:
        """以机器人身份向群 chat_id 发文本。调用方须先过草稿门。"""
        return self._send_text("chat_id", chat_id, content)

    def send_private_text(self, open_id: str, content: str) -> dict:
        """私聊发文本。只用于固定的系统文案；AI 生成的内容须走草稿门。"""
        return self._send_text("open_id", open_id, content)

    def _send_text(self, id_type: str, receive_id: str, content: str) -> dict:
        if not receive_id or not content.strip():
            raise ValueError(f"{id_type} 与 content 不能为空")
        token = self.tenant_access_token()
        resp = self._transport(
            "POST",
            self._base_url + SEND_PATH + id_type,
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            {
                "receive_id": receive_id,
                "msg_type": "text",
                "content": json.dumps({"text": content}, ensure_ascii=False),
            },
        )
        if resp.get("code") != 0:
            raise FeishuError(
                f"飞书发送失败：code={resp.get('code')} msg={resp.get('msg')}"
            )
        return resp.get("data") or {}

    # ---- 事件接收 ----

    def _check_token(self, payload: dict) -> None:
        if not self._verification_token:
            raise FeishuVerificationError(
                "未配置 FEISHU_VERIFICATION_TOKEN，拒绝处理事件回调"
            )
        header = payload.get("header") or {}
        token = header.get("token") or payload.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(
            token.encode("utf-8"), self._verification_token.encode("utf-8")
        ):
            raise FeishuVerificationError("verification token 校验失败，拒绝事件")

    def handle_event(self, payload: dict) -> tuple[int, dict, InboundMessage | None]:
        """处理一个事件回调 payload，返回 (HTTP 状态, 响应体, 消息或 None)。

        url_verification 回 challenge；im.message.receive_v1 解析为
        InboundMessage；其他事件类型忽略（200 空响应）。
        token 校验失败抛 FeishuVerificationError（调用方回 403）。
        """
        if not isinstance(payload, dict):
            raise FeishuVerificationError("事件 payload 不是 JSON 对象")
        self._check_token(payload)
        if payload.get("type") == "url_verification":
            return 200, {"challenge": payload.get("challenge", "")}, None
        message = self._parse_message_event(payload)
        return 200, {}, message

    def parse_event(self, payload: dict) -> InboundMessage | None:
        """IMAdapter 接口：校验并解析，challenge/非消息事件返回 None。"""
        _, _, message = self.handle_event(payload)
        return message

    def _parse_message_event(self, payload: dict) -> InboundMessage | None:
        header = payload.get("header") or {}
        event_type = header.get("event_type") or payload.get("event_type")
        event = payload.get("event") or {}
        if event_type != "im.message.receive_v1":
            return None
        message = event.get("message") or {}
        sender = (event.get("sender") or {}).get("sender_id") or {}
        message_type = message.get("message_type") or "text"
        text = ""
        if message_type == "text":
            try:
                text = json.loads(message.get("content") or "{}").get("text", "")
            except (ValueError, AttributeError):
                text = ""
        mentions = []
        for mention in message.get("mentions") or []:
            mention_id = (mention.get("id") or {}).get("open_id") or mention.get("name")
            if mention_id:
                mentions.append(mention_id)
        return InboundMessage(
            platform=self.name,
            chat_id=message.get("chat_id", ""),
            sender_id=sender.get("open_id", ""),
            text=text,
            message_id=message.get("message_id", ""),
            chat_type=message.get("chat_type", ""),
            message_type=message_type,
            mentions=tuple(mentions),
        )


def process_webhook(
    payload: dict,
    adapter: FeishuAdapter,
    group_allowlist: list[str] | tuple[str, ...],
    sink: Callable[[InboundMessage], object],
    on_ignored: Callable[[InboundMessage], None] | None = None,
    on_private: Callable[[InboundMessage], bool] | None = None,
) -> tuple[int, dict]:
    """webhook 处理核心（与 HTTP 层解耦，便于单测）。

    白名单外的群消息直接忽略（不落盘、不触发后续处理）；
    白名单为空表示不接收任何群消息（fail-close）。
    on_ignored 在消息被忽略时回调，供服务端提示 chat_id。
    on_private 先处理私聊消息（身份绑定），返回 True 表示已处理，
    不再走白名单与落盘。
    """
    try:
        status, body, message = adapter.handle_event(payload)
    except FeishuVerificationError:
        return 403, {"error": "verification failed"}
    if message is not None:
        if message.chat_type == "p2p" and on_private is not None and on_private(message):
            return status, body
        if message.chat_id not in group_allowlist:
            if on_ignored is not None:
                on_ignored(message)
            return 200, {"ignored": "chat not in allowlist"}
        sink(message)
    return status, body
