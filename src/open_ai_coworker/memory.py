"""团队记忆存储（JSON 文件）。

条目 kind: rule（被纠正的规则）/ skill（验证过的方法）/ fact（事实）。
纠正时旧条目标记 superseded 并保留，不删除——记忆要可追溯、可回滚。
source_group 记录来源群；未标注的条目视为内部通用，不受敏感群隔离，
但不用于外部群。

本体关联（联邦本体试点，见 docs/ontology-pilot.md 与 ontology/model.json）：
条目可带 about_person / about_project，存稳定编号
（urn:onto:<namespace>:Person:<id> / urn:onto:<namespace>:Project:<id>），
不存人名/项目名。写入时可给原文引用（about_person_ref /
about_project_ref，如全名、缩写、邮箱），经别名表解析为编号；
解析不了保留原文并标记 *_unresolved=True，绝不静默猜测、绝不丢弃。
旧条目没有这些字段视为未关联，向后兼容。
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from .audit import utc_now_iso
from .permissions import PermissionPolicy
from .storage import file_lock, write_json

KINDS = ("rule", "skill", "fact")

_URN_RE = re.compile(r"^urn:onto:[a-z0-9][a-z0-9-]*:(Person|Project):[A-Za-z0-9][A-Za-z0-9._-]*$")
_MEMORY_URN_PREFIX = "urn:onto:coworker:MemoryEntry:"

# 本体关联字段的缺省值：旧条目缺字段 = 未关联
_LINK_DEFAULTS = {
    "about_person": None,
    "about_project": None,
    "about_person_ref": None,
    "about_project_ref": None,
    "about_person_unresolved": False,
    "about_project_unresolved": False,
}


def validate_link_urn(urn: str, entity: str) -> str:
    """校验 about_person/about_project 编号格式，entity 为 Person/Project。"""
    urn = (urn or "").strip()
    match = _URN_RE.match(urn)
    if match is None or match.group(1) != entity:
        raise ValueError(
            f"about_{entity.lower()} 必须是稳定编号 "
            f"urn:onto:<namespace>:{entity}:<id>，收到 {urn!r}"
        )
    return urn


def entry_urn(entry: dict) -> str:
    """条目的本体编号。"""
    return f"{_MEMORY_URN_PREFIX}{entry['id']}"


def _unique_keys(pairs: list[tuple]) -> dict:
    """json 默认只留重复键的最后一个，别名表里这会静默改掉指向的人。"""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的写法 {key!r}")
        result[key] = value
    return result


class AliasResolver:
    """别名表：把全名/缩写/邮箱等写法解析到规范编号。

    格式与 ontology/aliases.json 一致：{"aliases": {写法: 编号}}。
    匹配做 trim + 大小写不敏感；解析不了返回 None，由调用方保留原文
    并标记未解析——这里绝不猜测。同一写法指向不同编号时抛 ValueError。真实别名表在部署的私有覆盖层，
    仓内只有虚构示例。
    """

    def __init__(self, aliases: dict | None = None):
        self._aliases: dict[str, str] = {}
        for alias, urn in (aliases or {}).items():
            entity = "Person" if ":Person:" in urn else "Project"
            urn = validate_link_urn(urn, entity)
            if self._aliases.setdefault(self._key(alias), urn) != urn:
                raise ValueError(
                    f"写法 {alias!r} 指向两个编号："
                    f"{self._aliases[self._key(alias)]} 和 {urn}（不区分大小写和多余空格）"
                )

    @staticmethod
    def _key(text: str) -> str:
        return " ".join((text or "").strip().lower().split())

    @classmethod
    def from_file(cls, path: str | Path) -> "AliasResolver":
        """文件不存在视为空表；内容有误抛 ValueError。"""
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
            return cls(data.get("aliases", {}))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"别名表 {path} 有误，请先修正：{exc}") from exc

    def resolve(self, ref: str | None, entity: str) -> str | None:
        if not ref or not ref.strip():
            return None
        urn = self._aliases.get(self._key(ref))
        if urn is None or f":{entity}:" not in urn:
            return None
        return urn

    def names(self, entity: str) -> set[str]:
        """某一类的全部写法，已换成小写。"""
        return {alias for alias, urn in self._aliases.items() if f":{entity}:" in urn}

    def current(self, urn: str | None, entity: str) -> str | None:
        """编号现在代表谁：注册表里合并过的旧编号换成新编号，其他原样返回。

        身份注册表导出的别名表把旧编号也列为一种写法。
        """
        return self.resolve(urn, entity) or urn


class MemoryStore:
    def __init__(
        self,
        path: str | Path,
        aliases: dict | None = None,
        alias_file: str | Path | None = None,
    ):
        self.path = Path(path)
        self._aliases = aliases
        self._alias_file = alias_file
        self._load()  # 尽早发现文件格式错误；不缓存，读写都用局部快照

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("记忆文件格式错误：应为条目列表")
        return data

    def _resolver(self) -> AliasResolver:
        """用到时才读别名表：表写坏了只影响按原文关联，不挡其他命令。"""
        if self._alias_file is not None:
            return AliasResolver.from_file(self._alias_file)
        return AliasResolver(self._aliases)

    def _save(self, entries: list[dict]) -> None:
        write_json(self.path, entries)

    @staticmethod
    def _with_defaults(entry: dict) -> dict:
        """补齐本体关联字段缺省值（旧条目兼容），不改动原 dict。"""
        result = dict(_LINK_DEFAULTS)
        result.update(entry)
        return result

    def _resolve_link(
        self,
        entity: str,
        urn: str | None,
        ref: str | None,
        old: dict | None,
    ) -> tuple[str | None, str | None, bool]:
        """定版一条关联：显式编号 > 原文引用经别名表解析 > 继承旧条目。

        返回 (编号, 原文引用, 是否未解析)。给了原文但解析不了时
        编号为 None、原文保留、未解析标记 True。
        """
        field = f"about_{entity.lower()}"
        ref = (ref or "").strip() or None
        if urn is not None:
            return validate_link_urn(urn, entity), ref, False
        if ref is not None:
            resolved = self._resolver().resolve(ref, entity)
            return resolved, ref, resolved is None
        if old is not None:
            return (
                old.get(field),
                old.get(f"{field}_ref"),
                bool(old.get(f"{field}_unresolved", False)),
            )
        return None, None, False

    def add(
        self,
        kind: str,
        content: str,
        source: str,
        supersedes: str | None = None,
        source_group: str | None = None,
        about_person: str | None = None,
        about_project: str | None = None,
        about_person_ref: str | None = None,
        about_project_ref: str | None = None,
        proposal_id: str | None = None,
    ) -> dict:
        """新增条目。替代旧条目时沿用其来源群，不允许改挂到别的群；
        本体关联未显式给出时继承旧条目，给了则改挂。
        proposal_id 是群里提出的记忆的提议 ID，同一提议只写入一次。"""
        if kind not in KINDS:
            raise ValueError(f"kind 必须是 {KINDS} 之一，收到 {kind}")
        if not content.strip():
            raise ValueError("content 不能为空")
        if not source.strip():
            raise ValueError("source（谁纠正/来源）不能为空")
        source_group = (source_group or "").strip() or None
        with file_lock(self.path):
            entries = self._load()
            if proposal_id is not None:
                for existing in entries:
                    if (existing.get("proposal_id") == proposal_id
                            and existing["status"] != "withdrawn"):
                        return existing
            version = 1
            old = None
            if supersedes is not None:
                old = self._find(entries, supersedes)
                if old["status"] != "active":
                    raise ValueError(f"条目 {supersedes} 已是 {old['status']}，不能再次被替代")
                version = old["version"] + 1
                old_group = old.get("source_group")
                if old_group is not None:
                    if source_group not in (None, old_group):
                        raise ValueError(f"条目 {supersedes} 来自群 {old_group}，纠正时不能改来源群")
                    source_group = old_group
            person_urn, person_ref, person_unresolved = self._resolve_link(
                "Person", about_person, about_person_ref, old
            )
            project_urn, project_ref, project_unresolved = self._resolve_link(
                "Project", about_project, about_project_ref, old
            )
            entry = {
                "id": uuid.uuid4().hex[:12],
                "kind": kind,
                "content": content.strip(),
                "source": source.strip(),
                "source_group": source_group,
                "created_at": utc_now_iso(),
                "version": version,
                "status": "active",
                "supersedes": supersedes,
                "superseded_by": None,
                "about_person": person_urn,
                "about_project": project_urn,
                "about_person_ref": person_ref,
                "about_project_ref": project_ref,
                "about_person_unresolved": person_unresolved,
                "about_project_unresolved": project_unresolved,
            }
            if proposal_id is not None:
                entry["proposal_id"] = proposal_id
            if old is not None:
                old["status"] = "superseded"
                old["superseded_by"] = entry["id"]
            entries.append(entry)
            self._save(entries)
            return entry

    def withdraw_proposal(self, proposal_id: str) -> None:
        """批准中途中断、已写入的条目，提议改为拒绝时撤回：标记 withdrawn，不删除。"""
        with file_lock(self.path):
            entries = self._load()
            for entry in entries:
                if entry.get("proposal_id") == proposal_id and entry["status"] == "active":
                    entry["status"] = "withdrawn"
                    self._save(entries)

    def withdraw(self, entry_id: str) -> dict:
        """撤回一条，不再使用：标记 withdrawn，不删除。已撤回的原样返回。"""
        with file_lock(self.path):
            entries = self._load()
            entry = self._find(entries, entry_id)
            if entry["status"] not in ("active", "withdrawn"):
                raise ValueError(f"条目 {entry_id} 已是 {entry['status']}，请撤回现行的那一版")
            entry["status"] = "withdrawn"
            self._save(entries)
            return entry

    def correct(
        self,
        entry_id: str,
        new_content: str,
        source: str,
        about_person: str | None = None,
        about_project: str | None = None,
        about_person_ref: str | None = None,
        about_project_ref: str | None = None,
    ) -> dict:
        """纠正一条记忆：新增新版本，旧条目标记 superseded。
        本体关联不传则继承旧条目，传了则改挂。"""
        entries = self._load()
        old = self._find(entries, entry_id)
        return self.add(
            old["kind"],
            new_content,
            source,
            supersedes=entry_id,
            about_person=about_person,
            about_project=about_project,
            about_person_ref=about_person_ref,
            about_project_ref=about_project_ref,
        )

    @staticmethod
    def _find(entries: list[dict], entry_id: str) -> dict:
        for entry in entries:
            if entry["id"] == entry_id:
                return entry
        raise KeyError(f"记忆条目不存在: {entry_id}")

    def list(self, kind: str | None = None, include_superseded: bool = False) -> list[dict]:
        entries = self._load()
        result = []
        for entry in entries:
            if kind is not None and entry["kind"] != kind:
                continue
            if not include_superseded and entry["status"] != "active":
                continue
            result.append(self._with_defaults(entry))
        return result

    def list_for_group(
        self, group_id: str, policy: PermissionPolicy, kind: str | None = None
    ) -> list[dict]:
        """能在 group_id 使用的有效记忆（按来源群、互通设置以及敏感群和外部群的隔离规则过滤）。

        给某个群起草/回复时须用本方法取记忆，不要直接用 list()。
        """
        return [
            entry
            for entry in self.list(kind=kind)
            if policy.can_use_memory_across_groups(entry.get("source_group"), group_id).allowed
        ]

    def split_for_group(
        self, entries: list[dict], group_id: str, policy: PermissionPolicy
    ) -> tuple[list[dict], int]:
        """把条目分成可在 group_id 使用的，和只能报数量的条数。

        旧版本未标来源群、后来纠正时才归入某群的，按后来的群判定：
        否则改归敏感群之后，旧版本的内容仍会露给别的群。旧版本自己的
        标注也要放行：通用记忆改归外部群后，旧版本仍可能是内部信息。
        """
        by_id = {entry["id"]: entry for entry in self._load()}
        visible = []
        for entry in entries:
            source_group, current, seen = entry.get("source_group"), entry, set()
            while source_group is None and current is not None and current["id"] not in seen:
                seen.add(current["id"])
                current = by_id.get(current.get("superseded_by"))
                source_group = current.get("source_group") if current else None
            if all(policy.can_use_memory_across_groups(group, group_id).allowed
                   for group in (entry.get("source_group"), source_group)):
                visible.append(entry)
        return visible, len(entries) - len(visible)

    def recall(
        self,
        about_person: str | None = None,
        about_project: str | None = None,
        kind: str | None = None,
        include_superseded: bool = False,
        for_group: str | None = None,
        policy: PermissionPolicy | None = None,
    ) -> dict:
        """按人/按项目查记忆（本体探针的真实代码路径）。

        默认只报 active；include_superseded=True 才含历史。
        给了 for_group+policy 时，按群隔离规则不能在该群使用的条目
        只计 withheld_count、不露内容（见 split_for_group）。
        两者必须同时给，只给一个抛 ValueError，避免漏传时不隔离。
        身份合并过的旧编号和新编号视为同一个，条目里存的编号不改写；
        别名表有误时抛 ValueError，不返回可能漏掉的结果。
        返回 {"entries": [...], "withheld_count": int}。
        """
        if (for_group is None) != (policy is None):
            raise ValueError("for_group 和 policy 必须同时给，否则无法做群隔离")
        if about_person is not None:
            about_person = validate_link_urn(about_person, "Person")
        if about_project is not None:
            about_project = validate_link_urn(about_project, "Project")
        if about_person is None and about_project is None:
            raise ValueError("recall 至少要给 about_person 或 about_project 之一")
        resolver = self._resolver()
        about_person = resolver.current(about_person, "Person")
        about_project = resolver.current(about_project, "Project")
        entries: list[dict] = []
        withheld = 0
        for entry in self.list(kind=kind, include_superseded=include_superseded):
            if (about_person is not None
                    and resolver.current(entry["about_person"], "Person") != about_person):
                continue
            if (about_project is not None
                    and resolver.current(entry["about_project"], "Project") != about_project):
                continue
            entries.append(entry)
        if policy is not None:
            entries, withheld = self.split_for_group(entries, for_group, policy)
        return {"entries": entries, "withheld_count": withheld}

    def person_names(self) -> set[str]:
        """别名表和条目里提到的人的各种写法，供导出时识别人名。"""
        refs = {entry["about_person_ref"] for entry in self.list(include_superseded=True)} - {None}
        return refs | self._resolver().names("Person")

    def history(self, entry_id: str) -> list[dict]:
        """纠正链：从最旧到最新，含全部版本，什么都不删。
        不做群隔离；给某群看之前先过 split_for_group。

        entry_id 可为条目 id 或本体编号 urn:onto:coworker:MemoryEntry:<id>。
        """
        if entry_id.startswith(_MEMORY_URN_PREFIX):
            entry_id = entry_id[len(_MEMORY_URN_PREFIX):]
        entries = self._load()
        by_id = {entry["id"]: entry for entry in entries}
        current = self._find(entries, entry_id)
        while current.get("supersedes") in by_id:
            current = by_id[current["supersedes"]]
        chain = []
        seen = set()
        while current is not None and current["id"] not in seen:
            seen.add(current["id"])
            chain.append(self._with_defaults(current))
            nxt = current.get("superseded_by")
            current = by_id.get(nxt) if nxt else None
        return chain

    def link_rate(self) -> dict:
        """关联率（验收线 1）：按关系报 linked/should_link 与分母。

        should_link = active 条目中给了编号或原文引用的条数；
        linked = 其中已解析到编号的条数。未解析的不算 linked，
        但留在分母里，不藏。
        """
        result = {}
        active = self.list()
        for field in ("about_person", "about_project"):
            should = [e for e in active if e[field] or e[f"{field}_ref"]]
            linked = [e for e in should if e[field]]
            result[field] = {
                "linked": len(linked),
                "should_link": len(should),
                "rate": (len(linked) / len(should)) if should else None,
            }
        return result
