"""收件箱：白名单群消息追加落盘 inbox.jsonl，按 message_id 去重。

飞书在回调超时或失败时会重复推送同一条消息；去重依据是已落盘的
记录，服务重启后依然有效。
"""
from __future__ import annotations

import json
from pathlib import Path

from .audit import utc_now_iso
from .im import InboundMessage
from .storage import file_lock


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
                "platform": message.platform,
                "chat_id": message.chat_id,
                "sender_id": message.sender_id,
                "text": message.text,
                "message_id": message.message_id,
                "chat_type": message.chat_type,
                "message_type": message.message_type,
                "mentions": list(message.mentions),
            }
            line = json.dumps(record, ensure_ascii=False) + "\n"
            if self._torn_tail:
                line = "\n" + line
            with self.path.open("ab") as fh:
                fh.write(line.encode("utf-8"))
        return True
