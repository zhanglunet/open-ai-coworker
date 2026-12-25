"""模型用量与限额：usage.jsonl，每次调用记一条 start 和一条 end。

不记录消息内容。限额按 start 计数，在锁内先占名额再调用，所以失败、
中途崩溃和并发调用都算数。一次调用内部的网络重试不另计。
每日用量到预警线和到上限时各提醒一次，提醒过也记在这里，重启不重复。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from .storage import file_lock, private_opener

DAILY_LIMIT_ENV = "COWORKER_MODEL_DAILY_LIMIT"
MINUTE_LIMIT_ENV = "COWORKER_MODEL_GROUP_MINUTE_LIMIT"
ALERT_PERCENT_ENV = "COWORKER_MODEL_ALERT_PERCENT"
DEFAULT_DAILY_LIMIT = 200
DEFAULT_MINUTE_LIMIT = 5
DEFAULT_ALERT_PERCENT = 80

ALERT_NEAR = "near"
ALERT_FULL = "full"


class QuotaExceeded(ValueError):
    """达到限额，本次不调用模型。"""


class RateLimited(QuotaExceeded):
    """达到每分钟限额，过一会儿就能再调用。"""


def _limit(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError(f"环境变量 {name} 须是非负整数")
    return int(raw)


class UsageLog:
    def __init__(
        self,
        path: str | Path,
        daily_limit: int = DEFAULT_DAILY_LIMIT,
        minute_limit: int = DEFAULT_MINUTE_LIMIT,
        clock: Callable[[], float] = time.time,
        alert_percent: int = DEFAULT_ALERT_PERCENT,
    ):
        if alert_percent > 100:
            raise ValueError(f"环境变量 {ALERT_PERCENT_ENV} 须在 0 到 100 之间")
        self.path = Path(path)
        self.daily_limit = daily_limit
        self.minute_limit = minute_limit
        self.alert_percent = alert_percent  # 0 表示不提醒
        self._clock = clock

    @classmethod
    def from_env(cls, path: str | Path, env: Mapping[str, str] | None = None) -> "UsageLog":
        env = os.environ if env is None else env
        return cls(
            path,
            _limit(env, DAILY_LIMIT_ENV, DEFAULT_DAILY_LIMIT),
            _limit(env, MINUTE_LIMIT_ENV, DEFAULT_MINUTE_LIMIT),
            alert_percent=_limit(env, ALERT_PERCENT_ENV, DEFAULT_ALERT_PERCENT),
        )

    def _read(self) -> list[dict]:
        if not self.path.exists():
            return []
        records = []
        for line in self.path.read_bytes().splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue  # 写入中断留下的半截记录
            if isinstance(record, dict) and isinstance(record.get("time"), (int, float)):
                records.append(record)
        return records

    def _append(self, record: dict) -> None:
        now = self._clock()
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")
        line = json.dumps({"time": now, "at": stamp, **record}, ensure_ascii=False) + "\n"
        with open(self.path, "ab+", opener=private_opener) as fh:
            if fh.seek(0, os.SEEK_END):
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":  # 上次写入中断，另起一行
                    line = "\n" + line
            fh.write(line.encode("utf-8"))

    def _is_today(self, timestamp: float) -> bool:
        """按服务器本地时区的自然日。"""
        return (datetime.fromtimestamp(timestamp).date()
                == datetime.fromtimestamp(self._clock()).date())

    def start(self, group_id: str, host: str, model: str, scheduled: bool = False,
              learning: bool = False) -> str:
        """占用一次名额并返回调用编号；达到限额抛 QuotaExceeded。

        定时任务、自动了解团队与被 @ 的起草共用同一份限额，scheduled 和 learning 只用于统计。
        """
        with file_lock(self.path):
            starts = [r for r in self._read() if r.get("event") == "start"]
            if sum(self._is_today(r["time"]) for r in starts) >= self.daily_limit:
                raise QuotaExceeded(f"今天的模型调用已达上限 {self.daily_limit} 次")
            since = self._clock() - 60
            recent = sum(r.get("group") == group_id and r["time"] > since for r in starts)
            if recent >= self.minute_limit:
                raise RateLimited(f"该群一分钟内的模型调用已达上限 {self.minute_limit} 次")
            call_id = uuid.uuid4().hex[:12]
            self._append({
                "event": "start", "id": call_id, "group": group_id, "host": host, "model": model,
                **({"scheduled": True} if scheduled else {}),
                **({"learning": True} if learning else {}),
            })
        return call_id

    def end(
        self, call_id: str, result: str, seconds: float,
        input_tokens: int | None = None, output_tokens: int | None = None,
    ) -> None:
        """记录结果。token 数未知时为 None，不估算。"""
        with file_lock(self.path):
            self._append({
                "event": "end", "id": call_id, "result": result, "seconds": round(seconds, 2),
                "input_tokens": input_tokens, "output_tokens": output_tokens,
            })

    def today(self) -> dict:
        records = [r for r in self._read() if self._is_today(r["time"])]
        ends = [r for r in records if r.get("event") == "end"]
        done = [r for r in ends if r.get("result") == "ok"]
        return {
            "calls": sum(r.get("event") == "start" for r in records),
            "scheduled": sum(bool(r.get("scheduled")) for r in records),
            "learning": sum(bool(r.get("learning")) for r in records),
            "succeeded": len(done),
            "input_tokens": sum(r.get("input_tokens") or 0 for r in done),
            "output_tokens": sum(r.get("output_tokens") or 0 for r in done),
            "unknown_tokens": sum(
                r.get("input_tokens") is None or r.get("output_tokens") is None for r in done
            ),
        }

    def pending_alert(self) -> tuple[str, int] | None:
        """今天该提醒而还没提醒过的级别和已用次数；没有则返回 None。

        送达后须调用 mark_alerted，没送达则下次再试。改了上限会重新提醒。
        """
        if not self.daily_limit or not self.alert_percent:
            return None
        records = [r for r in self._read() if self._is_today(r["time"])]
        calls = sum(r.get("event") == "start" for r in records)
        if calls >= self.daily_limit:
            level = ALERT_FULL
        elif calls * 100 >= self.daily_limit * self.alert_percent:
            level = ALERT_NEAR
        else:
            return None
        if any(
            r.get("event") == "alert"
            and (r.get("level"), r.get("limit")) == (level, self.daily_limit)
            for r in records
        ):
            return None
        return level, calls

    def mark_alerted(self, level: str) -> None:
        with file_lock(self.path):
            self._append({"event": "alert", "level": level, "limit": self.daily_limit})
