"""按 token 和单个群设限、按用途和任务统计、折算金额的单测。群名、单价都是虚构的。"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker.cli import main  # noqa: E402
from open_ai_coworker.model import Completion, ModelClient, ModelError  # noqa: E402
from open_ai_coworker.usage import (  # noqa: E402
    CALLS, DAY, LEARNING, MONTH, PATROL, QUESTION, RATE_NOTICE, SCHEDULE, TOKENS, Limit, Price,
    QuotaExceeded, RateLimited, UsageLog,
)
from test_governance import TempDirCase  # noqa: E402

CLIENT = SimpleNamespace(host="model.example.com", model="m")


class UsageCase(TempDirCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 1, 30, 12).timestamp()

    def log(self, **kwargs) -> UsageLog:
        kwargs = {"daily_limit": 100, "minute_limit": 100, **kwargs}
        return UsageLog(self.dir / "usage.jsonl", clock=lambda: self.now, **kwargs)

    def spend(self, usage, tokens, group="g1", purpose=QUESTION, job="", model="m"):
        client = SimpleNamespace(host="h", model=model)
        with usage.call(group, client, purpose, job) as call:
            call.done(Completion("好", tokens, 0))

    def refused(self, usage, group="g1") -> QuotaExceeded:
        with self.assertRaises(QuotaExceeded) as caught:
            usage.start(group, "h", "m")
        return caught.exception


class LimitTest(UsageCase):
    def test_daily_tokens(self):
        usage = self.log(daily_tokens=100)
        self.spend(usage, 99)
        self.spend(usage, 50, "g2")  # 还没到就放行，这一次可能超出
        error = self.refused(usage)
        self.assertIn("已达上限 100 token", str(error))
        self.assertIn("明天恢复", error.notice)
        self.now += 86400
        usage.start("g1", "h", "m")

    def test_monthly_tokens(self):
        usage = self.log(daily_tokens=10, monthly_tokens=100)
        self.spend(usage, 100)
        self.assertIn("下月恢复", self.refused(usage).notice)  # 两个都到了，说晚恢复的那个
        self.now += 86400  # 31 日
        self.assertIn("下月恢复", self.refused(usage).notice)
        self.now += 86400  # 2 月 1 日
        usage.start("g1", "h", "m")

    def test_single_group(self):
        usage = self.log(group_limits=[Limit(DAY, CALLS, 1, "g1"), Limit(MONTH, TOKENS, 50, "g2")])
        self.spend(usage, 1)
        self.assertIn("该群今天的模型调用已达上限 1 次", str(self.refused(usage)))
        self.spend(usage, 50, "g2")
        self.assertIn("该群本月", str(self.refused(usage, "g2")))
        self.spend(usage, 500, "g3")  # 别的群不受影响

    def test_notice_has_no_group_or_number(self):
        usage = self.log(group_limits=[Limit(DAY, TOKENS, 77, "g1")])
        self.spend(usage, 77)
        self.assertNotRegex(self.refused(usage).notice, r"g1|\d")
        rate = self.refused(self.log(minute_limit=1), "g1")
        self.assertIsInstance(rate, RateLimited)
        self.assertEqual(rate.notice, RATE_NOTICE)

    def test_unknown_tokens_not_estimated(self):
        usage = self.log(daily_tokens=1)
        with usage.call("g1", CLIENT, QUESTION) as call:
            call.done(Completion("好"))
        usage.start("g1", "h", "m")
        self.assertEqual(usage.today()["unknown_tokens"], 1)

    def test_call_across_midnight_counts_on_start_day(self):
        self.now = datetime(2026, 1, 31, 23, 59, 59).timestamp()
        usage = self.log(daily_tokens=10, monthly_tokens=10)
        call_id = usage.start("g1", "h", "m")
        self.now += 2
        usage.end(call_id, "ok", 2, 10, 0)
        usage.start("g1", "h", "m")
        self.assertEqual(usage.today()["input_tokens"], 0)

    def test_from_env(self):
        usage = UsageLog.from_env("x", {
            "COWORKER_MODEL_DAILY_TOKEN_LIMIT": "10", "COWORKER_MODEL_MONTHLY_TOKEN_LIMIT": "20",
            "COWORKER_MODEL_GROUP_LIMITS": '{"g1": {"daily_calls": 3, "daily_tokens": 4, "monthly_tokens": 5}}',
            "COWORKER_MODEL_PRICES": '{"m": {"input": 1, "output": 2.5}}',
        })
        self.assertCountEqual(usage.limits, [
            Limit(DAY, CALLS, 200), Limit(DAY, TOKENS, 10), Limit(MONTH, TOKENS, 20),
            Limit(DAY, CALLS, 3, "g1"), Limit(DAY, TOKENS, 4, "g1"), Limit(MONTH, TOKENS, 5, "g1")])
        self.assertEqual(usage.prices, {"m": Price(1, 2.5)})
        self.assertEqual(UsageLog.from_env("x", {}).limits, [Limit(DAY, CALLS, 200)])

    def test_bad_env_refused(self):
        for name, value in (
            ("DAILY_TOKEN_LIMIT", "1.5"), ("MONTHLY_TOKEN_LIMIT", "-1"),
            ("GROUP_LIMITS", "{"), ("GROUP_LIMITS", '{"g1": 3}'), ("GROUP_LIMITS", "[]"),
            ("GROUP_LIMITS", '{"g1": {"daily": 3}}'), ("GROUP_LIMITS", '{"g1": {"daily_calls": true}}'),
            ("GROUP_LIMITS", '{"g1": {"daily_calls": -1}}'),
            ("PRICES", '{"m": {"input": 1}}'), ("PRICES", '{"m": {"input": 1, "output": -2}}'),
            ("PRICES", '{"m": {"input": 1, "output": NaN}}'), ("PRICES", '{"m": {"input": "1", "output": 2}}'),
        ):
            with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                UsageLog.from_env("x", {f"COWORKER_MODEL_{name}": value})


class RecordTest(UsageCase):
    def test_failed_output_still_costs(self):
        usage = self.log()
        with self.assertRaises(ValueError), usage.call("g1", CLIENT, QUESTION) as call:
            call.done(Completion("不是清单", 30, 4))
            raise ValueError("格式不对")
        raw = json.dumps({
            "choices": [{"message": {"content": "半截"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 6},
        }).encode()
        with self.assertRaises(ModelError), usage.call("g1", CLIENT, QUESTION):
            ModelClient._parse(raw)
        today = usage.today()
        self.assertEqual((today["succeeded"], today["input_tokens"], today["output_tokens"]), (0, 35, 10))

    def test_job_in_both_records(self):
        self.spend(self.log(), 1, job="om_1")
        records = [json.loads(line) for line in (self.dir / "usage.jsonl").read_text().splitlines()]
        self.assertEqual([(r["event"], r["job"]) for r in records], [("start", "om_1"), ("end", "om_1")])

    def test_old_records(self):
        usage = self.log(daily_limit=5)
        with (self.dir / "usage.jsonl").open("w") as fh:
            for extra in ({}, {"scheduled": True}, {"learning": True}):
                fh.write(json.dumps({"time": self.now, "event": "start", "id": str(extra), "group": "g1",
                                     "host": "h", "model": "m", **extra}) + "\n")
            fh.write(json.dumps({"time": self.now, "event": "alert", "level": "near", "limit": 5}) + "\n")
        self.assertEqual(usage.today()["purposes"], {"unlabeled": 1, "schedule": 1, "learning": 1})
        usage.start("g1", "h", "m")
        self.assertEqual(usage.pending_alerts(), [])  # 升级当天不重复提醒

    def test_cost(self):
        usage = self.log(prices={"m": Price(2, 8)})
        with usage.call("g1", CLIENT, QUESTION) as call:
            call.done(Completion("好", 500_000, 250_000))
        self.assertEqual(usage.today()["cost"], 3)
        self.spend(usage, 100, model="没填单价")
        self.assertEqual((usage.today()["cost"], usage.today()["uncosted"]), (3, 1))

    def test_alert_per_limit(self):
        usage = self.log(monthly_tokens=100, group_limits=[Limit(DAY, TOKENS, 80, "g1")])
        self.spend(usage, 80)
        alerts = usage.pending_alerts()
        self.assertEqual([(a.limit.group, a.level) for a in alerts], [("", "near"), ("g1", "full")])
        usage.mark_alerted(alerts[1])
        self.assertEqual(usage.pending_alerts(), alerts[:1])
        usage.mark_alerted(alerts[0])
        self.now += 86400  # 每月的同一个月内不重复
        self.assertEqual(usage.pending_alerts(), [])

    def test_room_for_questions(self):
        usage = self.log(daily_tokens=400, group_limits=[Limit(DAY, TOKENS, 40, "g1")])
        self.spend(usage, 10, purpose=LEARNING)
        self.assertFalse(usage.has_room("g1", LEARNING, 4))
        self.assertTrue(usage.has_room("g2", LEARNING, 4))
        self.spend(usage, 90, "g2", LEARNING)
        self.assertFalse(usage.has_room("g3", LEARNING, 4))


class UsageCommandTest(TempDirCase):
    def cli(self, *argv, env=None) -> str:
        out = io.StringIO()
        with unittest.mock.patch.dict("os.environ", env or {}), contextlib.redirect_stdout(out):
            self.assertEqual(main(["--data-dir", str(self.dir), "model", "usage", *argv]), 0)
        return out.getvalue()

    def spend(self, group, tokens, purpose, job=""):
        with UsageLog(self.dir / "usage.jsonl", minute_limit=100).call(group, CLIENT, purpose, job) as call:
            call.done(Completion("好", tokens, 0))

    def test_overview_and_breakdown(self):
        self.spend("g1", 100, QUESTION, "om_1")
        self.spend("g1", 200, QUESTION, "om_1")
        self.spend("g2", 250, PATROL, "schedule-x-2026-01-05")
        self.spend("g2", 5, SCHEDULE)
        env = {"COWORKER_MODEL_PRICES": '{"m": {"input": 10, "output": 1}}',
               "COWORKER_MODEL_GROUP_LIMITS": '{"g1": {"daily_tokens": 600}}'}
        text = self.cli(env=env)
        self.assertIn("今天调用 4 次；输入 555、输出 0 token；约 0.0056 元", text)
        self.assertIn("群里提问 2 次", text)
        self.assertIn("群 g1 今天的模型用量已用 300/600 token（50%）", text)
        plain = self.cli()
        self.assertNotIn(" 元", plain)
        self.assertIn("没有填模型单价", plain)

        jobs = self.cli("--by", "job").splitlines()
        self.assertIn("job=om_1", jobs[1])  # 同一任务的两次加在一起，最费的在前
        self.assertIn("2 次；输入 300", jobs[1])
        self.assertIn("巡检", jobs[2])
        self.assertIn("另有 2 项", self.cli("--by", "job", "-n", "1"))
        self.assertIn("巡检：1 次；输入 250", self.cli("--by", "purpose"))
        self.assertIn("g1：2 次；输入 300", self.cli("--by", "group"))
        self.assertNotIn("巡检", self.cli("--by", "purpose", "--group", "g1"))
        self.assertIn(f"{datetime.now():%Y-%m-%d}：4 次", self.cli("--by", "day", "--days", "1"))


if __name__ == "__main__":
    unittest.main()
