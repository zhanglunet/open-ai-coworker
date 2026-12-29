"""收件箱：白名单群消息追加落盘 inbox.jsonl，按 message_id 去重。

飞书在回调超时或失败时会重复推送同一条消息；去重依据是已落盘的
记录，服务重启后依然有效。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .audit import utc_now_iso
from .im import TEXT_TYPES, InboundMessage
from .storage import file_lock, private_opener

# 取近期消息时最多回看的字节数，避免收件箱变大后整个读入
TAIL_BYTES = 4 * 1024 * 1024


def has_text(record: dict) -> bool:
    """是否读得到文字。只有图片的富文本没有文字，旧版本存下的富文本也没有。"""
    return record["message_type"] in TEXT_TYPES and bool(record["text"].strip())


class Inbox:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._seen: set[tuple[str, str]] = set()
        self._offset = 0
        self._torn_tail = False

    def _refresh(self) -> None:
        """增量读取上次之后新落盘的记录（含其他进程写入的）。调用方须持锁。"""
        if not self.path.exists():
            self._offset = 0
            self._torn_tail = False
            return
        if self.path.stat().st_size < self._offset:  # 文件被轮转或截断
            self._offset = 0
        with self.path.open("rb") as fh:
            fh.seek(self._offset)
            data = fh.read()
        if not data:
            return
        self._offset += len(data)
        self._torn_tail = not data.endswith(b"\n")
        for line in data.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue  # 空行或写入中断留下的半截记录
            if isinstance(record, dict) and record.get("message_id"):
                self._seen.add((record.get("platform", ""), record["message_id"]))

    def append(self, message: InboundMessage) -> bool:
        """落盘一条消息；重复消息返回 False。无 message_id 时不去重。"""
        with file_lock(self.path):
            self._refresh()
            key = (message.platform, message.message_id)
            if message.message_id and key in self._seen:
                return False
            record = {
                "received_at": utc_now_iso(),
                "created_at": message.created_at,  # 平台给的发送时间，没给则为 0
                "platform": message.platform,
                "chat_id": message.chat_id,
                "sender_id": message.sender_id,
                "sender_type": message.sender_type,
                "text": message.text,
                "message_id": message.message_id,
                "reply_to": message.reply_to,
                "thread_id": message.thread_id,  # 旧记录没有这一项
                "chat_type": message.chat_type,
                "message_type": message.message_type,
                "mentions": list(message.mentions),
                "mention_keys": list(message.mention_keys),  # 正文占位符，与 mentions 对应
            }
            line = json.dumps(record, ensure_ascii=False) + "\n"
            if self._torn_tail:
                line = "\n" + line
            with open(self.path, "ab", opener=private_opener) as fh:
                fh.write(line.encode("utf-8"))
        return True

    def recent(
        self, chat_id: str, limit: int, max_age_seconds: float,
        text_only: bool = True, now: float | None = None,
        wanted: Callable[[dict], bool] = lambda record: True,
    ) -> list[dict]:
        """某个群最近的消息，按时间从早到晚。默认只取有文字的；text_only 为假时
        也带上图片、文件等，它们的 text 为空。now 是计算时限的时刻，默认当前。
        wanted(记录) 为假的跳过，不占条数。"""
        if limit <= 0 or not self.path.exists():
            return []
        with file_lock(self.path), self.path.open("rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - TAIL_BYTES))
            lines = fh.read().splitlines()
        if size > TAIL_BYTES:
            lines = lines[1:]  # 第一行可能不完整
        end = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(now, timezone.utc)
        since = end - timedelta(seconds=max_age_seconds)
        found: list[dict] = []
        for line in reversed(lines):
            try:
                record = json.loads(line)
                received = datetime.fromisoformat(record["received_at"])
                if received < since:
                    break  # 按时间追加，再往前只会更早
                if record["chat_id"] != chat_id or not wanted(record):
                    continue
                if has_text(record) or (not text_only and record["message_type"] != "text"):
                    found.append(record)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue  # 半截或格式不符的记录
            if len(found) == limit:
                break
        return found[::-1]
