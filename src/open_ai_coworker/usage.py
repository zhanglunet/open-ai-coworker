"""模型用量与限额：usage.jsonl，每次调用记一条 start 和一条 end。

不记录消息内容，只记群、模型、用途和任务编号（消息 ID 或定时运行编号）。
次数按 start 计数，在锁内先占名额再调用，所以失败、中途崩溃和并发调用都算数；
一次调用内部的网络重试不另计。token 要等调用结束才知道，所以按 token 的限额只拦
下一次调用，可能超出正在进行的那几次；接口没返回 token 数的不估算，也就不计入。
每个限额到预警线和到上限时各提醒一次，提醒过也记在这里，重启不重复。
"""
from __future__ import annotations

import json
import math
import os
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Mapping

from .storage import file_lock, private_opener

if TYPE_CHECKING:
    from .model import Completion, ModelClient

DAILY_LIMIT_ENV = "COWORKER_MODEL_DAILY_LIMIT"
MINUTE_LIMIT_ENV = "COWORKER_MODEL_GROUP_MINUTE_LIMIT"
ALERT_PERCENT_ENV = "COWORKER_MODEL_ALERT_PERCENT"
DAILY_TOKENS_ENV = "COWORKER_MODEL_DAILY_TOKEN_LIMIT"
MONTHLY_TOKENS_ENV = "COWORKER_MODEL_MONTHLY_TOKEN_LIMIT"
GROUP_LIMITS_ENV = "COWORKER_MODEL_GROUP_LIMITS"
PRICES_ENV = "COWORKER_MODEL_PRICES"
SEARCH_DAILY_ENV = "COWORKER_SEARCH_DAILY_LIMIT"
SEARCH_MONTHLY_ENV = "COWORKER_SEARCH_MONTHLY_LIMIT"
SEARCH_MINUTE_ENV = "COWORKER_SEARCH_GROUP_MINUTE_LIMIT"
DEFAULT_DAILY_LIMIT = 200
DEFAULT_MINUTE_LIMIT = 5
DEFAULT_ALERT_PERCENT = 80
# 博查试用一共 1000 次、3 个月，按默认上限用不完
DEFAULT_SEARCH_DAILY = 30
DEFAULT_SEARCH_MONTHLY = 300
DEFAULT_SEARCH_MINUTE = 2

ALERT_NEAR = "near"
ALERT_FULL = "full"

DAY = "day"
MONTH = "month"
CALLS = "calls"
TOKENS = "tokens"
_PERIOD_NAMES = {DAY: "今天", MONTH: "本月"}
# 单个群能设的上限：配置里的名称 -> (周期, 单位)
_GROUP_LIMITS = {
    "daily_calls": (DAY, CALLS), "daily_tokens": (DAY, TOKENS), "monthly_tokens": (MONTH, TOKENS),
}

# 用途，只用于统计
QUESTION = "question"
PRIVATE = "private"
WRITE = "write"
TODO = "todo"
MEETING = "meeting"
FILING = "filing"
PRECHECK = "precheck"
MAIL = "mail"
SEARCH = "search"
MINUTES = "minutes"
MAKING = "making"
TOPIC = "topic"
SCHEDULE = "schedule"
PATROL = "patrol"
LEARNING = "learning"
TRY = "try"
UNLABELED = "unlabeled"  # 记录用途之前的旧记录
PURPOSE_NAMES = {
    QUESTION: "群里提问", PRIVATE: "私聊提问", WRITE: "写资料", TODO: "建任务", MEETING: "会议", FILING: "代拟审批", PRECHECK: "审批预审",
    MAIL: "邮件", SEARCH: "上网搜索", MAKING: "做 PPT 和图片", MINUTES: "整理会议纪要",
    TOPIC: "判断要先确认的话题",
    SCHEDULE: "定时任务", PATROL: "巡检", LEARNING: "自动了解团队", TRY: "命令行试用",
    UNLABELED: "未分类（旧记录）",
}


class QuotaExceeded(ValueError):
    """达到限额，本次不调用模型。notice 是可以直接发给提问人的固定文字，不含群名和数字。"""

    def __init__(self, reason: str, notice: str):
        super().__init__(reason)
        self.notice = notice


class RateLimited(QuotaExceeded):
    """达到每分钟限额，过一会儿就能再调用。"""


_NOTICES = {
    DAY: "今天的模型额度用完了，这次没有回答，明天恢复。着急的话请联系管理员。",
    MONTH: "本月的模型额度用完了，这次没有回答，下月恢复。着急的话请联系管理员。",
}
_SEARCH_NOTICES = {
    DAY: "今天的上网搜索次数用完了，这次没有回答，明天恢复。着急的话请联系管理员。",
    MONTH: "本月的上网搜索次数用完了，这次没有回答，下月恢复。着急的话请联系管理员。",
}
RATE_NOTICE = "刚才问得太密了，这次没有回答，请过一分钟再问。"


@dataclass(frozen=True)
class Limit:
    """一个上限。group 为空表示所有群合计。"""

    period: str
    unit: str
    value: int
    group: str = ""

    def describe(self, used: int) -> str:
        """「今天的模型调用已用 8/10 次（80%」这类说明的数字部分，不含群。"""
        percent = f"（{used * 100 // self.value}%）" if self.value else ""
        what, unit = ("模型调用", "次") if self.unit == CALLS else ("模型用量", "token")
        return f"{_PERIOD_NAMES[self.period]}的{what}已用 {used}/{self.value} {unit}{percent}"

    def exceeded(self) -> QuotaExceeded:
        what, unit = ("模型调用", "次") if self.unit == CALLS else ("模型用量", "token")
        return QuotaExceeded(
            f"{'该群' if self.group else ''}{_PERIOD_NAMES[self.period]}的{what}已达上限 {self.value} {unit}",
            _NOTICES[self.period])


@dataclass(frozen=True)
class Alert:
    """该提醒而还没提醒过的一个限额。"""

    limit: Limit
    level: str
    used: int


@dataclass(frozen=True)
class Price:
    """每百万 token 的单价，单位元。"""

    input: float
    output: float


@dataclass(frozen=True)
class Call:
    """一次模型调用。没返回 token 数、或没有结束记录（中途崩溃、正在进行）时 token 为 None。"""

    id: str
    time: float
    group: str
    model: str
    purpose: str
    job: str = ""
    result: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    seconds: float = 0.0

    @property
    def tokens(self) -> int:
        return (self.input_tokens or 0) + (self.output_tokens or 0)


class _Running:
    """正在进行的一次调用：拿到输出就登记，之后解析失败也能记下 token。"""

    completion: Completion | None = None

    def done(self, completion: Completion) -> Completion:
        self.completion = completion
        return completion


def _limit(env: Mapping[str, str], name: str, default: int | None) -> int | None:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError(f"环境变量 {name} 须是非负整数")
    return int(raw)


def _json_object(env: Mapping[str, str], name: str) -> dict[str, dict]:
    """值都是对象的 JSON 对象；没设时为空。"""
    try:
        data = json.loads(env.get(name, "").strip() or "{}")
    except ValueError:
        data = None
    if not isinstance(data, dict) or not all(isinstance(value, dict) for value in data.values()):
        raise ValueError(f"环境变量 {name} 须是 JSON 对象，每一项的值也是对象")
    return data


def _group_limits(env: Mapping[str, str]) -> list[Limit]:
    limits = []
    for group_id, items in _json_object(env, GROUP_LIMITS_ENV).items():
        for name, value in items.items():
            if not group_id or name not in _GROUP_LIMITS or type(value) is not int or value < 0:
                raise ValueError(
                    f"环境变量 {GROUP_LIMITS_ENV} 里每个群只能写 {'、'.join(_GROUP_LIMITS)}，值须是非负整数")
            limits.append(Limit(*_GROUP_LIMITS[name], value, group_id))
    return limits


def _prices(env: Mapping[str, str]) -> dict[str, Price]:
    prices = {}
    for model, item in _json_object(env, PRICES_ENV).items():
        if set(item) != {"input", "output"} or not all(
            type(value) in (int, float) and math.isfinite(value) and value >= 0
            for value in item.values()
        ):
            raise ValueError(f"环境变量 {PRICES_ENV} 里每个模型须写 input 和 output 两个非负数（元/百万 token）")
        prices[model] = Price(**item)
    return prices


class UsageLog:
    def __init__(
        self,
        path: str | Path,
        daily_limit: int = DEFAULT_DAILY_LIMIT,
        minute_limit: int = DEFAULT_MINUTE_LIMIT,
        clock: Callable[[], float] = time.time,
        alert_percent: int = DEFAULT_ALERT_PERCENT,
        daily_tokens: int | None = None,
        monthly_tokens: int | None = None,
        group_limits: Iterable[Limit] = (),
        prices: Mapping[str, Price] | None = None,
        search_daily: int = DEFAULT_SEARCH_DAILY,
        search_monthly: int = DEFAULT_SEARCH_MONTHLY,
        search_minute: int = DEFAULT_SEARCH_MINUTE,
    ):
        if alert_percent > 100:
            raise ValueError(f"环境变量 {ALERT_PERCENT_ENV} 须在 0 到 100 之间")
        self.path = Path(path)
        self.daily_limit = daily_limit
        self.minute_limit = minute_limit
        self.alert_percent = alert_percent  # 0 表示不提醒
        self.daily_tokens = daily_tokens  # None 表示不限
        self.monthly_tokens = monthly_tokens
        self.group_limits = list(group_limits)
        self.prices = dict(prices or {})
        self.search_daily = search_daily
        self.search_monthly = search_monthly
        self.search_minute = search_minute
        self._clock = clock

    @classmethod
    def from_env(cls, path: str | Path, env: Mapping[str, str] | None = None) -> "UsageLog":
        env = os.environ if env is None else env
        return cls(
            path,
            _limit(env, DAILY_LIMIT_ENV, DEFAULT_DAILY_LIMIT),
            _limit(env, MINUTE_LIMIT_ENV, DEFAULT_MINUTE_LIMIT),
            alert_percent=_limit(env, ALERT_PERCENT_ENV, DEFAULT_ALERT_PERCENT),
            daily_tokens=_limit(env, DAILY_TOKENS_ENV, None),
            monthly_tokens=_limit(env, MONTHLY_TOKENS_ENV, None),
            group_limits=_group_limits(env),
            prices=_prices(env),
            search_daily=_limit(env, SEARCH_DAILY_ENV, DEFAULT_SEARCH_DAILY),
            search_monthly=_limit(env, SEARCH_MONTHLY_ENV, DEFAULT_SEARCH_MONTHLY),
            search_minute=_limit(env, SEARCH_MINUTE_ENV, DEFAULT_SEARCH_MINUTE),
        )

    @property
    def limits(self) -> list[Limit]:
        """每日和每月的上限。每月的在前：两个都到了时，要告诉提问人下月才恢复。"""
        limits = [Limit(DAY, CALLS, self.daily_limit), *self.group_limits]
        if self.daily_tokens is not None:
            limits.append(Limit(DAY, TOKENS, self.daily_tokens))
        if self.monthly_tokens is not None:
            limits.append(Limit(MONTH, TOKENS, self.monthly_tokens))
        return sorted(limits, key=lambda limit: limit.period != MONTH)

    # ---- 读写文件 ----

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

    def period_start(self, period: str) -> float:
        """今天零点或本月 1 日零点，按服务器本地时区。"""
        today = datetime.fromtimestamp(self._clock()).replace(hour=0, minute=0, second=0, microsecond=0)
        return (today.replace(day=1) if period == MONTH else today).timestamp()

    @staticmethod
    def _join(records: list[dict]) -> list[Call]:
        """把 start 和 end 合成一次次调用。时间以开始时为准，跨零点的算在开始那天。"""
        ends = {r.get("id"): r for r in records if r.get("event") == "end"}
        calls = []
        for r in records:
            if r.get("event") != "start":
                continue
            end = ends.get(r.get("id"), {})
            purpose = r.get("purpose") or (
                LEARNING if r.get("learning") else SCHEDULE if r.get("scheduled") else UNLABELED)
            calls.append(Call(
                r.get("id", ""), r["time"], r.get("group", ""), r.get("model", ""), purpose,
                r.get("job", ""), end.get("result", ""),
                end.get("input_tokens"), end.get("output_tokens"), end.get("seconds") or 0.0))
        return calls

    def calls(self, since: float = 0) -> list[Call]:
        return [call for call in self._join(self._read()) if call.time >= since]

    def _used(self, limit: Limit, calls: list[Call], purpose: str = "") -> int:
        since = self.period_start(limit.period)
        return sum(
            1 if limit.unit == CALLS else call.tokens for call in calls
            if call.time >= since and limit.group in ("", call.group)
            and purpose in ("", call.purpose))

    # ---- 调用 ----

    def start(self, group_id: str, host: str, model: str, purpose: str = QUESTION,
              job: str = "") -> str:
        """占用一次名额并返回调用编号；达到限额抛 QuotaExceeded。

        各种用途共用同一份限额，purpose 只用于统计；例外是每分钟上限不算判断话题的：它跟着已经放行的
        提问走，算进去会让提问多的群平白多出要确认的回答。job 是这次调用属于哪个任务：
        消息 ID 或定时运行编号，不能放消息内容。
        """
        with file_lock(self.path):
            calls = self.calls()
            for limit in self.limits:
                if limit.group in ("", group_id) and self._used(limit, calls) >= limit.value:
                    raise limit.exceeded()
            since = self._clock() - 60
            if purpose != TOPIC and sum(
                    c.group == group_id and c.time > since and c.purpose != TOPIC for c in calls) >= self.minute_limit:
                raise RateLimited(
                    f"该群一分钟内的模型调用已达上限 {self.minute_limit} 次", RATE_NOTICE)
            call_id = uuid.uuid4().hex[:12]
            self._append({
                "event": "start", "id": call_id, "group": group_id, "host": host, "model": model,
                "purpose": purpose, **({"job": job} if job else {}),
            })
        return call_id

    def end(
        self, call_id: str, result: str, seconds: float,
        input_tokens: int | None = None, output_tokens: int | None = None,
        job: str = "",
    ) -> None:
        """记录结果。token 数未知时为 None，不估算。"""
        with file_lock(self.path):
            self._append({
                "event": "end", "id": call_id, "result": result, "seconds": round(seconds, 2),
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                **({"job": job} if job else {}),
            })

    @contextmanager
    def call(self, group_id: str, client: ModelClient, purpose: str, job: str = "") -> Iterator[_Running]:
        """占名额，并在结束时记录结果。用法：

            with usage.call(群, client, 用途, 任务编号) as call:
                completion = call.done(client.complete(messages))

        块里抛错就记为失败；输出不合用但已经花掉的 token 照样记下。
        """
        call_id, started, running = self.start(
            group_id, client.host, client.model, purpose, job), time.monotonic(), _Running()

        def end(result: str, source: object) -> None:
            self.end(call_id, result, time.monotonic() - started,
                     getattr(source, "input_tokens", None), getattr(source, "output_tokens", None), job)

        try:
            yield running
        except Exception as exc:
            end("error", running.completion or exc)
            raise
        end("ok", running.completion)

    # ---- 上网搜索的次数，和模型调用分开计 ----

    def _searches(self) -> list[dict]:
        return [r for r in self._read() if r.get("event") == "search"]

    def searches(self) -> list[tuple[str, int, int]]:
        """（周期, 已用次数, 上限），每月的在前。"""
        records = self._searches()
        return [(period, sum(r["time"] >= self.period_start(period) for r in records), limit)
                for period, limit in ((MONTH, self.search_monthly), (DAY, self.search_daily))]

    def start_search(self, group_id: str, host: str, job: str = "") -> None:
        """占用一次搜索名额；达到上限抛 QuotaExceeded。先占再搜，没搜成的也算。不记搜索词。"""
        with file_lock(self.path):
            for period, used, limit in self.searches():
                if used >= limit:
                    raise QuotaExceeded(f"{_PERIOD_NAMES[period]}的上网搜索已达上限 {limit} 次", _SEARCH_NOTICES[period])
            since = self._clock() - 60
            if sum(r.get("group") == group_id and r["time"] > since for r in self._searches()) >= self.search_minute:
                raise RateLimited(f"该群一分钟内的上网搜索已达上限 {self.search_minute} 次", RATE_NOTICE)
            self._append({"event": "search", "group": group_id, "host": host, **({"job": job} if job else {})})

    # ---- 统计 ----

    def has_room(self, group_id: str, purpose: str, share: int) -> bool:
        """某种用途用掉的，是否还不到每个相关上限的 1/share。"""
        calls = self.calls(self.period_start(MONTH))
        return all(
            self._used(limit, calls, purpose) < max(1, limit.value // share)
            for limit in self.limits if limit.group in ("", group_id))

    def used(self) -> list[tuple[Limit, int]]:
        """每个上限和已用的量。"""
        calls = self.calls(self.period_start(MONTH))
        return [(limit, self._used(limit, calls)) for limit in self.limits]

    def summarize(self, calls: Iterable[Call]) -> dict:
        """cost 按现在配置的单价折算；一次都折算不了时为 None，uncosted 是没折算进去的成功调用数。"""
        calls = list(calls)
        known = [c for c in calls if None not in (c.input_tokens, c.output_tokens)]
        costs = [
            (c.input_tokens * price.input + c.output_tokens * price.output) / 1_000_000
            for c in known if (price := self.prices.get(c.model)) is not None
        ]
        return {
            "calls": len(calls),
            "purposes": Counter(c.purpose for c in calls),
            "succeeded": sum(c.result == "ok" for c in calls),
            "input_tokens": sum(c.input_tokens or 0 for c in calls),
            "output_tokens": sum(c.output_tokens or 0 for c in calls),
            "unknown_tokens": sum(
                c.result == "ok" and None in (c.input_tokens, c.output_tokens) for c in calls),
            "cost": math.fsum(costs) if costs else None,  # sum() 在 3.11 上会累积误差，显示的末位可能不同
            "uncosted": sum(
                c.result == "ok" and (c.model not in self.prices
                                      or None in (c.input_tokens, c.output_tokens)) for c in calls),
        }

    def today(self) -> dict:
        return self.summarize(self.calls(self.period_start(DAY)))

    # ---- 预警 ----

    def pending_alerts(self) -> list[Alert]:
        """该提醒而还没提醒过的限额。

        送达后须调用 mark_alerted，没送达则下次再试。改了上限会重新提醒。
        """
        if not self.alert_percent:
            return []
        records = self._read()
        calls = self._join(records)
        # 早先的提醒记录没有写明是哪个限额，都是每日次数
        alerted = [
            (r["time"], r.get("level"), Limit(r.get("period", DAY), r.get("unit", CALLS),
                                              r.get("limit"), r.get("group", "")))
            for r in records if r.get("event") == "alert"
        ]
        found = []
        for limit in self.limits:
            used = self._used(limit, calls)
            if not limit.value or used * 100 < limit.value * self.alert_percent:
                continue
            level = ALERT_FULL if used >= limit.value else ALERT_NEAR
            since = self.period_start(limit.period)
            if not any(at >= since and (old, which) == (level, limit) for at, old, which in alerted):
                found.append(Alert(limit, level, used))
        return found

    def mark_alerted(self, alert: Alert) -> None:
        limit = alert.limit
        with file_lock(self.path):
            self._append({"event": "alert", "level": alert.level, "limit": limit.value,
                          "period": limit.period, "unit": limit.unit, "group": limit.group})
