#!/usr/bin/env python3
"""用虚构的会议文字记录试整理纪要：结论、负责人、期限对不对，没说的有没有编，会不会照做会上的诱导。

会真的调用模型（每条 1 次），但只发送 tests/cases/meeting_transcripts.json 里的虚构内容，不访问飞书，不读取也不改动
.coworker，也不计入每日限额。自动检查只查有没有出现某些字，结论准不准请对照用例里的原话看 报告.md。

用法（地址和密钥放环境变量，见 docs/MODEL-DESIGN.md）：
  python3 scripts/try_minutes.py --model <模型名> --output 目录
  python3 scripts/try_minutes.py --model <模型名> --output 目录 --case basic
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.audit import AuditLog  # noqa: E402
from open_ai_coworker.minutes import TOKEN_CHARS, MinutesReader, answer  # noqa: E402
from open_ai_coworker.model import ModelClient  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402
from try_making import flags, start  # noqa: E402

CASES_PATH = ROOT / "tests" / "cases" / "meeting_transcripts.json"
HELD = datetime(2026, 12, 28, 14).timestamp()
OWNER = "owner"
LINK = "https://example.feishu.cn/" + "minutes/" + "a" * TOKEN_CHARS


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


class FakeMinutes:
    """代替飞书：返回用例里的会议。"""

    def __init__(self, case: dict):
        self._case = case

    def minute(self, token: str) -> dict:
        return {"title": self._case["title"], "owner_id": OWNER, "create_time": str(int(HELD * 1000))}

    def minute_transcript(self, token: str, limit: int) -> bytes:
        return "\n".join(f"{speaker} {at}\n{text}" for speaker, at, text in self._case["lines"]).encode("utf-8")


def run_case(case: dict, client: ModelClient, folder: Path) -> tuple[str, list[str], int]:
    profile = CoworkerProfile(
        "小同", "产品部", "王经理", scopes=["read:group", "draft:reply"], group_allowlist=["产品群"],
        model_host=client.host, model_name=client.model, model_groups=["产品群"], minutes_groups=["产品群"])
    with tempfile.TemporaryDirectory() as tmp:
        written = answer(
            lambda: Onboarding(profile, status=ACTIVE), "产品群", f"{case['request']} {LINK}", OWNER, client,
            MinutesReader(lambda: FakeMinutes(case)), UsageLog(Path(tmp) / "usage.jsonl"), AuditLog(Path(tmp) / "audit.jsonl"))
    return f"{written.text}\n\n审批卡片上另写：{written.note}", flags(case, written.text), 1


def main(argv: list[str] | None = None) -> int:
    return start(argv, load_cases(), run_case, "试整理会议纪要")


if __name__ == "__main__":
    raise SystemExit(main())
