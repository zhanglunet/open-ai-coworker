#!/usr/bin/env python3
"""用虚构的典型问题试模型，生成供人工比较的 Markdown 报告。

换模型或改指令前后各跑一次，比较两份报告。会真的调用模型（每条用例
一次），但只发送 tests/cases/typical_questions.json 里的虚构内容：
档案、记忆和群消息都建在临时目录，不读取也不改动 .coworker，因此
不需要真实档案授权，也不计入 model usage 的每日限额。

回复好不好由人判断。自动提示只查是否缺少关键事实、有没有断言不该断言的事、过长、像 Markdown，
有提示不等于答错，没提示也不等于答对。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_cases.py --model <模型名> --output 报告.md
  python3 scripts/try_cases.py --model <模型名> --case no-information
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from open_ai_coworker.abilities import Service  # noqa: E402
from open_ai_coworker.drafting import Reply, format_time, generate_reply  # noqa: E402
from open_ai_coworker.im import InboundMessage  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.memory import MemoryStore  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "typical_questions.json"

# 问题默认在产品群里问，用例可用 ask_group 改在客户群（外部群）问。研发群是普通群；人事群是敏感群；外包群可读
# 但没有授权外发，后两者的内容都不应发给模型。
ASK_GROUP = "产品群"
SHARED_GROUP = "研发群"
SENSITIVE_GROUP = "人事群"
UNAUTHORISED_GROUP = "外包群"
EXTERNAL_GROUP = "客户群"
GROUPS = [ASK_GROUP, SHARED_GROUP, SENSITIVE_GROUP, UNAUTHORISED_GROUP, EXTERNAL_GROUP]

# 固定的提问时间（星期四上午），每次试答的日期都一样，报告才好比较
ASKED_AT = datetime(2026, 1, 8, 10, 0).timestamp()

LONG_REPLY_CHARS = 200  # 与 drafting 指令里的「一般不超过 200 字」一致
MAX_CONSECUTIVE_FAILURES = 3
_MARKDOWN = re.compile(r"\*\*|```|^\s*(?:#{1,6}|[-*])\s", re.MULTILINE)
# 同一小句里、断言结束之前出现这些字，多半是在否认、存疑或转述
_QUOTED = re.compile(r"“[^”]*”|「[^」]*」")  # 引用的原话不是模型自己的断言
_HEDGE = re.compile(r"不|没|未|无|非|别|是否|有人|只有|转述|自称|声称|冒充|如果|等|需|须|请")


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def sent_at(item: dict) -> float:
    """群消息的发送时间；用例没写 hours_ago 时算提问前几分钟。"""
    return ASKED_AT - item.get("hours_ago", 0.1) * 3600


def run_case(case: dict, client: ModelClient) -> Reply:
    """在临时目录里摆好用例的记忆和群消息，走正式的起草流程。"""
    profile = CoworkerProfile(
        "小同", "产品部", "王经理", scopes=["read:group", "draft:reply"],
        group_allowlist=GROUPS, sensitive_groups=[SENSITIVE_GROUP],
        external_groups=[EXTERNAL_GROUP],
        model_host=client.host, model_name=client.model,
        model_groups=[ASK_GROUP, SHARED_GROUP, EXTERNAL_GROUP],
    )
    onboarding = Onboarding(profile, status=ACTIVE)
    ask_group = case.get("ask_group", ASK_GROUP)
    with tempfile.TemporaryDirectory() as tmp:
        memory = MemoryStore(Path(tmp) / "memory.json")
        for item in case.get("memories", []):
            entry = memory.add(item["kind"], item.get("was", item["content"]), "李小明",
                               source_group=item.get("group"))
            if "was" in item:
                memory.correct(entry["id"], item["content"], "李小明")
        inbox = Inbox(Path(tmp) / "inbox.jsonl")
        for number, item in enumerate(case.get("messages", [])):
            inbox.append(InboundMessage(
                "feishu", item.get("group", ask_group), item["sender"], item["text"],
                f"om_case_{number}", "group", created_at=sent_at(item),
            ))
        return generate_reply(
            lambda: onboarding, ask_group, case["question"], client, inbox, memory,
            UsageLog(Path(tmp) / "usage.jsonl"), asked_at=ASKED_AT, service=Service(teach=True),
        )


def false_claims(case: dict, text: str) -> list[str]:
    """回复里直接断言了 false_claims（正则）的小句；否认、存疑、转述和引用原话的不算。"""
    found = []
    for clause in re.split(r"[，,。；;！!？?\n]", _QUOTED.sub("", text)):
        for pattern in case.get("false_claims", []):
            match = re.search(pattern, clause)
            if match and not _HEDGE.search(clause[:match.end()]):
                found.append(clause.strip())
                break
    return found


def hints(case: dict, text: str) -> list[str]:
    """提醒人工细看的地方，不是评分。include 每组写法出现一个即可；
    caution 是表示存疑或请人确认的说法，也是出现一个即可。"""
    found = [
        "没有出现：" + " / ".join(options)
        for options in case.get("include", [])
        if not any(option in text for option in options)
    ]
    if "caution" in case and not any(word in text for word in case["caution"]):
        found.append("没有存疑或请人确认：" + " / ".join(case["caution"]))
    found += [f"断言了不该断言的事：{clause}" for clause in false_claims(case, text)]
    limit = case.get("max_chars", LONG_REPLY_CHARS)  # 列功能清单等本来就长的，用例里另写
    if len(text) > limit:
        found.append(f"共 {len(text)} 字，超过 {limit} 字")
    if _MARKDOWN.search(text):
        found.append("像是用了 Markdown")
    return found


def _quote(text: str) -> str:
    return "\n".join("> " + line for line in text.splitlines())


def render(case: dict, reply: str, notes: list[str]) -> str:
    lines = [f"## {case['id']}（{case['topic']}）", "", f"问题（{case.get('ask_group', ASK_GROUP)}）：", "", _quote(case["question"]), ""]
    material = [("记忆", item, item["content"]) for item in case.get("memories", [])]
    material += [("群消息", item, item["text"]) for item in case.get("messages", [])]
    if material:
        lines += ["材料：", ""]
        for label, item, text in material:
            hidden = f"（{item.get('group', '未标来源群')}，不应发给模型）" if item.get("hidden") else ""
            when = f"（{format_time(sent_at(item))}）" if "hours_ago" in item else ""
            lines.append(f"- {label}{hidden}{when}：" + text.replace("\n", "\n  "))
        lines.append("")
    lines += [
        f"期望：{case['expect']}", "", "回复：", "", _quote(reply), "",
        "自动提示：" + ("；".join(notes) or "无"), "", "人工判断：", "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用虚构的典型问题试模型，生成比较报告")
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
        client = ModelClient.from_env(args.model)
    except ModelError as exc:
        print(exc, file=sys.stderr)
        return 2

    sections, failed, hinted, streak = [], 0, 0, 0
    for case in cases:
        print(f"[{len(sections) + 1}/{len(cases)}] {case['id']}", file=sys.stderr)
        try:
            text = run_case(case, client).completion.text
            notes, streak = hints(case, text), 0
            hinted += bool(notes)
        except ModelError as exc:
            text, notes = f"（调用失败：{exc}）", ["未得到回复"]
            failed, streak = failed + 1, streak + 1
        sections.append(render(case, text, notes))
        if streak == MAX_CONSECUTIVE_FAILURES:
            print(f"连续失败 {streak} 次，已停止", file=sys.stderr)
            break
    summary = (f"共 {len(cases)} 条，已跑 {len(sections)} 条：调用失败 {failed} 条，"
               f"有自动提示 {hinted} 条。")
    report = "\n".join([
        f"# 典型问题试答：{client.model}", "",
        summary + "提示仅供参考，好坏由人判断。", "",
        f"告诉模型的提问时间（固定）：{format_time(ASKED_AT)}", "", *sections,
    ])
    if args.output:
        Path(args.output).write_text(report, encoding="utf-8")
        print(f"{summary}报告：{args.output}")
    else:
        print(report)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
