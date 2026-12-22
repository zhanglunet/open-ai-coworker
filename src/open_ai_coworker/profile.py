"""AI 同事档案：组织身份（姓名/部门/直属上级）与权限边界声明。"""
from __future__ import annotations

from dataclasses import dataclass, field


def _clean_list(values, field_name: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{field_name} 必须是列表")
    cleaned: list[str] = []
    for v in values:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{field_name} 中的每一项都必须是非空字符串")
        v = v.strip()
        if v not in cleaned:
            cleaned.append(v)
    return cleaned


@dataclass
class CoworkerProfile:
    """一个 AI 同事的组织档案。

    scopes: 能力范围声明，如 ["read:group", "draft:reply"]。
    group_allowlist: 允许进入/读取的工作群 ID 白名单。
    sensitive_groups: 敏感群 ID；其记忆不跨群使用（见 permissions）。
    """

    name: str
    department: str
    supervisor: str
    collaborators: list[str] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)
    group_allowlist: list[str] = field(default_factory=list)
    sensitive_groups: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        for fname in ("name", "department", "supervisor"):
            value = getattr(self, fname)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{fname} 不能为空")
            setattr(self, fname, value.strip())
        self.collaborators = _clean_list(self.collaborators, "collaborators")
        self.scopes = _clean_list(self.scopes, "scopes")
        self.group_allowlist = _clean_list(self.group_allowlist, "group_allowlist")
        self.sensitive_groups = _clean_list(self.sensitive_groups, "sensitive_groups")
        unknown = [g for g in self.sensitive_groups if g not in self.group_allowlist]
        if unknown:
            raise ValueError(f"敏感群必须先在白名单内: {unknown}")

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "department": self.department,
            "supervisor": self.supervisor,
            "collaborators": list(self.collaborators),
            "scopes": list(self.scopes),
            "group_allowlist": list(self.group_allowlist),
            "sensitive_groups": list(self.sensitive_groups),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CoworkerProfile":
        if not isinstance(data, dict):
            raise ValueError("档案数据必须是对象")
        return cls(
            name=data.get("name", ""),
            department=data.get("department", ""),
            supervisor=data.get("supervisor", ""),
            collaborators=data.get("collaborators", []),
            scopes=data.get("scopes", []),
            group_allowlist=data.get("group_allowlist", []),
            sensitive_groups=data.get("sensitive_groups", []),
        )
