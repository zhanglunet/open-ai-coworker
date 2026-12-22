"""命令行入口。

数据目录默认 ./.coworker，可用 --data-dir 指定。目录内文件：
coworker.json（档案+入职状态）、memory.json、drafts.json、audit.jsonl。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .audit import AuditLog
from .drafts import DraftQueue
from .memory import KINDS, MemoryStore
from .onboarding import DRAFT, InvalidTransition, Onboarding
from .profile import CoworkerProfile

DEFAULT_DATA_DIR = "./.coworker"


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


class Store:
    """数据目录内的全部状态文件。"""

    def __init__(self, data_dir: str):
        self.dir = Path(data_dir)
        self.coworker_file = self.dir / "coworker.json"
        self.audit = AuditLog(self.dir / "audit.jsonl")
        self.memory = MemoryStore(self.dir / "memory.json")
        self.drafts = DraftQueue(self.dir / "drafts.json", audit=self.audit)

    def load_onboarding(self) -> Onboarding:
        if not self.coworker_file.exists():
            raise SystemExit("尚未初始化：先运行 init 建档案")
        data = json.loads(self.coworker_file.read_text(encoding="utf-8"))
        profile = CoworkerProfile.from_dict(data["profile"])
        return Onboarding(profile, audit=self.audit, status=data.get("status", DRAFT))

    def save_onboarding(self, onboarding: Onboarding) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {"profile": onboarding.profile.to_dict(), "status": onboarding.status}
        self.coworker_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def cmd_init(store: Store, args: argparse.Namespace) -> int:
    if store.coworker_file.exists() and not args.force:
        print("档案已存在；确要覆盖请加 --force", file=sys.stderr)
        return 1
    profile = CoworkerProfile(
        name=args.name,
        department=args.department,
        supervisor=args.supervisor,
        collaborators=_split(args.collaborators),
        scopes=_split(args.scopes),
        group_allowlist=_split(args.groups),
        sensitive_groups=_split(args.sensitive_groups),
    )
    onboarding = Onboarding(profile, audit=store.audit)
    store.save_onboarding(onboarding)
    store.audit.append(args.actor, "coworker.init", profile.name,
                       f"department={profile.department} supervisor={profile.supervisor}")
    print(f"已建档案：{profile.name}（{profile.department}，直属上级 {profile.supervisor}），状态 draft")
    return 0


def cmd_onboard(store: Store, args: argparse.Namespace) -> int:
    onboarding = store.load_onboarding()
    action = args.onboard_action.replace("-", "_")
    try:
        status = getattr(onboarding, action)(args.actor)
    except (InvalidTransition, ValueError) as exc:
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    store.save_onboarding(onboarding)
    print(f"{onboarding.profile.name} 状态 -> {status}")
    return 0


def cmd_memory(store: Store, args: argparse.Namespace) -> int:
    if args.memory_action == "add":
        try:
            entry = store.memory.add(args.kind, args.content, args.source,
                                     supersedes=args.supersedes)
        except (ValueError, KeyError) as exc:
            print(f"记忆写入失败：{exc}", file=sys.stderr)
            return 1
        store.audit.append(args.source, "memory.add", entry["id"],
                           f"kind={entry['kind']} version={entry['version']}")
        print(f"已记入团队记忆 [{entry['id']}] {entry['kind']} v{entry['version']}：{entry['content']}")
        return 0
    entries = store.memory.list(kind=args.kind, include_superseded=args.all)
    if not entries:
        print("（暂无团队记忆）")
    for entry in entries:
        print(f"[{entry['id']}] {entry['kind']} v{entry['version']} "
              f"({entry['status']}, 来源 {entry['source']}) {entry['content']}")
    return 0


def cmd_draft(store: Store, args: argparse.Namespace) -> int:
    if args.draft_action == "add":
        draft = store.drafts.add(args.content, args.group, args.by)
        print(f"草稿已入队 [{draft['id']}] pending，等待人工确认（本期不自动发送）")
        return 0
    if args.draft_action == "list":
        drafts = store.drafts.list(status=args.status)
        if not drafts:
            print("（暂无草稿）")
        for draft in drafts:
            print(f"[{draft['id']}] {draft['status']} group={draft['group_id']} "
                  f"by={draft['created_by']} {draft['content']}")
        return 0
    try:
        if args.draft_action == "approve":
            draft = store.drafts.approve(args.draft_id, args.by)
            print(f"草稿 [{draft['id']}] 已批准 -> sendable（本期仅标记，未发送到飞书）")
        else:
            draft = store.drafts.reject(args.draft_id, args.by)
            print(f"草稿 [{draft['id']}] 已拒绝")
    except (ValueError, KeyError) as exc:
        print(f"裁决失败：{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_audit(store: Store, args: argparse.Namespace) -> int:
    entries = store.audit.tail(args.n)
    if not entries:
        print("（审计日志为空）")
    for entry in entries:
        print(f"{entry['timestamp']} {entry['actor']} {entry['action']} "
              f"target={entry['target']} {entry['detail']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="open-ai-coworker", description="开源 AI 同事")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="数据目录（默认 ./.coworker）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="建 AI 同事档案")
    p_init.add_argument("--name", required=True)
    p_init.add_argument("--department", required=True)
    p_init.add_argument("--supervisor", required=True, help="直属上级")
    p_init.add_argument("--collaborators", default="", help="可协作同事，逗号分隔")
    p_init.add_argument("--scopes", default="read:group,draft:reply", help="能力范围，逗号分隔")
    p_init.add_argument("--groups", default="", help="群白名单 ID，逗号分隔")
    p_init.add_argument("--sensitive-groups", default="", help="敏感群 ID，逗号分隔（须在白名单内）")
    p_init.add_argument("--actor", default="admin", help="操作人")
    p_init.add_argument("--force", action="store_true", help="覆盖已有档案")
    p_init.set_defaults(func=cmd_init)

    p_onboard = sub.add_parser("onboard", help="入职审批")
    p_onboard.add_argument(
        "onboard_action",
        choices=["submit", "approve-supervisor", "approve-department", "suspend", "reinstate"],
    )
    p_onboard.add_argument("--actor", required=True, help="操作人（上级审批须为直属上级本人）")
    p_onboard.set_defaults(func=cmd_onboard)

    p_memory = sub.add_parser("memory", help="团队记忆")
    mem_sub = p_memory.add_subparsers(dest="memory_action", required=True)
    p_mem_add = mem_sub.add_parser("add")
    p_mem_add.add_argument("--kind", choices=list(KINDS), required=True)
    p_mem_add.add_argument("--content", required=True)
    p_mem_add.add_argument("--source", required=True, help="谁纠正/来源")
    p_mem_add.add_argument("--supersedes", default=None, help="被替代的旧条目 ID")
    p_mem_list = mem_sub.add_parser("list")
    p_mem_list.add_argument("--kind", choices=list(KINDS), default=None)
    p_mem_list.add_argument("--all", action="store_true", help="含已被替代条目")
    p_memory.set_defaults(func=cmd_memory)

    p_draft = sub.add_parser("draft", help="回复草稿队列（人工确认后才 sendable）")
    draft_sub = p_draft.add_subparsers(dest="draft_action", required=True)
    p_draft_add = draft_sub.add_parser("add")
    p_draft_add.add_argument("--group", required=True)
    p_draft_add.add_argument("--content", required=True)
    p_draft_add.add_argument("--by", required=True, help="起草人（通常是 AI 同事名）")
    p_draft_list = draft_sub.add_parser("list")
    p_draft_list.add_argument("--status", choices=["pending", "sendable", "rejected"], default=None)
    for verb in ("approve", "reject"):
        p = draft_sub.add_parser(verb)
        p.add_argument("draft_id")
        p.add_argument("--by", required=True, help="裁决人")
    p_draft.set_defaults(func=cmd_draft)

    p_audit = sub.add_parser("audit", help="审计日志")
    audit_sub = p_audit.add_subparsers(dest="audit_action", required=True)
    p_tail = audit_sub.add_parser("tail")
    p_tail.add_argument("-n", type=int, default=20)
    p_audit.set_defaults(func=cmd_audit)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = Store(args.data_dir)
    return args.func(store, args)


if __name__ == "__main__":
    raise SystemExit(main())
