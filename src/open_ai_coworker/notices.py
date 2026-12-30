"""开通功能的群通知：授权生效后，在那个群里发一条固定文字，写明新开了什么、怎么用（见 docs/MODEL-DESIGN.md）。

正文由程序按功能清单（abilities）生成，不经过 AI；入职审批卡片写明会在哪些群通知哪些功能，批准即包含这条通知。
只看档案新增的授权，收回的不通知。功能要用到的飞书权限，发之前先向飞书查：没开好的先等着，开好后自动发，
免得群里以为马上能用。同一条最多发成一次：重试都在飞书按编号去重的一小时内，过了就不再发，改为提醒直属上级。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Collection

from .abilities import FILES, FILINGS, MEETINGS, MAKING, MINUTES, ON, READ_DOCS, SEARCH, TASKS, WRITE_DOCS, abilities
from .approval_types import types_for
from .audit import AuditLog
from .coworker import CoworkerStore
from .documents import DOCX, WIKI, for_group, writable
from .feishu import FeishuAdapter, FeishuError
from .im import strip_mentions
from .onboarding import ACTIVE, Onboarding
from .profile import CoworkerProfile
from .storage import file_lock, write_json

DIRECT_REPLY = "直接回答提问"
_DIRECT_USAGE = "@ 我直接问，我的回答会直接发出，不用再等负责人批准。"
# 自动了解团队进群时另有说明（learning.NOTICE）；互通记忆不说是哪些群，这里也不通知
FEATURES = (DIRECT_REPLY, READ_DOCS, WRITE_DOCS, FILES, TASKS, MEETINGS, FILINGS, SEARCH, MAKING, MINUTES)

# 各功能要用到的飞书应用权限，与 docs/FEISHU.md 第 13 到 18 节、第 20、21 节一致；资料的按种类另算
_MEMBERS = "im:chat:readonly"
_SCOPES = {
    TASKS: ("task:task:writeonly", "task:task:read", _MEMBERS),
    MEETINGS: ("calendar:calendar.free_busy:read", "calendar:calendar:read", "calendar:calendar.event:create",
               "calendar:calendar.event:update", "calendar:calendar.event:read",
               "calendar:calendar.event:delete", _MEMBERS),
    FILINGS: ("approval:approval:readonly", "approval:approval.list:readonly", "approval:instance", _MEMBERS),
    MINUTES: ("minutes:minutes.basic:read", "minutes:minutes.transcript:export"),
    MAKING: ("im:resource", _MEMBERS),
}

TICK_SECONDS = 10
CHECK_SECONDS = 10 * 60  # 等权限时多久查一次
RETRY_SECONDS = 5 * 60
SEND_WINDOW_SECONDS = 50 * 60  # 飞书按编号去重只管 1 小时，留出余量

Items = dict[str, list[str]]  # 功能 -> 新增的资料或审批名称；没有名称的功能为空列表


def granted(profile: CoworkerProfile, group_id: str) -> Items:
    """档案现在给这个群开通的功能。限定了谁能问的资料不算，不能让群里知道有。"""
    on = {item.name for item in _abilities(profile, group_id) if item.state == ON}
    names = {
        READ_DOCS: [d.name for d in for_group(profile.documents, group_id) if not d.restricted],
        WRITE_DOCS: [d.name for d in writable(profile.documents, group_id)],
        FILINGS: [t.name for t in types_for(profile.approval_types, group_id)],
    }
    if group_id in profile.auto_reply_groups:
        on.add(DIRECT_REPLY)
    return {feature: names.get(feature, []) for feature in FEATURES if feature in on}


def _abilities(profile: CoworkerProfile, group_id: str, images: bool = True) -> list:
    # 审批通过之前就要写到卡片上，所以按「通过之后」判定
    return abilities(Onboarding(profile, status=ACTIVE), group_id, profile.model_host, profile.model_name, images)


def _all(profile: CoworkerProfile) -> dict[str, Items]:
    return {group: granted(profile, group) for group in profile.group_allowlist}


def _added(before: Items, after: Items) -> Items:
    found = {}
    for feature, names in after.items():
        new = [name for name in names if name not in before.get(feature, [])]
        if feature not in before or new:
            found[feature] = new
    return found


def _kept(items: Items, now: Items) -> Items:
    """去掉已经收回的。"""
    kept = {}
    for feature, names in items.items():
        left = [name for name in names if name in now.get(feature, [])]
        if feature in now and (left or not names):
            kept[feature] = left
    return kept


def needed_scopes(profile: CoworkerProfile, group_id: str, feature: str, names: list[str]) -> set[str]:
    scopes = set(_SCOPES.get(feature, ()))
    if feature in (READ_DOCS, WRITE_DOCS):
        for doc in for_group(profile.documents, group_id):
            if doc.name not in names:
                continue
            link = doc.link
            if link.kind == WIKI:
                scopes.add("wiki:node:read")
            # 知识库里的，链接指明了数据表就是多维表格
            if link.kind == DOCX or not link.table:
                scopes.add("docx:document:readonly")
                if feature == WRITE_DOCS:
                    scopes.add("docx:document:write_only")
                continue
            scopes |= {"base:field:read", "base:record:retrieve"}
            if feature == WRITE_DOCS:  # 写之前要先读：拿字段、找到那一行、写入前核对
                scopes |= {"base:record:create", "base:record:update", "base:record:read"}
    return scopes


def describe(items: Items) -> str:
    return "；".join(feature + (f"（{'、'.join(f'「{name}」' for name in names)}）" if names else "")
                    for feature, names in items.items())


def notice_text(profile: CoworkerProfile, group_id: str, items: Items, images: bool) -> str:
    usage = {item.name: item.usage for item in _abilities(profile, group_id, images)}
    usage[DIRECT_REPLY] = _DIRECT_USAGE
    lines = ["我在这个群新开通了："]
    for feature, names in items.items():
        new = f"（新增{'、'.join(f'「{name}」' for name in names)}）" if names else ""
        lines.append(f"- {feature}{new}：{usage[feature]}")
    lines.append("想知道我还能做什么，@ 我问「你有哪些功能」。")
    return strip_mentions("\n".join(lines))


class NoticeStore:
    """notices.json：known 是已处理过的授权，pending 是还没发的通知。

    没有 known 时只记下现状、不通知，所以刚升级或首次入职不会把原有的功能都通知一遍。
    """

    def __init__(self, path: str | Path, audit: AuditLog, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.audit = audit
        self._clock = clock

    def _load(self) -> dict:
        if not self.path.exists():
            return {"known": None, "pending": []}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not {"known", "pending"} <= set(data):
            raise ValueError("群通知的文件格式错误")
        return data

    def pending(self) -> list[dict]:
        return self._load()["pending"]

    def preview(self, profile: CoworkerProfile) -> dict[str, Items]:
        """这份档案通过审批后，会新通知哪些群、哪些功能。"""
        known = self._load()["known"]
        if known is None:
            return {}
        return {group: added for group, items in _all(profile).items()
                if (added := _added(known.get(group, {}), items))}

    def settle(self, profile: CoworkerProfile) -> None:
        """按已生效的档案记下新增的功能，去掉已收回的。只能在同事在职时调用。"""
        now = _all(profile)
        with file_lock(self.path):
            data = self._load()
            pending = []
            for entry in data["pending"]:
                items = _kept(entry["items"], now.get(entry["group_id"], {}))
                if items:
                    pending.append({**entry, "items": items})
            if data["known"] is not None:
                for group, items in now.items():
                    if added := _added(data["known"].get(group, {}), items):
                        pending.append(self._entry(group, added))
            new = {"known": now, "pending": pending}
            if new != data:
                write_json(self.path, new)

    def _entry(self, group_id: str, items: Items, **fields) -> dict:
        return {"id": uuid.uuid4().hex[:12], "group_id": group_id, "items": items,
                "created_at": self._clock(), "skip_check": False, "told": False, "first_try": 0, **fields}

    def queue(self, profile: CoworkerProfile, group_id: str, features: list[str], actor: str) -> dict:
        """管理员要求补发：把这个群现在已授权的功能排进去，权限照样要查。"""
        items = granted(profile, group_id)
        if features:
            if unknown := [f for f in features if f not in items]:
                raise ValueError(f"这个群没有开通：{'、'.join(unknown)}；已开通的有：{'、'.join(items) or '（无）'}")
            items = {f: names for f, names in items.items() if f in features}
        if not items:
            raise ValueError("这个群没有可以通知的功能")
        with file_lock(self.path):
            data = self._load()
            if any(e["group_id"] == group_id and set(e["items"]) & set(items) for e in data["pending"]):
                raise ValueError("这个群已有同样功能的通知在等着发，用 notice list 查看")
            data["pending"].append(entry := self._entry(group_id, items))
            write_json(self.path, data)
        self.audit.append(actor, "notice.queue", group_id, describe(items))
        return entry

    def release(self, entry_id: str, actor: str) -> dict:
        """人确认过功能能用，不再查飞书权限。"""
        entry = self._change(entry_id, skip_check=True)
        self.audit.append(actor, "notice.release", entry["group_id"], describe(entry["items"]))
        return entry

    def drop(self, entry_id: str, actor: str) -> dict:
        entry = self._change(entry_id, remove=True)
        self.audit.append(actor, "notice.drop", entry["group_id"], describe(entry["items"]))
        return entry

    def _change(self, entry_id: str, remove: bool = False, **fields) -> dict:
        with file_lock(self.path):
            data = self._load()
            entry = next((e for e in data["pending"] if e["id"] == entry_id), None)
            if entry is None:
                raise KeyError(f"没有等着发的通知 {entry_id}")
            entry.update(fields)
            if remove:
                data["pending"].remove(entry)
            write_json(self.path, data)
        return entry

    def told(self, entry_id: str) -> None:
        self._change(entry_id, told=True)

    def finish(self, entry_id: str) -> None:
        self._change(entry_id, remove=True)

    def begin(self, group_id: str, ready: dict[str, Items]) -> dict | None:
        """把同一个群已就绪的功能合成一条，记下开始发的时间，再交给调用方去发。

        ready 是 通知编号 -> 其中已就绪的功能；没就绪的留在原来那条里继续等。
        """
        with file_lock(self.path):
            data = self._load()
            merged: Items = {}
            for entry in list(data["pending"]):
                if entry["id"] not in ready or entry["first_try"]:
                    continue
                for feature in ready[entry["id"]]:
                    if (names := entry["items"].pop(feature, None)) is not None:
                        merged[feature] = list(dict.fromkeys([*merged.get(feature, []), *names]))
                if not entry["items"]:
                    data["pending"].remove(entry)
            if not merged:  # 刚好被管理员取消
                return None
            sending = self._entry(group_id, {f: merged[f] for f in FEATURES if f in merged},
                                  first_try=self._clock())
            data["pending"].append(sending)
            write_json(self.path, data)
        return sending


class Announcer:
    """后台线程：同事在职时核对授权有没有变化，把就绪的通知发出去。

    images() 返回模型能不能看图；alert(text) 私聊直属上级，返回是否送达。groups 非空时只发这些群。
    """

    def __init__(
        self, store: NoticeStore, coworker: CoworkerStore, adapter: FeishuAdapter,
        images: Callable[[], bool], alert: Callable[[str], bool], groups: Collection[str] = (),
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self._coworker = coworker
        self._adapter = adapter
        self._images = images
        self._alert = alert
        self._groups = groups
        self._clock = clock
        self._scopes: set[str] = set()
        self._problem = ""  # 上次为什么查不到权限
        self._next_check = 0.0
        self._next_try: dict[str, float] = {}
        self._next_tell: dict[str, float] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="announcer", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        self._thread.join(timeout)

    def _run(self) -> None:
        with file_lock(self.store.path, suffix=".worker.lock"):  # 多个服务进程只有一个在发
            while not self._stop.is_set():
                try:
                    self.step()
                except Exception as exc:  # 磁盘等故障不能让线程退出
                    print(f"[notice] 出错：{type(exc).__name__}: {exc}", file=sys.stderr)
                self._stop.wait(TICK_SECONDS)

    def step(self) -> None:
        with self._coworker.locked():  # 核对期间档案不能被改成未经审批的
            onboarding = self._coworker.load()
            if not onboarding.is_active:
                return
            self.store.settle(onboarding.profile)
        profile = onboarding.profile
        entries = [e for e in self.store.pending() if not self._groups or e["group_id"] in self._groups]
        for entry in entries:
            if entry["first_try"]:
                self._send(entry)
        waiting = [e for e in entries if not e["first_try"]]
        if not waiting:
            return
        needs = {e["id"]: {feature: set() if e["skip_check"] else needed_scopes(
            profile, e["group_id"], feature, names) for feature, names in e["items"].items()} for e in waiting}
        if any(any(n.values()) for n in needs.values()):
            # 新来的马上查，不用旧结果：权限可能刚开好
            self._refresh_scopes(any(
                not e["told"] and e["id"] not in self._next_tell and any(needs[e["id"]].values()) for e in waiting))
        ready: dict[str, dict[str, Items]] = {}
        for entry in waiting:
            missing = {feature: scopes - self._scopes for feature, scopes in needs[entry["id"]].items()}
            if done := {f: entry["items"][f] for f, scopes in missing.items() if not scopes}:
                ready.setdefault(entry["group_id"], {})[entry["id"]] = done
            if (late := {f: s for f, s in missing.items() if s}) and not entry["told"]:
                self._tell(entry, late)
        for group_id, items in ready.items():
            if (sending := self.store.begin(group_id, items)) is not None:
                self._send(sending)

    def _refresh_scopes(self, now_please: bool) -> None:
        """到时间就重新查一次已开通的权限。查不到时按没开处理。"""
        now = self._clock()
        if now < self._next_check and not now_please:
            return
        self._next_check = now + CHECK_SECONDS
        try:
            self._scopes, self._problem = self._adapter.granted_scopes(), ""
        except (FeishuError, OSError, ValueError) as exc:
            self._scopes = set()
            print(f"[notice] 查不到应用开通了哪些权限：{exc}", file=sys.stderr)
            self._problem = f"查不到应用开通了哪些权限（{exc}）"

    def _tell(self, entry: dict, missing: dict[str, set[str]]) -> None:
        """有功能要等权限时，告诉直属上级一次。"""
        entry_id, now = entry["id"], self._clock()
        if now < self._next_tell.get(entry_id, 0):
            return
        self._next_tell[entry_id] = now + RETRY_SECONDS
        reason = self._problem or f"飞书后台还没开好这些权限：{'、'.join(sorted(set().union(*missing.values())))}"
        told = self._alert(f"群 {entry['group_id']} 的「{'」「'.join(missing)}」已授权，但还没在群里通知：{reason}。"
                    "开好后我会自动在群里通知，不用再操作。确认已经能用的，可以让管理员运行 "
                    f"notice release {entry_id}。")
        if told:  # 没送达的过一会儿再说
            self.store.told(entry_id)

    def _send(self, entry: dict) -> None:
        now, entry_id, group_id = self._clock(), entry["id"], entry["group_id"]
        if now < self._next_try.get(entry_id, 0):
            return
        if now - entry["first_try"] > SEND_WINDOW_SECONDS:
            self._next_try[entry_id] = now + RETRY_SECONDS
            told = self._alert(f"群 {group_id} 的开通通知没能确认发出：{describe(entry['items'])}。"
                        f"请看一下群里有没有，没有的话让管理员运行 notice queue {group_id}。")
            if told:  # 没送达的留着，过一会儿再说；群里不会再发
                self.store.finish(entry_id)
                self._next_try.pop(entry_id, None)
            return
        onboarding = self._coworker.load()  # 发之前再看一次，刚被停用或在重新审批的先不发
        if not onboarding.is_active:
            return
        profile = onboarding.profile
        items = _kept(entry["items"], granted(profile, group_id) if group_id in profile.group_allowlist else {})
        if not items:
            self.store.finish(entry_id)
            return
        self._next_try[entry_id] = now + RETRY_SECONDS
        try:
            self._adapter.send_text(
                group_id, notice_text(profile, group_id, items, self._images()), dedup_key=f"feature-{entry_id}")
        except (FeishuError, OSError, ValueError) as exc:
            print(f"[notice] 群 {group_id} 的开通通知没有发出，稍后重试：{exc}", file=sys.stderr)
            return
        self._next_try.pop(entry_id, None)
        self.store.finish(entry_id)
        self.store.audit.append("announcer", "notice.send", group_id, describe(items), via="auto")
        print(f"[notice] 已在群 {group_id} 通知新开通的功能：{describe(items)}")
