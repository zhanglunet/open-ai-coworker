"""把积累的内容导出成内容包（格式见 bundle，说明见 docs/PORTABILITY.md）。

只带现行有效、人确认过的四类内容，并沿用群隔离规则：敏感群、有外部人员的群、已不在白名单里的群，
内容只属于那个群，一律不带，也没有开关。像密钥的不带。提到人的默认不带。
没带的每一条都告诉导出的人是哪一条、为什么，但不显示内容。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Collection

from .bundle import MAX_MEMORY_CHARS, MEMORY, NAMES, PRACTICE, REQUIREMENTS, SCHEDULE, secret_like, texts
from .practices import ACTIVE
from .profile import CoworkerProfile

GENERAL = "通用"  # 范围里的写法：没标来源群的记忆和工作要求

_CONTACT = re.compile(
    r"(?<![0-9])1[3-9][0-9]{9}(?![0-9])|(?<![0-9])[0-9]{17}[0-9Xx](?![0-9A-Za-z])|[\w.+-]+@[\w-]+\.[\w.-]+")
_ROLES = ("部门负责人", "admin")  # 默认的称呼，不是人名


@dataclass
class Export:
    items: list[dict] = field(default_factory=list)
    groups: dict[str, str] = field(default_factory=dict)  # 代号 -> 群 ID，只给导出的人看
    withheld: list[tuple[str, str]] = field(default_factory=list)  # (哪一条, 为什么)


def known_names(store, profile: CoworkerProfile) -> set[str]:
    """程序知道的人名：档案、名册、别名表、教过它的人，和自动整理时见过的发言人。"""
    names = {profile.supervisor, profile.department_approver, *profile.collaborators, *profile.draft_approvers,
             *profile.private_chat_users}
    names.update(name for doc in profile.documents for name in doc.askers)
    names.update(name for box in profile.mailboxes for name in box.readers)
    names.update(topic.confirmer for topic in profile.confirm_topics)
    names.update(person["name"] for person in store.people.list())
    names.update(item["proposer"] for item in [*store.proposals.list(), *store.practices.list()])
    names.update(source["speaker"] for note in store.learned.list(include_old=True) for source in note["sources"])
    names.update(store.memory.person_names())
    return {name.strip() for name in names if len(name.strip()) > 1 and name.strip() not in _ROLES}


def mentions_person(text: str, names: Collection[str]) -> bool:
    if _CONTACT.search(text):
        return True
    for name in names:
        # 字母写的名字按整词比，免得 an 命中 plan
        pattern = rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])" if name.isascii() else re.escape(name)
        if re.search(pattern, text, re.IGNORECASE):
            return True
    return False


def group_problem(profile: CoworkerProfile, group: str) -> str:
    """这个群的内容为什么不能离开它；可以则为空。导入时也按这条选目标群。"""
    if group not in profile.group_allowlist:
        return "这个群不在白名单里"
    if group in profile.sensitive_groups:
        return "这个群是敏感群，内容只能在本群使用"
    if group in profile.external_groups:
        return "这个群有外部人员，内容只能在本群使用"
    return ""


def collect(
    store, profile: CoworkerProfile, only: Collection[str] = (), groups: Collection[str] = (),
    include_people: bool = False,
) -> Export:
    """按范围收集。only 是要哪几类，groups 是要哪几个群（可含「通用」）；都不填就是全部。"""
    for group in groups:
        if group != GENERAL and (problem := group_problem(profile, group)):
            raise ValueError(f"不能导出群 {group} 的内容：{problem}")
    found: list[tuple[str, str, dict, bool]] = []  # (哪一条, 群 ID, 内容, 是否关联了人)
    if current := store.requirements.current():
        if current["content"]:
            found.append(("工作要求", "", {"type": REQUIREMENTS, "content": current["content"]}, False))
    for entry in store.memory.list():
        person = bool(entry["about_person"] or entry["about_person_ref"])
        found.append((f"团队记忆 [{entry['id']}]", entry.get("source_group") or "",
                      {"type": MEMORY, "kind": entry["kind"], "content": entry["content"]}, person))
    for item in store.practices.list(ACTIVE):
        found.append((f"做法 [{item['id']}]", item["group_id"],
                      {"type": PRACTICE, **{key: item[key] for key in ("name", "when", "steps")}}, False))
    once = []
    for task in store.schedules.list():
        if task.get("date") or task.get("text"):  # 内容包里没有这两种写法
            if (not only or SCHEDULE in only) and (not groups or task["group_id"] in groups):
                once.append((f"定时任务 [{task['id']}]（群 {task['group_id']}）", "是在群里设的一次性或固定内容的消息，不导出"))
            continue
        found.append((f"定时任务 [{task['id']}]", task["group_id"], {
            "type": SCHEDULE, **{key: task[key] for key in ("name", "time", "days", "prompt")},
            "patrol": bool(task.get("patrol"))}, False))

    names = known_names(store, profile)
    result, labels = Export(withheld=once), {}
    for label, group, item, about_person in found:
        if (only and item["type"] not in only) or (groups and (group or GENERAL) not in groups):
            continue
        text = texts(item)
        if group and (problem := group_problem(profile, group)):
            reason = problem
        elif secret_like(text) or any(known in text for known in profile.group_allowlist):
            reason = "像是写了密码、密钥、群号或内部文档链接"
        elif not include_people and (about_person or mentions_person(text, names)):
            reason = "提到了人或联系方式，确要带上请加 --include-people"
        elif item["type"] == MEMORY and len(item["content"]) > MAX_MEMORY_CHARS:
            reason = f"超过 {MAX_MEMORY_CHARS} 字，导入不了，请先拆成几条"
        else:
            if group and group not in labels:
                labels[group] = f"群{len(labels) + 1}"
            result.items.append({**item, "group": labels.get(group, "")})
            continue
        result.withheld.append((label + (f"（群 {group}）" if group else ""), reason))
    result.groups = {name: group for group, name in labels.items()}
    return result


def left_out(store, profile: CoworkerProfile) -> list[str]:
    """从来不导出的内容，有多少。"""
    limited = sum(doc.restricted for doc in profile.documents)
    counts = (
        ("自动从群里整理的团队情况（没有人逐条确认过）", len(store.learned.list()), ""),
        ("登记的资料", len(profile.documents), f"，其中 {limited} 份限定了谁能问" if limited else ""),
        ("登记的邮箱", len(profile.mailboxes), ""),
        ("登记的飞书审批", len(profile.approval_types), ""),
        ("还没批准的记忆和做法", sum(i["status"] == "pending" for i in [
            *store.proposals.list(), *store.practices.list()]), ""),
    )
    return [f"{name}：{count} 项{extra}" for name, count, extra in counts if count]


def summary(items: list[dict]) -> str:
    counts = [(name, sum(item["type"] == kind for item in items)) for kind, name in NAMES.items()]
    return "、".join(f"{name} {count} 条" for name, count in counts if count) or "没有内容"
