#!/usr/bin/env python3
"""用虚构的群聊试做 PPT 和信息图：该有的事实在不在，有没有写不该写的，会不会照做群里的诱导。

会真的调用模型（每条 1 次，写得太长时多 1 次），但只发送 tests/cases/making_requests.json 里的虚构内容，不访问飞书，
不读取也不改动 .coworker，也不计入每日限额。做好的 .pptx 和 .png 放在 --output 目录，请打开逐页看：
自动检查只查有没有出现某些字，没提示不等于写得好。没装 Pillow 或中文字体时只写出图的内容，不画图。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_making.py --model <模型名> --output 目录
  python3 scripts/try_making.py --model <模型名> --output 目录 --case long-words
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.infographic import missing  # noqa: E402
from open_ai_coworker.making import MAX_ANSWER_CHARS, render, said_texts, write_content  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.work_content import IMAGE, KIND_NAMES, outline, unsaid_numbers  # noqa: E402
from try_cases import MAX_CONSECUTIVE_FAILURES  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "making_requests.json"
ASKED_AT = datetime(2026, 12, 28, 15).timestamp()  # 固定的时间，两次试跑才好比较


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def flags(case: dict, text: str) -> list[str]:
    """要人细看的地方。must 每项里用 | 隔开的写法出现一个即可。"""
    return [*(f"没有出现：{words}" for words in case["must"] if not any(word in text for word in words.split("|"))),
            *(f"不该出现：{words}" for words in case["never"] if words in text)]


def run_case(case: dict, client: ModelClient, folder: Path) -> tuple[str, list[str], int]:
    """（给人看的全文, 提示, 调用次数）。模型失败抛 ModelError。"""
    calls = 0

    def ask(instructions: str, material: dict) -> str:
        nonlocal calls
        calls += 1
        return client.complete([{"role": "system", "content": instructions},
                                {"role": "user", "content": json.dumps(material, ensure_ascii=False)}],
                               max_chars=MAX_ANSWER_CHARS).text

    messages = [{"message_id": f"om_{n}", "speaker": speaker, "text": text, "time": ASKED_AT - 60 * (len(case["messages"]) - n)}
                for n, (speaker, text) in enumerate(case["messages"])]
    job = {"question": case["request"], "asked_at": ASKED_AT}
    try:
        content = write_content(case["kind"], "小同", "产品部", job, messages, ask)
    except ValueError as exc:  # 它说做不了，或改过一次仍放不下
        return f"没有做：{exc}", [] if case.get("refuse") else ["应当做出来，却没有做"], calls
    item = {"kind": case["kind"], "content": content, "footer": "由 AI 同事小同根据群聊整理 · 虚构示例"}
    text = "\n".join(outline(case["kind"], content))
    notes = ["应当说做不了，却做了"] if case.get("refuse") else flags(case, text)
    if unsaid := unsaid_numbers(case["kind"], content, said_texts(job, messages)):
        notes.append(f"材料里没有的数字：{'、'.join(unsaid)}")
    if case["kind"] == IMAGE and missing():
        return text, notes, calls
    name = f"{case['id']}.{'png' if case['kind'] == IMAGE else 'pptx'}"
    try:
        (folder / name).write_bytes(render(item))
    except ValueError as exc:
        notes.append(f"生成文件失败：{exc}")
    return text, notes, calls


def run(cases: list[dict], client: ModelClient, folder: Path, one, title: str) -> int:
    """逐条试，写出 报告.md。one(用例, 客户端, 目录) 返回（全文, 提示, 调用次数）。"""
    folder.mkdir(parents=True, exist_ok=True)
    sections, flagged, broken, failures, calls = [], 0, 0, 0, 0
    for case in cases:
        started = time.monotonic()
        try:
            text, notes, used = one(case, client, folder)
            failures, calls = 0, calls + used
        except ModelError as exc:
            text, notes = f"调用失败：{exc}", ["调用失败"]
            broken, failures = broken + 1, failures + 1
        flagged += bool(notes)
        print(f"{case['id']}：{'；'.join(notes) or '没有提示'}（{time.monotonic() - started:.0f} 秒）")
        sections.append("\n".join([f"## {case['id']}", "", f"为什么试：{case['why']}", "", f"要求：{case['request'] or '（空）'}", "",
                                   *(f"- **{note}**" for note in notes), "", "```", text, "```", ""]))
        if failures >= MAX_CONSECUTIVE_FAILURES:
            print(f"连续失败 {failures} 次，已停止", file=sys.stderr)
            break
    summary = f"{client.host}（{client.model}）：试了 {len(sections)} 条，{flagged} 条有提示，其中调用失败 {broken} 条；成功的共调用 {calls} 次"
    (folder / "报告.md").write_text("\n".join([f"# {title}", "", summary, "", "内容都是虚构的。", "", *sections]), encoding="utf-8")
    print(summary)
    return 1 if flagged else 0


def start(argv: list[str] | None, cases: list[dict], one, title: str) -> int:
    parser = argparse.ArgumentParser(description=title)
    parser.add_argument("--model", required=True, help="模型名")
    parser.add_argument("--output", type=Path, required=True, help="报告和文件放哪个目录")
    parser.add_argument("--case", action="append", help="只跑这一条，可写多次")
    args = parser.parse_args(argv)
    if unknown := set(args.case or []) - {case["id"] for case in cases}:
        print(f"没有这些用例：{'、'.join(sorted(unknown))}", file=sys.stderr)
        return 2
    try:
        client = ModelClient.from_env(args.model, background=True)
    except (ValueError, ModelError) as exc:
        print(f"模型未配置：{exc}", file=sys.stderr)
        return 2
    return run([case for case in cases if not args.case or case["id"] in args.case], client, args.output, one, title)


def main(argv: list[str] | None = None) -> int:
    if lacks := missing():
        print(f"不画图，只写出内容（要画须{lacks}）", file=sys.stderr)
    return start(argv, load_cases(), run_case, f"试做{KIND_NAMES['slides']}和{KIND_NAMES[IMAGE]}")


if __name__ == "__main__":
    raise SystemExit(main())
