"""一条提问花的时间都用在哪：排队、准备、模型、发送、审批。只读已有记录，供 model jobs 显示。

开始和结束时间在 jobs.json，模型耗时在 usage.jsonl（按任务 ID 对应），审批时间在草稿里。
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterable

from .drafts import AUTO_REPLY, CANCELLED, EXEMPT, PENDING, PRESET, RECALLED
from .usage import Call

QUEUE = "排队"  # 从消息发出算起，含平台推送的延迟
PREPARE = "准备"  # 查权限、读资料和文件、组装材料，到第一次请求模型为止
MODEL = "模型"  # 含网络重试
DELIVER = "发送"  # 其余：核对、存草稿、发回答或审批卡片
APPROVAL = "审批"
STAGES = (QUEUE, PREPARE, MODEL, DELIVER, APPROVAL)


def _timestamp(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def model_calls(records: Iterable[Call]) -> dict[str, tuple[float, float]]:
    """每次调用 -> 任务 ID 对应的（第一次请求模型的时刻，模型耗时合计）。没记任务 ID 的不算。"""
    calls: dict[str, tuple[float, float]] = {}
    for record in records:
        if record.job:
            first, seconds = calls.get(record.job, (record.time, 0.0))
            calls[record.job] = (min(first, record.time), seconds + record.seconds)
    return calls


def stages(job: dict, call: tuple[float, float] | None, draft: dict | None) -> dict[str, float]:
    """各环节的秒数，只含已经知道的。没调用模型的，处理时间都算准备。"""
    if not job.get("started_at") or not job["finished_at"]:
        return {}
    started, total = job["started_at"], max(job["finished_at"] - job["started_at"], 0)
    found = {QUEUE: max(started - job["asked_at"], 0)}
    # 中断后重做的任务，上次的调用也记在同一个编号下，对不上这次的时间，不拆
    if call is None or call[0] < started or call[1] > total + 1:
        found[PREPARE if call is None else "处理"] = total
    else:
        found[PREPARE] = min(call[0] - started, total)
        found[MODEL] = min(call[1], total - found[PREPARE])
        found[DELIVER] = total - found[PREPARE] - found[MODEL]
    if draft and draft["decided_at"] and draft["decided_by"] not in (AUTO_REPLY, EXEMPT, PRESET, RECALLED, CANCELLED):
        found[APPROVAL] = max(_timestamp(draft["decided_at"]) - _timestamp(draft["created_at"]), 0)
    return found


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    return f"{seconds / 60:.1f} 分钟" if seconds < 3600 else f"{seconds / 3600:.1f} 小时"


def describe(found: dict[str, float], draft: dict | None = None) -> str:
    parts = [f"{name} {duration(seconds)}" for name, seconds in found.items()]
    if found and draft and draft["status"] == PENDING:
        parts.append("还在等审批")
    return "、".join(parts)


def summarize(all_stages: Iterable[dict[str, float]]) -> list[str]:
    """每个环节的中位数和最长，看慢在哪一步。"""
    lines, rows = [], list(all_stages)
    for name in STAGES:
        if values := sorted(row[name] for row in rows if name in row):
            lines.append(f"{name}：一半在 {duration(values[(len(values) - 1) // 2])} 以内，"
                         f"最长 {duration(values[-1])}（{len(values)} 条）")
    return lines
