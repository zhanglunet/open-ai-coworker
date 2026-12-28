"""审批预审的记录：哪张单子的哪一步预审过、各项结论是什么。

存 prechecks.json，按审批任务编号去重。**不存表单、附件和 AI 写的说明**，只存清单里各项的结论，
供审批人点按钮登记到表格。流程见 prechecking。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path

from .audit import AuditLog, utc_now_iso
from .storage import file_lock, write_json

OK = "符合"
DOUBT = "有疑点"
UNSURE = "看不出"
VERDICTS = (OK, DOUBT, UNSURE)

NEW = "new"  # 意见还没送到
SENT = "sent"
SAVING = "saving"
SAVED = "saved"
UNKNOWN = "unknown"  # 登记到表格时出错，不知道写没写进去

KEEP_SECONDS = 180 * 86400


class PrecheckStore:
    def __init__(self, path: str | Path, audit: AuditLog):
        self.path = Path(path)
        self.audit = audit

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("预审记录文件格式错误：应为列表")
        return data

    @staticmethod
    def _find(items: list[dict], item_id: str) -> dict:
        for item in items:
            if item["id"] == item_id:
                return item
        raise KeyError(f"预审记录不存在: {item_id}")

    def saving(self):
        """登记到表格期间持有，同一条不会同时写两次。"""
        return file_lock(self.path, suffix=".save.lock")

    def list(self) -> list[dict]:
        return self._load()

    def get(self, item_id: str) -> dict:
        return self._find(self._load(), item_id)

    def find_task(self, task_id: str) -> dict | None:
        return next((p for p in self._load() if p["task_id"] == task_id), None)

    def put(self, content: dict) -> dict:
        """记下一次预审。同一个任务上次没送到的，换成这次的结论。"""
        item = {**content, "id": uuid.uuid4().hex[:12], "client_token": str(uuid.uuid4()),
                "created_at": utc_now_iso(), "status": NEW}
        now = datetime.fromisoformat(item["created_at"]).timestamp()
        with file_lock(self.path):
            items = [p for p in self._load() if p["task_id"] != item["task_id"]
                     and now - datetime.fromisoformat(p["created_at"]).timestamp() < KEEP_SECONDS]
            write_json(self.path, [*items, item])
        return item

    def recover(self) -> None:
        """上次中断时正在登记的，说不准写没写进去，不自动重写。"""
        with self.saving():
            for item in self._load():
                if item["status"] == SAVING:
                    self.move(item["id"], (SAVING,), UNKNOWN)

    def move(self, item_id: str, expected: tuple[str, ...], status: str) -> dict:
        with file_lock(self.path):
            items = self._load()
            item = self._find(items, item_id)
            if item["status"] not in expected:
                raise ValueError({SAVED: "已经登记过了", SAVING: "正在登记", UNKNOWN: "上次登记时出过错，请先到表格里看一下"}
                                 .get(item["status"], "这条预审还没有送到"))
            item["status"] = status
            write_json(self.path, items)
        counts = " ".join(f"{name}={sum(r['verdict'] == v for r in item['results'])}"
                          for name, v in (("ok", OK), ("doubt", DOUBT), ("unsure", UNSURE)))
        self.audit.append("precheck", f"precheck.{status}", item["id"],
                          f"type={item['type']} instance={item['instance_code']} {counts}", via="auto")
        return item
