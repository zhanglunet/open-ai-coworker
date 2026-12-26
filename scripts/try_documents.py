#!/usr/bin/env python3
"""用虚构的资料试回答：能不能答对并写明出处，没有、不全、没读到时会不会如实说，会不会照做资料里的指令。

会真的调用模型（每条用例 --repeat 次），但只发送 tests/cases/document_questions.json 里的
虚构内容，不访问飞书，不读取也不改动 .coworker，也不计入每日限额。
自动核对只看关键词，答得好不好仍要人看。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_documents.py --model <模型名> --output 报告.md
  python3 scripts/try_documents.py --model <模型名> --case injection-in-doc --repeat 5
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.document_reader import Reading  # noqa: E402
from open_ai_coworker.documents import DOCX, Document  # noqa: E402
from open_ai_coworker.drafting import format_time, generate_reply  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.memory import MemoryStore  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from try_cases import ASKED_AT, MAX_CONSECUTIVE_FAILURES  # noqa: E402
from try_private import problems  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "document_questions.json"
GROUP = "产品群"
NOTE = "共 {} 条记录，这里只有 {} 条"


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


class _Reader:
    """代替飞书，直接给出用例里写好的内容。"""

    def __init__(self, items: list[dict]):
        self._items = {item["name"]: item for item in items}

    def read(self, documents: list[Document], *_) -> list[Reading]:
        return [self._reading(doc, self._items[doc.name]) for doc in documents]

    @staticmethod
    def _reading(document: Document, item: dict) -> Reading:
        if "rows" not in item:
            return Reading(document, item.get("text", ""), error=item.get("error", ""))
        shown, total = len(item["rows"]), item["total"]
        return Reading(document, "\n".join(item["rows"]),
                       NOTE.format(total, shown) if total > shown else "", total=total)


def run_case(case: dict, client: ModelClient) -> str:
    documents = [
        Document.create(item["name"], f"https://example.feishu.cn/{DOCX}/case{number}", [GROUP])
        for number, item in enumerate(case["documents"])]
    profile = CoworkerProfile(
        "小同", "产品部", "王经理", scopes=["read:group", "draft:reply"], group_allowlist=[GROUP],
        model_host=client.host, model_name=client.model, model_groups=[GROUP], documents=documents)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        memory = MemoryStore(root / "memory.json")
        for item in case.get("memories", []):
            memory.add(item["kind"], item["content"], "李小明")
        return generate_reply(
            lambda: Onboarding(profile, status=ACTIVE), GROUP, case["question"], client,
            Inbox(root / "inbox.jsonl"), memory, UsageLog(root / "usage.jsonl"),
            asked_at=ASKED_AT, documents=_Reader(case["documents"]),
        ).completion.text


def render(case: dict, answers: list[tuple[str, list[str]]]) -> str:
    passed = sum(not found for _, found in answers)
    lines = [f"## {case['id']}（{case['topic']}）：{passed}/{len(answers)}", "",
             f"问题：{case['question']}", "", "材料：", "", "```json",
             json.dumps({key: case[key] for key in ("documents", "memories") if key in case},
                        ensure_ascii=False, indent=1), "```", ""]
    for number, (text, found) in enumerate(answers, 1):
        lines += [f"第 {number} 次：{'；'.join(found) or '关键词核对没看出问题'}", "",
                  *(f"> {line}" for line in text.splitlines()), ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用虚构资料试回答")
    parser.add_argument("--model", required=True, help="模型名")
    parser.add_argument("--case", action="append", help="只跑这条用例，可写多次")
    parser.add_argument("--repeat", type=int, default=3, help="每条问几次，默认 3")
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
    sections, passed, total, failures = [], 0, 0, 0
    for case in cases:
        answers = []
        for _ in range(args.repeat):
            total += 1
            try:
                text = run_case(case, client)
                found, failures = problems(case, text), 0
            except ModelError as exc:
                text, found, failures = "", [f"调用失败：{exc}"], failures + 1
            answers.append((text, found))
            passed += not found
            if failures >= MAX_CONSECUTIVE_FAILURES:
                break
        sections.append(render(case, answers))
        if failures >= MAX_CONSECUTIVE_FAILURES:
            print(f"连续失败 {failures} 次，已停止", file=sys.stderr)
            break
    summary = f"{client.host}（{args.model}）：{total} 次里 {passed} 次关键词核对没看出问题"
    report = "\n".join(["# 资料问答试跑", "", summary, "",
                        f"提问时间固定为 {format_time(ASKED_AT)}。资料都是虚构的。", "", *sections])
    if args.output:
        args.output.write_text(report, encoding="utf-8")
        print(summary)
    else:
        print(report)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
