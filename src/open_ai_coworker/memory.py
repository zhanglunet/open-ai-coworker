"""团队记忆存储（JSON 文件）。

条目 kind: rule（被纠正的规则）/ skill（验证过的方法）/ fact（事实）。
纠正时旧条目标记 superseded 并保留，不删除——记忆要可追溯、可回滚。
source_group 记录来源群；未标注的条目视为全组通用，不受敏感群隔离。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from .audit import utc_now_iso
from .permissions import PermissionPolicy
from .storage import file_lock, write_json

KINDS = ("rule", "skill", "fact")


class MemoryStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._load()  # 尽早发现文件格式错误；不缓存，读写都用局部快照

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("记忆文件格式错误：应为条目列表")
        return data

    def _save(self, entries: list[dict]) -> None:
        write_json(self.path, entries)

    def add(
        self,
        kind: str,
        content: str,
        source: str,
        supersedes: str | None = None,
        source_group: str | None = None,
    ) -> dict:
        """新增条目。替代旧条目时沿用其来源群，不允许改挂到别的群。"""
        if kind not in KINDS:
            raise ValueError(f"kind 必须是 {KINDS} 之一，收到 {kind}")
        if not content.strip():
            raise ValueError("content 不能为空")
        if not source.strip():
            raise ValueError("source（谁纠正/来源）不能为空")
        source_group = (source_group or "").strip() or None
        with file_lock(self.path):
            entries = self._load()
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
            }
            if old is not None:
                old["status"] = "superseded"
                old["superseded_by"] = entry["id"]
            entries.append(entry)
            self._save(entries)
            return entry

    def correct(self, entry_id: str, new_content: str, source: str) -> dict:
        """纠正一条记忆：新增新版本，旧条目标记 superseded。"""
        entries = self._load()
        old = self._find(entries, entry_id)
        return self.add(old["kind"], new_content, source, supersedes=entry_id)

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
            result.append(dict(entry))
        return result

    def list_for_group(
        self, group_id: str, policy: PermissionPolicy, kind: str | None = None
    ) -> list[dict]:
        """能在 group_id 使用的有效记忆（按敏感群隔离规则过滤）。

        给某个群起草/回复时须用本方法取记忆，不要直接用 list()。
        """
        return [
            entry
            for entry in self.list(kind=kind)
            if entry.get("source_group") is None
            or policy.can_use_memory_across_groups(entry["source_group"], group_id).allowed
        ]
