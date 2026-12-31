"""导入内容包：先和现有内容比对，列成清单，直属上级批准后才写入（格式见 bundle，说明见 docs/PORTABILITY.md）。

文件可能是别人改过的，也可能来自别的产品，所以按不可信的内容处理：批准前不写入任何地方，也不发给模型；
卡片上写出全文；批准时重新比对，情况变了就作废。不带来任何授权：目标群须已在档案里，
定时任务须已有相应授权，而且导入后是暂停的。

一个文件太长时分成几批，每批一张卡片。写到一半中断的，再批准一次会接着写，不会写两遍。
"""
from __future__ import annotations

import difflib
import json
import uuid
from pathlib import Path

from .audit import AuditLog, utc_now_iso
from .bundle import MAX_MEMORY_CHARS, KIND_NAMES, MEMORY, NAMES, PRACTICE, REQUIREMENTS, SCHEDULE, clean, secret_like, texts
from .exporting import group_problem, summary
from .im import strip_mentions
from .memory import MemoryStore
from .practices import ACTIVE as PRACTICE_ACTIVE
from .practices import PracticeStore, check_practice
from .profile import CoworkerProfile
from .requirements import MAX_CONTENT_CHARS as MAX_REQUIREMENTS_CHARS
from .requirements import RequirementStore
from .schedules import MAX_NAME_CHARS, MAX_PROMPT_CHARS, ScheduleStore, describe
from .storage import file_lock, write_json

PENDING = "pending"
APPLYING = "applying"  # 已批准，正在写；中断后再批准一次接着写
APPROVED = "approved"
REJECTED = "rejected"
CANCELLED = "cancelled"

NEW = "new"
REPLACE = "replace"
DUPLICATE = "duplicate"
CONFLICT = "conflict"
BLOCKED = "blocked"
STATUS_NAMES = {NEW: "新增", REPLACE: "替换", DUPLICATE: "重复，跳过", CONFLICT: "冲突，跳过", BLOCKED: "不能导入"}

SIMILAR = 0.6  # 两条记忆的文字有这么像，就提醒看看是不是互相矛盾
# 飞书卡片有长度上限（见 feishu.MAX_CARD_BYTES），给标题、按钮和说明留出余地
MAX_BATCH_BYTES = 18 * 1024
MAX_BATCH_ITEMS = 50


class ImportChanged(ValueError):
    """审批人看到的比对结果已经变了。"""


def _plain(text: str) -> str:
    return "".join(text.split())


def item_text(row: dict) -> str:
    """一项的全文，命令行和卡片上都这样显示。"""
    item = row["item"]
    if item["type"] == REQUIREMENTS:
        lines = ["工作要求（整份替换）：", item["content"]]
    elif item["type"] == MEMORY:
        where = f"来源群 {item['group_id']}" if item["group_id"] else "没有来源群，各内部群都能用"
        lines = [f"团队记忆·{KIND_NAMES[item['kind']]}（{where}）：", item["content"]]
    elif item["type"] == PRACTICE:
        lines = [f"做法「{item['name']}」（来源群 {item['group_id']}）", f"什么时候用：{item['when']}",
                 "步骤：", item["steps"]]
    else:
        lines = [f"定时任务「{item['name']}」（发到群 {item['group_id']}，{describe(item)}，导入后是暂停的）",
                 "群内巡检" if item["patrol"] else f"要求：{item['prompt']}"]
    return "\n".join([*lines, *([row["note"]] if row["note"] else [])])


class Imports:
    def __init__(
        self, path: str | Path, audit: AuditLog, memory: MemoryStore, practices: PracticeStore,
        requirements: RequirementStore, schedules: ScheduleStore,
    ):
        self.path = Path(path)
        self.audit = audit
        self.memory = memory
        self.practices = practices
        self.requirements = requirements
        self.schedules = schedules

    def list(self, status: str | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("导入记录文件格式错误：应为列表")
        return [batch for batch in data if status is None or batch["status"] == status]

    @staticmethod
    def _find(batches: list[dict], batch_id: str) -> dict:
        for batch in batches:
            if batch["id"] == batch_id:
                return batch
        raise KeyError(f"没有这一批导入: {batch_id}")

    def get(self, batch_id: str) -> dict:
        return self._find(self.list(), batch_id)

    # ---- 比对 ----

    def plan(
        self, items: list[dict], profile: CoworkerProfile, groups: dict[str, str], replace: bool = False,
    ) -> list[dict]:
        """和现有内容比对，不写入。groups 是代号 -> 群 ID。每项返回 {item, status, note, replaces}。"""
        return self._compare([self._resolve(item, groups) for item in items], profile, replace)

    @staticmethod
    def _resolve(item: dict, groups: dict[str, str]) -> dict:
        """代号换成群 ID；没有指定的留空，并记下代号。"""
        resolved = {key: strip_mentions(clean(value)[0]).strip() if isinstance(value, str) else value
                    for key, value in item.items() if key != "group"}
        label = item["group"]
        return {**resolved, "group_id": groups.get(label, "") if label else "",
                "label": label if label not in groups else ""}

    def _compare(self, items: list[dict], profile: CoworkerProfile, replace: bool) -> list[dict]:
        practices = self.practices.list()
        # 撤回过的也看：不拦，但要让审批人知道
        memories = [entry for entry in self.memory.list(include_superseded=True)
                    if entry["status"] in ("active", "withdrawn")]
        schedules = self.schedules.list()
        rows = []
        for item in items:
            row = {"item": item, "status": NEW, "note": "", "replaces": "", "similar": []}
            rows.append(row)
            try:
                self._check(item, profile)
                if item["type"] == MEMORY:
                    self._compare_memory(row, memories, profile)
                elif item["type"] == PRACTICE:
                    practices = self._compare_practice(row, practices, profile, replace)
                elif item["type"] == SCHEDULE:
                    self._compare_schedule(row, schedules)
                else:
                    self._compare_requirements(row, replace)
            except ValueError as exc:
                row.update(status=BLOCKED, note=str(exc))
        return rows

    @staticmethod
    def _check(item: dict, profile: CoworkerProfile) -> None:
        if item["label"]:
            raise ValueError(f"没有指定「{item['label']}」对应哪个群，请加 --map {item['label']}=群ID")
        group = item["group_id"]
        if group and (problem := group_problem(profile, group)):
            raise ValueError(f"不能导入到群 {group}：{problem}")
        if secret_like(texts(item)):
            raise ValueError("像是写了密码、密钥、群号或内部文档链接")
        if item["type"] == PRACTICE:
            check_practice(item["name"], item["when"], item["steps"])
        elif item["type"] == SCHEDULE:
            if group not in profile.model_groups:
                raise ValueError(f"档案没有授权把群 {group} 的消息发给模型")
            if item["patrol"] and group not in profile.patrol_groups:
                raise ValueError(f"档案没有授权巡检群 {group}")
            if not item["name"] or len(item["name"]) > MAX_NAME_CHARS or len(item["prompt"]) > MAX_PROMPT_CHARS:
                raise ValueError(f"名称不能超过 {MAX_NAME_CHARS} 字，要求不能超过 {MAX_PROMPT_CHARS} 字")
        else:
            limit = MAX_MEMORY_CHARS if item["type"] == MEMORY else MAX_REQUIREMENTS_CHARS
            if not item["content"] or len(item["content"]) > limit:
                raise ValueError(f"内容不能为空，也不能超过 {limit} 字")

    @staticmethod
    def _compare_memory(row: dict, memories: list[dict], profile: CoworkerProfile) -> None:
        item, plain = row["item"], _plain(row["item"]["content"])
        close, withdrawn = [], False
        for old in memories:
            source = old.get("source_group") or ""
            # 只和本群的、通用的比；导入通用的另和各普通群的比，不透露敏感群和外部群里有什么
            if source != item["group_id"] and source and (item["group_id"] or group_problem(profile, source)):
                continue
            old_plain = _plain(old["content"])
            if old.get("status") == "withdrawn":
                withdrawn = withdrawn or plain == old_plain
                continue
            if plain == old_plain and source in ("", item["group_id"]):
                row.update(status=DUPLICATE, note=f"已经有了：[{old['id']}]")
                return
            if (ratio := difflib.SequenceMatcher(None, plain, old_plain).ratio()) >= SIMILAR:
                close.append((ratio, old))
        if close:
            old = max(close, key=lambda pair: pair[0])[1]
            row["note"] = f"注意：和现有的 [{old['id']}] 相近，请看是不是互相矛盾，批准后两条都在：{old['content']}"
            if len(close) > 1:
                row["note"] += f"\n另有 {len(close) - 1} 条也相近"
        if withdrawn:
            row["note"] = "\n".join(filter(None, ["注意：这条以前撤回过，请确认要不要再用", row["note"]]))
        # 批准时据此看有没有新出现的提醒。同一个文件分成几批时，别的批里的写入前后都算同一条，所以记内容
        row["similar"] = [old["content"] for _, old in close] + (["以前撤回过"] if withdrawn else [])
        # 同一个文件里后面的也要和它比
        memories.append({"id": "本次导入", "content": item["content"], "source_group": item["group_id"] or None})

    def _compare_practice(
        self, row: dict, practices: list[dict], profile: CoworkerProfile, replace: bool,
    ) -> list[dict]:
        """返回假设导入后的全部做法，供后面的比对重名和数量上限。"""
        item = row["item"]
        current = next((old for old in practices if old["status"] == PRACTICE_ACTIVE and (
            old["name"], old["group_id"]) == (item["name"], item["group_id"])), None)
        if current is not None:
            if all(_plain(current[key]) == _plain(item[key]) for key in ("when", "steps")):
                row.update(status=DUPLICATE, note="已经有了一样的")
                return practices
            if current.get("imported"):
                raise ValueError("这个文件里有两套同名的做法要放进同一个群，请改名或删掉一套")
            row.update(status=REPLACE if replace else CONFLICT, replaces=current["id"], note="\n".join([
                f"{'批准后替换' if replace else '和现有的不一样，要替换请加 --replace。'}现在的第 {current['version']} 版：",
                f"什么时候用：{current['when']}", current["steps"]]))
            if not replace:
                return practices
        return self.practices.preview(practices, item, profile)

    @staticmethod
    def _compare_schedule(row: dict, schedules: list[dict]) -> None:
        item = row["item"]
        for old in schedules:
            if old["group_id"] != item["group_id"]:
                continue
            same = not old.get("date") and all(old[key] == item[key] for key in ("time", "days", "prompt")) \
                and bool(old.get("patrol")) == item["patrol"]
            if same:
                row.update(status=DUPLICATE, note=f"已经有了一样的：「{old['name']}」")
                return
            if old["name"] == item["name"]:
                row.update(status=CONFLICT, note=f"这个群已有同名但不一样的任务（{describe(old)}），"
                                                 "请先在文件里改名，或用 schedule remove 删掉原来的")
                return
        schedules.append(item)

    def _compare_requirements(self, row: dict, replace: bool) -> None:
        if self.requirements.pending():
            raise ValueError("有一版工作要求在等直属上级确认，请先处理")
        current = self.requirements.current()
        if current is None or not current["content"]:
            return
        if _plain(current["content"]) == _plain(row["item"]["content"]):
            row.update(status=DUPLICATE, note="和现在的一样")
            return
        row.update(status=REPLACE if replace else CONFLICT, replaces=current["id"], note=(
            f"{'批准后替换' if replace else '和现有的不一样，要替换请加 --replace。'}现在的工作要求：\n{current['content']}"))

    # ---- 送审和裁决 ----

    def submit(self, rows: list[dict], source: str, actor: str) -> list[dict]:
        """把要写入的几项存成待批准的一批或几批。"""
        if not actor.strip():
            raise ValueError("操作人不能为空")
        chosen = [row for row in rows if row["status"] in (NEW, REPLACE)]
        if not chosen:
            raise ValueError("没有要导入的内容")
        chunks, size = [[]], 0
        for row in chosen:
            length = len(json.dumps(item_text(row), ensure_ascii=False).encode("utf-8")) + 120
            if chunks[-1] and (size + length > MAX_BATCH_BYTES or len(chunks[-1]) >= MAX_BATCH_ITEMS):
                chunks.append([])
                size = 0
            chunks[-1].append(row)
            size += length
        added = [{
            "id": uuid.uuid4().hex[:12], "source": clean(source)[0][:60], "part": f"{number}/{len(chunks)}", "rows": chunk,
            "created_by": actor.strip(), "created_at": utc_now_iso(), "status": PENDING,
            "decided_by": None, "decided_at": None,
        } for number, chunk in enumerate(chunks, 1)]
        with file_lock(self.path):
            write_json(self.path, [*self.list(), *added])
        for batch in added:
            self.audit.append(actor.strip(), "import.submit", batch["id"],
                              f"part={batch['part']} {summary([row['item'] for row in batch['rows']])}")
        return added

    def check(self, batch: dict, profile: CoworkerProfile) -> None:
        """现在再比对一次，和送审时不一样，或出现了卡片上没有的提醒，就抛 ImportChanged。

        写到一半的只比还没写的，不比提醒：前面已经写入的那几条会引出新的提醒。
        """
        resuming = batch["status"] == APPLYING
        done = batch.get("done", 0)
        rows = batch["rows"][done:]
        now = self._compare([row["item"] for row in rows], profile, replace=True)
        for number, (row, fresh) in enumerate(zip(rows, now)):
            if resuming and number == 0 and self._written(self._key(batch["id"], done + 1), row["item"]["type"]):
                continue  # 写入之后、记下进度之前中断的；别人另外加的一样的不算
            if all(row[key] == fresh[key] for key in ("status", "replaces")) \
                    and (resuming or set(fresh["similar"]) <= set(row["similar"])):
                continue
            what = f"{NAMES[row['item']['type']]}：{fresh['note'] or '比对结果不同'}"
            raise ImportChanged(f"送审之后现有内容或授权有变化（{what}），" + (
                "剩下的没有写入；请用 import cancel 结束这一批，再重新导入" if resuming else "请重新导入"))

    def decide(self, batch_id: str, approved: bool, actor: str, profile: CoworkerProfile, **identity) -> dict:
        """裁决一批；批准就写入。identity 原样写入审计。"""
        if not actor.strip():
            raise ValueError("裁决人不能为空")
        with file_lock(self.path):
            batches = self.list()
            batch = self._find(batches, batch_id)
            if batch["status"] not in (PENDING, APPLYING):
                raise ValueError(f"这一批已是 {batch['status']}，不能再次裁决")
            written = []
            if approved:
                self.check(batch, profile)
                batch["status"] = APPLYING
                write_json(self.path, batches)
                for number, row in enumerate(batch["rows"], 1):
                    if number <= batch.get("done", 0):
                        continue
                    written.append(self._write(self._key(batch_id, number), row, actor, profile, identity))
                    batch["done"] = number
                    write_json(self.path, batches)
            elif batch["status"] == APPLYING:
                raise ValueError("这一批已经批准、写到一半中断了，请再批准一次把它写完；或用 import cancel 结束")
            batch.update(status=APPROVED if approved else REJECTED, decided_by=actor, decided_at=utc_now_iso())
            write_json(self.path, batches)
        self.audit.append(actor, "import.approve" if approved else "import.reject", batch_id,
                          f"written={','.join(written)}" if approved else "", **identity)
        return batch

    @staticmethod
    def _key(batch_id: str, number: int) -> str:
        return f"import-{batch_id}-{number}"

    def _written(self, key: str, kind: str) -> str:
        """这一项已经写入时返回它的编号（写入后又撤回、停用的也算），没有则为空。"""
        entries, name = {
            MEMORY: lambda: (self.memory.list(include_superseded=True), "proposal_id"),
            PRACTICE: lambda: (self.practices.list(), "message_id"),
            SCHEDULE: lambda: (self.schedules.list(), "import_key"),
            REQUIREMENTS: lambda: (self.requirements.list(), "message_id"),
        }[kind]()
        return next((entry["id"] for entry in entries if entry.get(name) == key), "")

    def _write(self, key: str, row: dict, actor: str, profile: CoworkerProfile, identity: dict) -> str:
        """写入一项，返回它的编号。key 相同的只写一次。"""
        item = row["item"]
        if written := self._written(key, item["type"]):
            return written
        if item["type"] == MEMORY:
            return self.memory.add(item["kind"], item["content"], f"导入，{actor} 批准",
                                   source_group=item["group_id"] or None, proposal_id=key)["id"]
        if item["type"] == PRACTICE:
            return self.practices.adopt(key, item, actor, profile)["id"]
        if item["type"] == SCHEDULE:
            return self.schedules.add(
                item["name"], item["group_id"], item["time"], ",".join(map(str, item["days"])), item["prompt"],
                actor, item["patrol"], enabled=False, key=key, **identity)["id"]
        return self.requirements.adopt(key, item["content"], actor, **identity)["id"]

    def cancel(self, batch_id: str, actor: str) -> dict:
        """不导入了。写到一半的，已写入的保留，剩下的不写。"""
        if not actor.strip():
            raise ValueError("操作人不能为空")
        with file_lock(self.path):
            batches = self.list()
            batch = self._find(batches, batch_id)
            if batch["status"] not in (PENDING, APPLYING):
                raise ValueError(f"这一批已是 {batch['status']}，不能取消")
            batch["status"] = CANCELLED
            write_json(self.path, batches)
        self.audit.append(actor, "import.cancel", batch_id, f"written={batch.get('done', 0)}")
        return batch
