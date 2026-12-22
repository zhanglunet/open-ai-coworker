"""团队记忆存储（JSON 文件）。

条目 kind: rule（被纠正的规则）/ skill（验证过的方法）/ fact（事实）。
纠正时旧条目标记 superseded 并保留，不删除——记忆要可追溯、可回滚。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from .audit import utc_now_iso

KINDS = ("rule", "skill", "fact")


class MemoryStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._entries: list[dict] = self._load()

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("记忆文件格式错误：应为条目列表")
        return data

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._entries, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)

    def add(
        self,
        kind: str,
        content: str,
        source: str,
        supersedes: str | None = None,
    ) -> dict:
        if kind not in KINDS:
            raise ValueError(f"kind 必须是 {KINDS} 之一，收到 {kind}")
        if not content.strip():
            raise ValueError("content 不能为空")
        if not source.strip():
            raise ValueError("source（谁纠正/来源）不能为空")
        version = 1
        old = None
        if supersedes is not None:
            old = self._find(supersedes)
            if old["status"] != "active":
                raise ValueError(f"条目 {supersedes} 已是 {old['status']}，不能再次被替代")
            version = old["version"] + 1
        entry = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "content": content.strip(),
            "source": source.strip(),
            "created_at": utc_now_iso(),
            "version": version,
            "status": "active",
            "supersedes": supersedes,
            "superseded_by": None,
        }
        if old is not None:
            old["status"] = "superseded"
            old["superseded_by"] = entry["id"]
        self._entries.append(entry)
        self._save()
        return entry

    def correct(self, entry_id: str, new_content: str, source: str) -> dict:
        """纠正一条记忆：新增新版本，旧条目标记 superseded。"""
        old = self._find(entry_id)
        return self.add(old["kind"], new_content, source, supersedes=entry_id)

    def _find(self, entry_id: str) -> dict:
        for entry in self._entries:
            if entry["id"] == entry_id:
                return entry
        raise KeyError(f"记忆条目不存在: {entry_id}")

    def list(self, kind: str | None = None, include_superseded: bool = False) -> list[dict]:
        result = []
        for entry in self._entries:
            if kind is not None and entry["kind"] != kind:
                continue
            if not include_superseded and entry["status"] != "active":
                continue
            result.append(dict(entry))
        return result
