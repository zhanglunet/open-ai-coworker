#!/usr/bin/env python3
"""用虚构的群聊试巡检：模型能否找出该提醒的事，又不误报。

会真的调用模型（每组用例一次），但只发送 tests/cases/patrol_chats.json 里的
虚构内容，不读取也不改动 .coworker，因此不需要真实档案授权，也不计入每日限额。

建议门槛：不该提醒的几组全部不提醒，该提醒的至少找出七成。用例只有 15 组，
达到门槛也不代表在真实群里就准，仍须用 patrol try 在真实群里试跑。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_patrol.py --model <模型名> --output 报告.md
  python3 scripts/try_patrol.py --model <模型名> --case only-will-check
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from open_ai_coworker.drafting import format_time  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.patrol import PatrolResult, run_patrol  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "patrol_chats.json"
GROUP = "产品群"
NOW = datetime(2026, 1, 8, 16, 30).timestamp()  # 固定为星期四下午，报告才好比较
MIN_RECALL = 0.7
MAX_CONSECUTIVE_FAILURES = 3


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def _records(case: dict) -> str:
    """直接写成收件箱格式：收到时间要与虚构的发送时间一致。"""
    lines = []
    for number, item in enumerate(case["messages"], 1):
        sent = NOW - item["hours_ago"] * 3600
        lines.append(json.dumps({
            "received_at": datetime.fromtimestamp(sent, timezone.utc).isoformat(),
            "created_at": sent, "platform": "feishu", "chat_id": GROUP, "chat_type": "group",
            "sender_id": item["sender"], "sender_type": "user", "text": item["text"],
            "message_id": f"om_{number}", "message_type": item.get("type", "text"),
            "reply_to": f"om_{item['reply_to']}" if "reply_to" in item else "", "mentions": [],
        }, ensure_ascii=False))
    return "\n".join(lines) + "\n"


def run_case(case: dict, client: ModelClient) -> tuple[list[int], PatrolResult]:
    """走正式的巡检流程，返回提醒的消息编号和完整结果。"""
    onboarding = Onboarding(CoworkerProfile(
        "小同", "产品部", "王经理", scopes=["read:group", "draft:reply"],
        group_allowlist=[GROUP], model_host=client.host, model_name=client.model,
        model_groups=[GROUP], patrol_groups=[GROUP],
    ), status=ACTIVE)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "inbox.jsonl"
        path.write_text(_records(case), encoding="utf-8")
        result = run_patrol(lambda: onboarding, GROUP, client, Inbox(path),
                            UsageLog(Path(tmp) / "usage.jsonl"), now=NOW)
    return [int(finding.message_id.removeprefix("om_")) for finding in result.findings], result


def render(case: dict, verdict: str, dropped: list[tuple[str, str]]) -> str:
    lines = [f"## {case['id']}（{case['topic']}）", ""]
    for number, item in enumerate(case["messages"], 1):
        target = f"，回复第 {item['reply_to']} 条" if "reply_to" in item else ""
        when = format_time(NOW - item["hours_ago"] * 3600)
        lines.append(f"{number}. {item['sender']}（{when}{target}）：{item['text'] or '（图片）'}")
    expected = "、".join(map(str, case["expect"])) or "不提醒"
    lines += ["", f"期望：{expected}。{case['why']}", "", f"结果：{verdict}"]
    lines += [f"- 模型列出但被程序去掉：{text}（{reason}）" for text, reason in dropped]
    return "\n".join([*lines, ""])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用虚构的群聊试巡检，生成报告")
    parser.add_argument("--model", required=True, help="模型名")
    parser.add_argument("--case", action="append", help="只跑指定用例，可重复")
    parser.add_argument("--output", help="报告文件；不填则打印")
    args = parser.parse_args(argv)

    cases = load_cases()
    if args.case:
        unknown = sorted(set(args.case) - {case["id"] for case in cases})
        if unknown:
            print(f"没有这些用例：{unknown}", file=sys.stderr)
            return 2
        cases = [case for case in cases if case["id"] in args.case]
    try:
        client = ModelClient.from_env(args.model, background=True)
    except ModelError as exc:
        print(exc, file=sys.stderr)
        return 2

    sections, failed, streak = [], 0, 0
    quiet = alarms = wanted = hits = extra = 0
    for case in cases:
        print(f"[{len(sections) + 1}/{len(cases)}] {case['id']}", file=sys.stderr)
        expected = set(case["expect"])
        try:
            numbers, result = run_case(case, client)
        except ModelError as exc:
            failed, streak = failed + 1, streak + 1
            sections.append(render(case, f"调用失败：{exc}", []))
            if streak == MAX_CONSECUTIVE_FAILURES:
                print(f"连续失败 {streak} 次，已停止", file=sys.stderr)
                break
            continue
        streak = 0
        if expected:
            wanted += len(expected)
            hits += len(expected & set(numbers))
            extra += len(set(numbers) - expected)
        else:
            quiet += 1
            alarms += bool(numbers)
        verdict = "、".join(map(str, numbers)) or "不提醒"
        verdict += "，符合期望" if set(numbers) == expected else "，**与期望不同**"
        sections.append(render(case, verdict, result.dropped))

    passed = (not failed and len(sections) == len(cases) and not alarms
              and hits >= wanted * MIN_RECALL)
    summary = (f"不该提醒的 {quiet} 组：误报 {alarms} 组。该提醒的 {wanted} 条：找出 {hits} 条，"
               f"另外多提 {extra} 条。调用失败 {failed} 组。"
               f"{'达到' if passed else '没有达到'}建议门槛（不误报，且至少找出七成）。")
    report = "\n".join([
        f"# 巡检试跑：{client.model}", "", summary, "",
        f"巡检时间（固定）：{format_time(NOW)}", "", *sections])
    if args.output:
        Path(args.output).write_text(report, encoding="utf-8")
        print(f"{summary}报告：{args.output}")
    else:
        print(report)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
