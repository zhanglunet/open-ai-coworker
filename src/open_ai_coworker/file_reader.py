"""读取群里发的文件和图片：只在有人 @ 它提问时读，读完即弃，不落盘。

读哪些由提问决定：提问所回复的那条消息，以及和问题写在同一条富文本里的图片。能不能读由
档案的 file_groups 决定，本模块不做授权判定。读不到时返回原因而不抛错，让回复里能如实说明。
审计只记消息 ID、类型和字数，不记文件名和正文。解析见 file_text。
"""
from __future__ import annotations

import base64
import re
import sys
from dataclasses import dataclass
from typing import Callable

from . import file_text
from .audit import AuditLog
from .feishu import Attachment, FeishuAdapter, FeishuError, FileTooLarge

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_BYTES = 7 * 1024 * 1024  # 编码后约 9.3 MB；不少模型服务的上限是 10 MB
MAX_IMAGES = 4
MAX_NAME_CHARS = 60
NO_VISION = "现在用的模型不能看图"
TOO_MANY_IMAGES = f"一次最多看 {MAX_IMAGES} 张图片"

IMAGE, FILE = "image", "file"
_UNREADABLE_KINDS = {"media": "视频", "audio": "语音", "sticker": "表情包",
                     "folder": "文件夹", "merge_forward": "合并转发的消息"}
_IMAGE_TYPES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))
_REASONS = {
    99991672: "飞书应用没有开通读取消息的权限", 230027: "飞书应用没有开通读取消息的权限",
    230110: "消息已撤回或删除", 230050: "AI 同事看不到这条消息", 234040: "AI 同事看不到这条消息",
    230002: "AI 同事不在消息所在的群", 234004: "AI 同事不在消息所在的群",
    234037: "文件太大，没有读", 234038: "群或消息开了防泄密，不能下载",
    234043: "这种消息里的文件读不了",
}


@dataclass(frozen=True)
class FileReading:
    """一个文件或一张图片的读取结果。error 非空表示没读到；note 说明内容不完整。"""

    name: str
    text: str = ""
    note: str = ""
    error: str = ""
    image: str = ""  # data: 网址，随请求发给模型


def image_type(data: bytes) -> str:
    """按内容认图片格式；不是常见图片返回空串。"""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((kind for magic, kind in _IMAGE_TYPES if data.startswith(magic)), "")


def read_error(exc: Exception) -> str:
    if isinstance(exc, FileTooLarge):
        return "文件太大，没有读"
    if isinstance(exc, file_text.Unreadable):
        return str(exc)
    return _REASONS.get(getattr(exc, "code", None), "读取失败，可以稍后再试")


def to_reading(name: str, data: bytes, is_image: bool, images: bool, image_count: int) -> FileReading:
    """把下载到的内容变成文字，或能发给模型的图片。读不了的抛 Unreadable、FileTooLarge，或写在 error 里。

    is_image 表示它是作为图片发来的；作为文件发来的也可能是图片。images 表示模型能不能看图。
    """
    if mime := image_type(data):
        if not images:
            return FileReading(name, error=NO_VISION)
        if image_count >= MAX_IMAGES:
            return FileReading(name, error=TOO_MANY_IMAGES)
        if len(data) > MAX_IMAGE_BYTES:
            raise FileTooLarge("图片太大")
        return FileReading(name, image=f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}")
    if is_image:
        raise file_text.Unreadable("不支持这种图片格式，目前能看 PNG、JPEG、GIF 和 WebP")
    return FileReading(name, *file_text.extract(data))


class FileReader:
    def __init__(self, connect: Callable[[], FeishuAdapter], audit: AuditLog):
        self._connect = connect
        self._audit = audit

    def read(
        self, message_ids: list[str], group_id: str, actor: str, images: bool,
        check: Callable[[], None] = lambda: None,
    ) -> list[FileReading]:
        """读这些消息里的文件和图片。images 表示模型能不能看图，不能就不下载。

        check 在每一步读取前核对授权，抛错则停止。
        """
        readings: list[FileReading] = []
        for message_id in message_ids:
            check()
            try:
                chat_id, attachments = self._connect().attachments(message_id)
                if chat_id != group_id:  # 文件只在它所在的群使用
                    raise ValueError("消息不在提问的群里")
            except (FeishuError, OSError, ValueError) as exc:
                check()  # 授权已收回的，停止而不是当作读取失败
                self._failed(message_id, "message", group_id, actor, exc)
                readings.append(FileReading("提问所指的消息", error=read_error(exc)))
                continue
            for item in attachments:
                readings.append(self._read(
                    message_id, item, group_id, actor, images, check,
                    sum(bool(reading.image) for reading in readings),
                    sum(reading.name.startswith("图片 ") for reading in readings) + 1))
        return readings

    def _read(
        self, message_id: str, item: Attachment, group_id: str, actor: str, images: bool,
        check: Callable[[], None], image_count: int, number: int,
    ) -> FileReading:
        if item.kind in _UNREADABLE_KINDS:
            return FileReading(_UNREADABLE_KINDS[item.kind], error="目前只能读文件和图片")
        # 文件名是群成员起的：去掉换行等，免得看上去像别的内容
        name = f"图片 {number}" if item.kind == IMAGE else (
            re.sub(r"[\s「」]+", " ", item.name).strip()[:MAX_NAME_CHARS] or "没有名称的文件")
        if item.kind == IMAGE and not images:
            return FileReading(name, error=NO_VISION)
        if item.kind == IMAGE and image_count >= MAX_IMAGES:
            return FileReading(name, error=TOO_MANY_IMAGES)
        check()
        try:
            data = self._connect().download(
                message_id, item.key, item.kind,
                MAX_IMAGE_BYTES if item.kind == IMAGE else MAX_FILE_BYTES)
            check()
            reading = to_reading(name, data, item.kind == IMAGE, images, image_count)
        except (FeishuError, OSError, ValueError) as exc:
            check()
            self._failed(message_id, item.kind, group_id, actor, exc)
            return FileReading(name, error=read_error(exc))
        self._log(message_id, item.kind, group_id, actor,
                  f"bytes={len(data)} chars={len(reading.text)}")
        return reading

    def _failed(self, message_id: str, kind: str, group_id: str, actor: str, exc: Exception) -> None:
        code = getattr(exc, "code", None) or type(exc).__name__
        print(f"[file] 没有读到消息 {message_id} 里的内容：{exc}", file=sys.stderr)
        self._log(message_id, kind, group_id, actor, f"error={code}")

    def _log(self, message_id: str, kind: str, group_id: str, actor: str, detail: str) -> None:
        self._audit.append(actor, "file.read", message_id,
                           f"group={group_id} type={kind} {detail}", via="auto")


def summarize_files(readings: list[FileReading]) -> str:
    """给审批人看的一行说明，不含正文。"""
    parts = ["、".join(f"「{r.name}」" + (f"（{r.note}）" if r.note else "")
                      for r in readings if not r.error)]
    if failed := "、".join(f"「{r.name}」（{r.error}）" for r in readings if r.error):
        parts.append(f"没有读到：{failed}")
    return "；".join(part for part in parts if part)
