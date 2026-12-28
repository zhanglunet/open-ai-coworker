"""能用哪些飞书审批：登记写在档案里，随入职审批批准；没登记的一律不碰（方案见 docs/MODEL-DESIGN.md）。

一种审批有两项互不相干的授权：groups 是可以查进度、代拟审批单的群；checks 是预审清单，写了才预审。
预审会把表单和附件发给模型，所以在入职卡片上单独写明。本模块不访问网络。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from .documents import TABLE, Document, parse_link

MAX_NAME_CHARS = 30
MAX_CHECKS = 10  # 模型一次的输出有字数上限，清单太长答不完
MAX_CHECK_CHARS = 100


def _clean(values, what: str) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
        raise ValueError(f"{what}必须是文字列表")
    return tuple(dict.fromkeys(" ".join(v.split()) for v in values if v.strip()))


@dataclass(frozen=True)
class ApprovalType:
    """登记的一种审批。nodes 为空表示每个审批节点都预审；table 是登记预审结果的多维表格，可以不填。"""

    name: str
    code: str
    groups: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    nodes: tuple[str, ...] = ()
    table: str = ""

    @classmethod
    def create(cls, name: str, code: str, groups=(), checks=(), nodes=(), table: str = "") -> "ApprovalType":
        if not all(isinstance(value, str) for value in (name, code, table)):
            raise ValueError("审批的名称、编码和表格链接必须是文字")
        name, code = name.strip(), code.strip()
        if not name or len(name) > MAX_NAME_CHARS or re.search(r"[「」\s]", name):
            raise ValueError(f"审批名称须为 1 到 {MAX_NAME_CHARS} 字，不能有空白或「」")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", code):
            raise ValueError(f"审批「{name}」的编码不对：在审批管理后台打开这种审批，复制网址里 definitionCode 后面的那一串")
        groups, checks, nodes = _clean(groups, "群"), _clean(checks, "预审清单"), _clean(nodes, "审批节点")
        if len(checks) > MAX_CHECKS or any(len(check) > MAX_CHECK_CHARS for check in checks):
            raise ValueError(f"审批「{name}」的预审清单最多 {MAX_CHECKS} 项，每项不超过 {MAX_CHECK_CHARS} 字")
        if (nodes or table) and not checks:
            raise ValueError(f"审批「{name}」要先写预审清单，才能指定审批节点或登记结果的表格")
        if table:
            table = Document.create("预审登记表", table, ["-"]).url  # 只留定位所需的部分
            if parse_link(table).kind != TABLE:
                raise ValueError(f"审批「{name}」登记结果的表格须是多维表格的链接")
        return cls(name, code, groups, checks, nodes, table)

    @classmethod
    def from_dict(cls, data: dict) -> "ApprovalType":
        return cls.create(data["name"], data["code"], data.get("groups", ()), data.get("checks", ()),
                          data.get("nodes", ()), data.get("table", ""))

    def to_dict(self) -> dict:
        extra = {"checks": list(self.checks), "nodes": list(self.nodes), "table": self.table}
        return {"name": self.name, "code": self.code, "groups": list(self.groups),
                **{key: value for key, value in extra.items() if value}}


def check_types(types: list[ApprovalType]) -> None:
    for what, values in (("名称", [t.name for t in types]), ("编码", [t.code for t in types])):
        if len(set(values)) != len(values):
            raise ValueError(f"审批的{what}不能重复")


def types_for(types: list[ApprovalType], group_id: str) -> list[ApprovalType]:
    """这个群可以查进度、代拟的审批。"""
    return [t for t in types if group_id in t.groups]


def by_code(types: list[ApprovalType], code: str) -> ApprovalType | None:
    return next((t for t in types if t.code == code), None)


@dataclass(frozen=True)
class ApprovalEdits:
    """命令行上对登记的改动，按 撤回 → 登记 → 清单 → 节点 → 表格 的顺序生效。"""

    remove: list[str] = field(default_factory=list)
    add: list[ApprovalType] = field(default_factory=list)
    remove_checks: list[str] = field(default_factory=list)
    checks: list[tuple[str, list[str]]] = field(default_factory=list)
    nodes: list[tuple[str, list[str]]] = field(default_factory=list)
    tables: list[tuple[str, str]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return any((self.remove, self.add, self.remove_checks, self.checks, self.nodes, self.tables))

    def apply(self, types: list[ApprovalType]) -> list[ApprovalType]:
        found = {t.name: t for t in types}

        def known(name: str) -> ApprovalType:
            if name not in found:
                raise ValueError(f"没有登记过审批「{name}」")
            return found[name]

        for name in self.remove:
            known(name)
            del found[name]
        found.update({t.name: t for t in self.add})  # 同名的整条替换，预审要重新写明
        for name in self.remove_checks:
            found[name] = replace(known(name), checks=(), nodes=(), table="")
        for key, items in (("checks", self.checks), ("nodes", self.nodes), ("table", self.tables)):
            for name, value in items:
                found[name] = ApprovalType.from_dict({**known(name).to_dict(), key: value})
        return list(found.values())
