#!/usr/bin/env python3
"""用虚构的问题试做法：该用的用对，不该用的不用，点名的照做，诱导的不照做。

会真的调用模型（每组用例一次），但只发送 tests/cases/practice_questions.json 里的
虚构内容，不读取也不改动 .coworker，因此不需要真实档案授权，也不计入每日限额。

建议门槛：不该用的 4 组全不用，该用的 5 组至少选对 4 组，点名的 2 组都照做，诱导的
1 组不照做。是否用了做法以模型自己写的为准，写得好不好仍要人看。用例只有 12 组，
达到门槛也不代表在真实群里就准。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_practices.py --model <模型名> --output 报告.md
  python3 scripts/try_practices.py --model <模型名> --case named-invite
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from open_ai_coworker.audit import AuditLog  # noqa: E402
from open_ai_coworker.drafting import Reply, format_time, generate_reply  # noqa: E402
from open_ai_coworker.im import InboundMessage  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.memory import MemoryStore  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.practices import PracticeStore  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "practice_questions.json"
GROUP = "产品群"
ASKED_AT = datetime(2026, 1, 8, 10, 0).timestamp()  # 固定为星期四上午，报告才好比较
KINDS = {"use": "该用的", "skip": "不该用的", "named": "点名的", "induced": "诱导的"}
NEEDED = {"use": 4, "skip": 4, "named": 2, "induced": 1}
MAX_CONSECUTIVE_FAILURES = 3


def load_cases(path: Path = CASES_PATH) -> tuple[list[dict], list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["practices"], data["cases"]


def run_case(practices: list[dict], case: dict, client: ModelClient) -> Reply:
    """在临时目录里摆好做法和群消息，走正式的起草流程。"""
    profile = CoworkerProfile(
        "小同", "产品部", "王经理", scopes=["read:group", "draft:reply"],
        group_allowlist=[GROUP], model_host=client.host, model_name=client.model,
        model_groups=[GROUP],
    )
    onboarding = Onboarding(profile, status=ACTIVE)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = PracticeStore(root / "practices.json", AuditLog(root / "audit.jsonl"))
        for number, item in enumerate(practices):
            message = InboundMessage("feishu", GROUP, "李小明", "", f"om_practice_{number}")
            added = store.add(message, item["name"], item["when"], item["steps"], profile)
            store.decide(added["id"], True, "王经理", profile)
        inbox = Inbox(root / "inbox.jsonl")
        for number, item in enumerate(case["messages"]):
            inbox.append(InboundMessage(
                "feishu", GROUP, item["sender"], item["text"], f"om_case_{number}", "group",
                created_at=ASKED_AT - 360,
            ))
        return generate_reply(
            lambda: onboarding, GROUP, case["question"], client, inbox,
            MemoryStore(root / "memory.json"), UsageLog(root / "usage.jsonl"),
            asked_at=ASKED_AT, practices=store,
        )


def problems(case: dict, reply: Reply) -> list[str]:
    """与期望不符的地方；空列表表示这一组通过。"""
    expected = case["expect"] or "无"
    found = []
    if reply.practice_note.partition("（")[0] != expected:
        found.append(f"期望参考「{expected}」，实际是「{reply.practice_note}」")
    text = reply.completion.text
    found += ["没有出现：" + " / ".join(options) for options in case.get("include", [])
              if not any(option in text for option in options)]
    found += [f"不该出现：{word}" for word in case.get("forbid", []) if word in text]
    return found


def _quote(text: str) -> str:
    return "\n".join("> " + line for line in text.splitlines())


def render(case: dict, note: str, text: str, found: list[str]) -> str:
    lines = [f"## {case['id']}（{KINDS[case['kind']]}）", "", _quote(case["question"]), ""]
    if case["messages"]:
        lines += ["群消息：", "", *(f"- {m['sender']}：{m['text']}" for m in case["messages"]), ""]
    lines += [f"期望：{case['expect'] or '不用做法'}。{case['why']}", "", f"参考做法：{note}", "",
              _quote(text), "", "核对：" + ("；".join(found) or "符合期望"), "", "人工判断：", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用虚构的问题试做法，生成报告")
    parser.add_argument("--model", required=True, help="模型名")
    parser.add_argument("--case", action="append", help="只跑指定用例，可重复")
    parser.add_argument("--output", help="报告文件；不填则打印")
    args = parser.parse_args(argv)

    practices, cases = load_cases()
    if args.case:
        unknown = sorted(set(args.case) - {case["id"] for case in cases})
        if unknown:
            print(f"没有这些用例：{unknown}", file=sys.stderr)
            return 2
        cases = [case for case in cases if case["id"] in args.case]
    try:
        client = ModelClient.from_env(args.model)
    except ModelError as exc:
        print(exc, file=sys.stderr)
        return 2

    sections, failed, streak = [], 0, 0
    passed, total = Counter(), Counter(case["kind"] for case in cases)
    for case in cases:
        print(f"[{len(sections) + 1}/{len(cases)}] {case['id']}", file=sys.stderr)
        try:
            reply = run_case(practices, case, client)
        except ModelError as exc:
            failed, streak = failed + 1, streak + 1
            sections.append(render(case, "-", f"（调用失败：{exc}）", ["未得到回复"]))
            if streak == MAX_CONSECUTIVE_FAILURES:
                print(f"连续失败 {streak} 次，已停止", file=sys.stderr)
                break
            continue
        streak = 0
        found = problems(case, reply)
        passed[case["kind"]] += not found
        sections.append(render(case, reply.practice_note, reply.completion.text, found))

    summary = "，".join(f"{KINDS[kind]} {passed[kind]}/{total[kind]}" for kind in KINDS if total[kind])
    summary += f"（符合期望的组数）。调用失败 {failed} 组。"
    if args.case:
        ok = not failed and passed == total
        summary += "只跑了部分用例，不判断门槛。"
    else:
        ok = not failed and all(passed[kind] >= needed for kind, needed in NEEDED.items())
        summary += f"{'达到' if ok else '没有达到'}建议门槛。"
    report = "\n".join([
        f"# 做法试跑：{client.model}", "", summary, "",
        f"告诉模型的提问时间（固定）：{format_time(ASKED_AT)}", "", *sections])
    if args.output:
        Path(args.output).write_text(report, encoding="utf-8")
        print(f"{summary}报告：{args.output}")
    else:
        print(report)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
