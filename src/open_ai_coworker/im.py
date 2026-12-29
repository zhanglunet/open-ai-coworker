"""IM 通道抽象层：各平台（飞书为第一期实现）统一成同一套收发接口。

第二期计划接入的其他 IM（企业微信、钉钉、Slack 等）都实现
IMAdapter 即可，上层（档案/权限/草稿门/审计）不感知平台差异。
未实现的平台不在此留空壳，路线见 docs/WECHAT-RESEARCH.md 与 README。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


# 文本消息里的 <at ...> 会真的 @ 人，user_id="all" 是 @所有人
_AT_TAG = re.compile(r"<\s*(?:/\s*)?at(?![A-Za-z0-9_-])[^<>]*>", re.IGNORECASE)
_AT_OPEN = re.compile(r"<(?=\s*(?:/\s*)?at(?![A-Za-z0-9_-]))", re.IGNORECASE)


def has_mentions(content: str) -> bool:
    return bool(_AT_OPEN.search(content))


def mentions_everyone(content: str) -> bool:
    return has_mentions(content) and bool(
        re.search(r"""user_id\s*=\s*["']?\s*all\b""", content, re.IGNORECASE)
    )


def strip_mentions(content: str) -> str:
    """去掉 @ 标签，只留标签里的文字。

    反复处理，防止去掉内层后又拼出新标签；不完整的标签把 < 换成
    全角字符，使其不再是标签。
    """
    while (stripped := _AT_TAG.sub("", content)) != content:
        content = stripped
    return _AT_OPEN.sub("＜", content)


def remove_mention(text: str, key: str, replacement: str = "") -> str:
    """去掉或替换正文里的一个 @ 占位符；@_user_1 不会误伤 @_user_10。"""
    return re.sub(re.escape(key) + r"(?![0-9])", lambda _: replacement, text) if key else text


def readable_mentions(text: str) -> str:
    """没有姓名可用时，把正文里的 @ 占位符换成看得懂的写法。"""
    return re.sub(r"@_user_[0-9]+", "@某人", text).replace("@_all", "@所有人")


TEXT_TYPES = ("text", "post")  # 能读出文字的消息类型；post 是富文本


@dataclass(frozen=True)
class InboundMessage:
    """一条从 IM 平台收到的消息（平台无关的统一形状）。"""

    platform: str  # 如 "feishu"
    chat_id: str  # 群/会话 ID（平台原生，如飞书 oc_ 开头）
    sender_id: str  # 发送者 ID（平台原生，如飞书 open_id）
    text: str  # 文字内容，含富文本里的文字；图片、文件等为空串
    message_id: str = ""
    chat_type: str = ""  # 如 "group" / "p2p"，平台给什么存什么
    message_type: str = "text"
    mentions: tuple[str, ...] = field(default_factory=tuple)  # 被 @ 的用户 ID
    mention_keys: tuple[str, ...] = field(default_factory=tuple)  # 正文占位符，与 mentions 对应
    mention_names: tuple[str, ...] = field(default_factory=tuple)  # 显示名，与 mentions 对应
    sender_type: str = ""  # 如 "user"；平台没给则为空
    created_at: float = 0.0  # 消息发送时间（Unix 秒）；平台没给则为 0
    reply_to: str = ""  # 直接回复的那条消息的 ID；不是回复或平台没给则为空
    thread_id: str = ""  # 所在话题的 ID；不在话题里则为空
    root_id: str = ""  # 话题或回复链开头那条消息的 ID；本身就是开头或平台没给则为空


@runtime_checkable
class IMAdapter(Protocol):
    """IM 通道接口：发文本、把平台事件解析成 InboundMessage。"""

    name: str

    def send_text(
        self, chat_id: str, content: str, dedup_key: str = "", reply_to: str = ""
    ) -> dict:
        """向 chat_id 发送一条文本消息，返回平台响应中的 data。

        dedup_key 相同的重复请求，平台支持去重时应只发一次。
        reply_to 为原消息 ID 时，以回复该消息的方式发送。
        """
        ...

    def send_private_text(self, open_id: str, content: str, dedup_key: str = "") -> dict:
        """私聊发给一个人，返回平台响应中的 data。dedup_key 同上。"""
        ...

    def parse_event(self, payload: dict) -> InboundMessage | None:
        """解析平台事件回调；非消息事件返回 None，校验失败抛错。"""
        ...
