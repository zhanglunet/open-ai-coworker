"""模型用量与限额：usage.jsonl，每次调用记一条 start 和一条 end。

不记录消息内容。限额按 start 计数，在锁内先占名额再调用，所以失败、
中途崩溃和并发调用都算数。一次调用内部的网络重试不另计。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from .storage import file_lock

DAILY_LIMIT_ENV = "COWORKER_MODEL_DAILY_LIMIT"
MINUTE_LIMIT_ENV = "COWORKER_MODEL_GROUP_MINUTE_LIMIT"
DEFAULT_DAILY_LIMIT = 200
DEFAULT_MINUTE_LIMIT = 5


class QuotaExceeded(ValueError):
    """达到限额，本次不调用模型。"""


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
    ):
        self.path = Path(path)
        self.daily_limit = daily_limit
        self.minute_limit = minute_limit
        self._clock = clock

    @classmethod
    def from_env(cls, path: str | Path, env: Mapping[str, str] | None = None) -> "UsageLog":
        env = os.environ if env is None else env
        return cls(
            path,
            _limit(env, DAILY_LIMIT_ENV, DEFAULT_DAILY_LIMIT),
            _limit(env, MINUTE_LIMIT_ENV, DEFAULT_MINUTE_LIMIT),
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
        with self.path.open("ab+") as fh:
            if fh.seek(0, os.SEEK_END):
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":  # 上次写入中断，另起一行
                    line = "\n" + line
            fh.write(line.encode("utf-8"))

    def _is_today(self, timestamp: float) -> bool:
        """按服务器本地时区的自然日。"""
        return (datetime.fromtimestamp(timestamp).date()
                == datetime.fromtimestamp(self._clock()).date())

    def start(self, group_id: str, host: str, model: str) -> str:
        """占用一次名额并返回调用编号；达到限额抛 QuotaExceeded。"""
        with file_lock(self.path):
            starts = [r for r in self._read() if r.get("event") == "start"]
            if sum(self._is_today(r["time"]) for r in starts) >= self.daily_limit:
                raise QuotaExceeded(f"今天的模型调用已达上限 {self.daily_limit} 次")
            since = self._clock() - 60
            recent = sum(r.get("group") == group_id and r["time"] > since for r in starts)
            if recent >= self.minute_limit:
                raise QuotaExceeded(f"该群一分钟内的模型调用已达上限 {self.minute_limit} 次")
            call_id = uuid.uuid4().hex[:12]
            self._append({
                "event": "start", "id": call_id, "group": group_id, "host": host, "model": model,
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
            "succeeded": len(done),
            "input_tokens": sum(r.get("input_tokens") or 0 for r in done),
            "output_tokens": sum(r.get("output_tokens") or 0 for r in done),
            "unknown_tokens": sum(
                r.get("input_tokens") is None or r.get("output_tokens") is None for r in done
            ),
        }
