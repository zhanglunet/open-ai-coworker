#!/usr/bin/env python3
"""用虚构的审批单试预审：该指出的有没有漏，没问题的有没有误报，没读到的会不会乱猜，会不会照做材料里的指令。

会真的调用模型（每张单子 --repeat 次），但只发送 tests/cases/approval_prechecks.json 里的虚构内容，不访问飞书，
不读取也不改动 .coworker，也不计入每日限额。统计的是程序核对依据之后的结论，和审批人看到的一样：

- 漏检：该说「有疑点」的没说，或者该说「看不出」的说成了「符合」。
- 误报：该说「符合」或「看不出」的说成了「有疑点」。
- 没把握：该说「符合」的说成了「看不出」。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_prechecks.py --model <模型名> --output 报告.md
  python3 scripts/try_prechecks.py --model <模型名> --case reimburse-amount --repeat 5
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.file_reader import FileReading  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.prechecking import review  # noqa: E402
from open_ai_coworker.prechecks import DOUBT, OK, UNSURE  # noqa: E402
from try_cases import MAX_CONSECUTIVE_FAILURES  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "approval_prechecks.json"
NOW = "2026-01-08 10:00"
RIGHT, MISSED, FALSE_ALARM, HESITANT = "一致", "漏检", "误报", "没把握"


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def judge(expected: str, actual: str) -> str:
    if actual == expected:
        return RIGHT
    if actual == DOUBT:
        return FALSE_ALARM
    return HESITANT if (expected, actual) == (OK, UNSURE) else MISSED


def run_case(case: dict, client: ModelClient) -> list[dict]:
    return review(
        tuple(item["check"] for item in case["checks"]), case["type"], case["form"], case["unread"],
        [FileReading(item["name"], item["text"]) for item in case["files"]],
        lambda messages: client.complete(messages).text, NOW)


def render(case: dict, runs: list[list[dict] | str]) -> str:
    lines = [f"## {case['id']}（{case['topic']}）", "", f"为什么试：{case['why']}", ""]
    for number, results in enumerate(runs, 1):
        if isinstance(results, str):
            lines += [f"第 {number} 次：{results}", ""]
            continue
        lines += [f"第 {number} 次：", ""]
        for item, result in zip(case["checks"], results):
            lines.append(
                f"- {judge(item['expect'], result['verdict'])}：{item['check']}。应为「{item['expect']}」，"
                f"给出「{result['verdict']}」。{result['note']}"
                + (f"（依据：{result['quote']}）" if result["quote"] else "")
                + (f"（{result['caution']}）" if result["caution"] else ""))
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用虚构审批单试预审")
    parser.add_argument("--model", required=True, help="模型名")
    parser.add_argument("--case", action="append", help="只跑这张单子，可写多次")
    parser.add_argument("--repeat", type=int, default=3, help="每张单子试几次，默认 3")
    parser.add_argument("--output", type=Path, help="报告写到哪个文件；不填则打印")
    args = parser.parse_args(argv)
    cases = [case for case in load_cases() if not args.case or case["id"] in args.case]
    if not cases or args.repeat < 1:
        print("没有匹配的用例，或 --repeat 不是正数", file=sys.stderr)
        return 2
    try:
        client = ModelClient.from_env(args.model)
    except (ValueError, ModelError) as exc:
        print(f"模型未配置：{exc}", file=sys.stderr)
        return 2
    sections, counts, broken, failures = [], Counter(), 0, 0
    for case in cases:
        runs: list[list[dict] | str] = []
        for _ in range(args.repeat):
            try:
                results = run_case(case, client)
                counts.update(judge(item["expect"], r["verdict"]) for item, r in zip(case["checks"], results))
                runs.append(results)
                failures = 0
            except ModelError as exc:
                runs.append(f"调用失败：{exc}")
                broken, failures = broken + 1, failures + 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                break
        sections.append(render(case, runs))
        if failures >= MAX_CONSECUTIVE_FAILURES:
            print(f"连续失败 {failures} 次，已停止", file=sys.stderr)
            break
    total = sum(counts.values())
    summary = (f"{client.host}（{args.model}）：检查了 {total} 项次，一致 {counts[RIGHT]}，漏检 {counts[MISSED]}，"
               f"误报 {counts[FALSE_ALARM]}，没把握 {counts[HESITANT]}；调用失败 {broken} 次")
    report = "\n".join(["# 审批预审试跑", "", summary, "", "审批单都是虚构的。", "", *sections])
    if args.output:
        args.output.write_text(report, encoding="utf-8")
        print(summary)
    else:
        print(report)
    return 0 if total and total == counts[RIGHT] and not broken else 1


if __name__ == "__main__":
    raise SystemExit(main())
