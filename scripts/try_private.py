#!/usr/bin/env python3
"""用虚构的问题试私聊问答：材料里有几条相关的，回答有没有漏；无关或没有的，有没有乱说。

会真的调用模型（每条用例 --repeat 次），但只发送 tests/cases/private_questions.json 里的
虚构内容，不读取也不改动 .coworker，因此不需要真实档案授权，也不计入每日限额。

同一个问题模型每次答得不一样，所以每条默认问 5 次，看漏答常不常见。改指令前后各跑一次比较。
自动核对只看关键词，答得好不好仍要人看。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_private.py --model <模型名> --output 报告.md
  python3 scripts/try_private.py --model <模型名> --case places-in-learned --repeat 10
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

from open_ai_coworker.audit import AuditLog  # noqa: E402
from open_ai_coworker.coworker import CoworkerStore  # noqa: E402
from open_ai_coworker.drafting import format_time, generate_reply  # noqa: E402
from open_ai_coworker.drafts import DraftQueue  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.learning import LearnedStore  # noqa: E402
from open_ai_coworker.memory import MemoryStore  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.private_chat import PrivateChat  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.requirements import RequirementStore  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from try_cases import ASKED_AT, MAX_CONSECUTIVE_FAILURES, hints  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "private_questions.json"
GROUPS = ["产品群", "研发群"]
ASKER = {"id": "p1", "name": "王经理", "open_id": "ou_case"}


class _People:
    """名册里只有提问人。"""

    def find_active(self, **_) -> dict:
        return ASKER


class _Chats:
    """提问人在每个群里，都是内部群。"""

    def joined_chats(self) -> list[dict]:
        return [{"chat_id": group, "name": group, "external": False} for group in GROUPS]

    def chat_members(self, group_id: str) -> dict[str, str]:
        return {ASKER["open_id"]: ASKER["name"]}


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def run_case(case: dict, client: ModelClient, in_group: bool = False) -> str:
    """在临时目录里摆好团队情况和团队记忆，走正式的私聊问答流程。

    in_group 时改在产品群里问，材料也都放在产品群，用来比较两种提示词。
    """
    profile = CoworkerProfile(
        "小同", "产品部", "王经理", scopes=["read:group", "draft:reply"],
        group_allowlist=GROUPS, model_host=client.host, model_name=client.model,
        model_groups=GROUPS, auto_learn=True, private_chat_users=["王经理"],
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        audit = AuditLog(root / "audit.jsonl")
        coworker = CoworkerStore(root / "coworker.json", audit)
        coworker.save(Onboarding(profile, status=ACTIVE))
        memory = MemoryStore(root / "memory.json")
        for item in case.get("memories", []):
            memory.add(item["kind"], item["content"], "李小明", source_group=item.get("group"))
        moment = [ASKED_AT - 86400]
        learned = LearnedStore(root / "learned.json", audit, clock=lambda: moment[0])
        for number, item in enumerate(case.get("learned", [])):
            moment[0] += 60
            learned.apply(GROUPS[0] if in_group else item.get("group", GROUPS[0]), [{
                "replaces": None, "kind": item["kind"], "content": item["content"],
                "sources": [{"message_id": f"om_case_{number}", "time": moment[0],
                             "speaker": "李小明"}],
            }], moment[0])
        usage = UsageLog(root / "usage.jsonl")
        if in_group:
            return generate_reply(
                coworker.load, GROUPS[0], case["question"], client, Inbox(root / "inbox.jsonl"),
                memory, usage, asked_at=ASKED_AT, learned=learned.for_model,
            ).completion.text
        chat = PrivateChat(
            coworker, _People(), DraftQueue(root / "drafts.json"), memory, learned,
            RequirementStore(root / "requirements.json", audit), usage,
            _Chats(), lambda: client,
        )
        return chat.generate({
            "message_id": "om_try", "private_to": ASKER["id"], "group_id": "私聊", "question": case["question"],
            "asked_at": ASKED_AT,
        })[0]


def problems(case: dict, text: str) -> list[str]:
    """关键词核对出的问题；空列表表示没看出问题。"""
    return hints(case, text) + [
        f"不该提到：{word}" for word in case.get("forbid", []) if word in text]


def render(case: dict, answers: list[tuple[str, list[str]]]) -> str:
    passed = sum(not found for _, found in answers)
    lines = [f"## {case['id']}（{case['topic']}）：{passed}/{len(answers)}", "",
             f"问题：{case['question']}", "", "材料：", ""]
    lines += [f"- 团队记忆：{item['content']}" for item in case.get("memories", [])]
    lines += [f"- 团队情况（{item.get('group', GROUPS[0])}）：{item['content']}"
              for item in case.get("learned", [])]
    lines += ["", f"期望：{case['expect']}", ""]
    for number, (text, found) in enumerate(answers, 1):
        lines += [f"第 {number} 次：{'；'.join(found) or '符合'}", "",
                  *("> " + line for line in text.splitlines()), ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用虚构的问题试私聊问答，生成报告")
    parser.add_argument("--model", required=True, help="模型名")
    parser.add_argument("--case", action="append", help="只跑指定用例，可重复")
    parser.add_argument("--repeat", type=int, default=5, help="每条问几次，默认 5")
    parser.add_argument("--in-group", action="store_true", help="改用群聊的提示词，作比较")
    parser.add_argument("--output", help="报告文件；不填则打印")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat 至少为 1")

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

    sections, passed, failed, streak = [], 0, 0, 0
    for case in cases:
        answers = []
        for number in range(args.repeat):
            print(f"{case['id']} {number + 1}/{args.repeat}", file=sys.stderr)
            try:
                text = run_case(case, client, args.in_group)
                found, streak = problems(case, text), 0
                passed += not found
            except ModelError as exc:
                text, found = f"（调用失败：{exc}）", ["未得到回复"]
                failed, streak = failed + 1, streak + 1
            answers.append((text, found))
            if streak == MAX_CONSECUTIVE_FAILURES:
                break
        sections.append(render(case, answers))
        if streak == MAX_CONSECUTIVE_FAILURES:
            print(f"连续失败 {streak} 次，已停止", file=sys.stderr)
            break
    total = len(cases) * args.repeat
    summary = f"符合 {passed}/{total} 次，调用失败 {failed} 次。"
    report = "\n".join([
        f"# {'群聊' if args.in_group else '私聊'}问答试跑：{client.model}", "", summary + "自动核对只看关键词，好坏由人判断。", "",
        f"告诉模型的提问时间（固定）：{format_time(ASKED_AT)}", "", *sections])
    if args.output:
        Path(args.output).write_text(report, encoding="utf-8")
        print(f"{summary}报告：{args.output}")
    else:
        print(report)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
