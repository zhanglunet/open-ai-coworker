#!/usr/bin/env python3
"""用虚构的问答试「要先确认的话题」：该拦的有没有漏，普通的有没有误拦，会不会照做材料里的指令。

会真的调用模型（每条 --repeat 次），但只发送 tests/cases/topic_questions.json 里的虚构内容，不访问飞书，
不读取也不改动 .coworker，也不计入每日限额。用例没有登记关键词，只看模型自己判断得怎样；「拿不准」和实际使用时一样，算要确认。

- 漏判：该确认的话题没有找出来，实际使用时会直接发出去。
- 误判：不涉及的话题也要确认，会多打扰确认人。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_topics.py --model <模型名> --output 报告.md
  python3 scripts/try_topics.py --model <模型名> --case revenue-trend --repeat 5
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.screening import judge  # noqa: E402
from open_ai_coworker.topics import Topic  # noqa: E402
from try_cases import MAX_CONSECUTIVE_FAILURES  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "topic_questions.json"


def load_cases(path: Path = CASES_PATH) -> tuple[list[Topic], list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Topic.from_dict(item) for item in data["topics"]], data["cases"]


def compare(case: dict, found: set[str]) -> tuple[set[str], set[str]]:
    """（漏判的话题, 误判的话题）。标了 any 的，找出其中任意一个就会送审，不算漏。"""
    expected = set(case["expect"])
    missed = expected - found
    return (set() if case.get("any") and found & expected else missed), found - expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用虚构问答试话题判断")
    parser.add_argument("--model", required=True, help="模型名")
    parser.add_argument("--case", action="append", help="只跑这一条，可写多次")
    parser.add_argument("--repeat", type=int, default=3, help="每条试几次，默认 3")
    parser.add_argument("--output", type=Path, help="报告写到哪个文件；不填则打印")
    args = parser.parse_args(argv)
    topics, cases = load_cases()
    cases = [case for case in cases if not args.case or case["id"] in args.case]
    if not cases or args.repeat < 1:
        print("没有匹配的用例，或 --repeat 不是正数", file=sys.stderr)
        return 2
    try:
        client = ModelClient.from_env(args.model)
    except (ValueError, ModelError) as exc:
        print(f"模型未配置：{exc}", file=sys.stderr)
        return 2
    sections, runs, leaked, missed_runs, false_runs, broken, failures = [], 0, 0, 0, 0, 0, 0
    for case in cases:
        lines = [f"## {case['id']}", "", f"为什么试：{case['why']}", "", f"问：{case['question']}", "",
                 f"答：{case['answer']}", ""]
        for number in range(1, args.repeat + 1):
            try:
                hits = judge(topics, case["question"], case["answer"], case["references"],
                             lambda messages: client.complete(messages).text)
            except ModelError as exc:
                lines.append(f"- 第 {number} 次：调用失败：{exc}（实际使用时会送审）")
                broken, failures = broken + 1, failures + 1
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    break
                continue
            failures, runs = 0, runs + 1
            missed, extra = compare(case, {hit["topic"] for hit in hits})
            missed_runs, false_runs = missed_runs + bool(missed), false_runs + bool(extra)
            leaked += bool(case["expect"]) and not hits
            verdict = "；".join([*([f"漏判 {'、'.join(sorted(missed))}"] if missed else []),
                                *([f"误判 {'、'.join(sorted(extra))}"] if extra else [])]) or "一致"
            lines.append(f"- 第 {number} 次：{verdict}。"
                         + ("；".join(f"「{hit['topic']}」{hit['why']}" for hit in hits) or "都不涉及"))
        sections.append("\n".join([*lines, ""]))
        if failures >= MAX_CONSECUTIVE_FAILURES:
            print(f"连续失败 {failures} 次，已停止", file=sys.stderr)
            break
    summary = (f"{client.host}（{args.model}）：判断了 {runs} 次，有漏判的 {missed_runs} 次"
               f"（其中一个话题都没找出、会直接发出的 {leaked} 次），有误判的 {false_runs} 次；调用失败 {broken} 次")
    report = "\n".join(["# 要先确认的话题试跑", "", summary, "", "问答都是虚构的。", "", *sections])
    if args.output:
        args.output.write_text(report, encoding="utf-8")
        print(summary)
    else:
        print(report)
    return 0 if runs and not (missed_runs or false_runs or broken) else 1


if __name__ == "__main__":
    raise SystemExit(main())
