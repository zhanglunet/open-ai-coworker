"""IM 通道抽象层：各平台（飞书为第一期实现）统一成同一套收发接口。

第二期计划接入的其他 IM（企业微信、钉钉、Slack 等）都实现
IMAdapter 即可，上层（档案/权限/草稿门/审计）不感知平台差异。
未实现的平台不在此留空壳，路线见 docs/WECHAT-RESEARCH.md 与 README。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class InboundMessage:
    """一条从 IM 平台收到的消息（平台无关的统一形状）。"""

    platform: str  # 如 "feishu"
    chat_id: str  # 群/会话 ID（平台原生，如飞书 oc_ 开头）
    sender_id: str  # 发送者 ID（平台原生，如飞书 open_id）
    text: str  # 纯文本内容；非文本消息为空串
    message_id: str = ""
    chat_type: str = ""  # 如 "group" / "p2p"，平台给什么存什么
    message_type: str = "text"
    mentions: tuple[str, ...] = field(default_factory=tuple)  # 被 @ 的用户 ID


@runtime_checkable
class IMAdapter(Protocol):
    """IM 通道接口：发文本、把平台事件解析成 InboundMessage。"""

    name: str

    def send_text(self, chat_id: str, content: str) -> dict:
        """向 chat_id 发送一条文本消息，返回平台响应中的 data。"""
        ...

    def parse_event(self, payload: dict) -> InboundMessage | None:
        """解析平台事件回调；非消息事件返回 None，校验失败抛错。"""
        ...
