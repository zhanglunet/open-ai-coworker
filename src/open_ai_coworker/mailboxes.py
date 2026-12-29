"""能读哪些邮箱、谁能问：登记写在档案里，随入职审批批准；没登记的一律不碰（方案见 docs/MODEL-DESIGN.md）。

建议用专门的公共邮箱，不用个人邮箱。本模块不访问网络。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MAX_NAME_CHARS = 30


@dataclass(frozen=True)
class Mailbox:
    """登记的一个邮箱。readers 是能问它的人在名册里的姓名，不能为空。"""

    name: str
    address: str
    readers: tuple[str, ...]

    @classmethod
    def create(cls, name: str, address: str, readers) -> "Mailbox":
        if not isinstance(name, str) or not isinstance(address, str):
            raise ValueError("邮箱的名称和地址必须是文字")
        name, address = name.strip(), address.strip().lower()
        if not name or len(name) > MAX_NAME_CHARS or re.search(r"[「」\s]", name):
            raise ValueError(f"邮箱名称须为 1 到 {MAX_NAME_CHARS} 字，不能有空白或「」")
        if not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+", address):
            raise ValueError(f"邮箱「{name}」的地址不对，要写完整的邮箱地址")
        if not isinstance(readers, (list, tuple)) or not all(isinstance(r, str) for r in readers):
            raise ValueError(f"邮箱「{name}」能问的人必须是姓名列表")
        readers = tuple(dict.fromkeys(r.strip() for r in readers if r.strip()))
        if not readers:
            raise ValueError(f"邮箱「{name}」须写明谁能问")
        return cls(name, address, readers)

    @classmethod
    def from_dict(cls, data: dict) -> "Mailbox":
        return cls.create(data["name"], data["address"], data["readers"])

    def to_dict(self) -> dict:
        return {"name": self.name, "address": self.address, "readers": list(self.readers)}

    def is_outside(self, address: str) -> bool:
        """是不是公司以外的地址：和这个邮箱的域名不一样就算，宁可多提醒。"""
        return address.lower().rpartition("@")[2] != self.address.rpartition("@")[2]


def check_mailboxes(mailboxes: list[Mailbox]) -> None:
    for what, values in (("名称", [m.name for m in mailboxes]), ("地址", [m.address for m in mailboxes])):
        if len(set(values)) != len(values):
            raise ValueError(f"邮箱的{what}不能重复")


def edit_mailboxes(mailboxes: list[Mailbox], remove: list[str], add: list[Mailbox]) -> list[Mailbox]:
    """先撤回再登记；同名的整条替换。"""
    found = {m.name: m for m in mailboxes}
    if missing := [name for name in remove if name not in found]:
        raise ValueError(f"没有登记过这些邮箱：{missing}")
    found = {name: m for name, m in found.items() if name not in remove}
    found.update({m.name: m for m in add})
    return list(found.values())
