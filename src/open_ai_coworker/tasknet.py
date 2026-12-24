"""通用领单客户端：与任务网/AgentNet 结合的第一期实现。

接口与审计事件按 docs/DEPLOYMENT-MODES.md 的协议抽象：
register(card) / poll() / progress(task_id, note) /
receipt(task_id, result) / heartbeat()。公网出站轮询与内网直连
是同一 HTTP 协议的两种传输，治理层只见任务单与回执。

治理映射（与部署模式无关，两种模式一致）：
- 档案未 active 不领单；数据分级超上限拒绝并回执、审计；
- L1 只读任务自动执行，默认执行器只起草、不外发；
- L2 写操作一律进草稿队列，人工批准后才回执；
- 幂等键去重落盘，重复投递只执行一次；
- 失败重试有上限与退避，超限回执标 failed，不静默丢单。

未与任何真实任务网/AgentNet 实例联调；仓内模拟服务端见
scripts/mock_tasknet_server.py。凭据只读环境变量，报错不泄露值。
"""
from __future__ import annotations

import ipaddress
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Protocol

from .audit import AuditLog, utc_now_iso
from .drafts import DraftQueue
from .onboarding import Onboarding
from .safe_http import build_opener
from .storage import file_lock, write_json

MODE_PUBLIC = "public"
MODE_INTRANET = "intranet"
CHANNEL_OUTBOUND_POLL = "outbound-poll"
CHANNEL_DIRECT = "direct"
DATA_PUBLIC = "public"
DATA_INTERNAL = "internal"
_DATA_RANK = {DATA_PUBLIC: 0, DATA_INTERNAL: 1}
RISK_L1 = "L1"
RISK_L2 = "L2"

MODE_ENV = "COWORKER_DEPLOYMENT_MODE"
CHANNEL_ENV = "COWORKER_TASK_CHANNEL"
GATEWAY_ENV = "COWORKER_TASK_GATEWAY_URL"
DATA_CLASS_MAX_ENV = "COWORKER_DATA_CLASS_MAX"
IDENTITY_SOURCE_ENV = "COWORKER_IDENTITY_SOURCE"
TOKEN_ENV = "COWORKER_TASK_TOKEN"

TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1.0


class TasknetError(RuntimeError):
    """领单客户端失败（不含凭据与任务内容）。"""


class TasknetConfigError(TasknetError):
    """部署模式/网关配置缺失或矛盾。"""


class TaskValidationError(TasknetError, ValueError):
    """任务单字段缺失或非法。"""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parse_gateway_url(url: str) -> tuple[str, str]:
    """校验网关地址，返回（去掉结尾斜杠的地址，主机名）。"""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        host = parts.hostname or ""
        parts.port  # 端口非法时抛 ValueError
    except ValueError:
        raise TasknetConfigError(f"{GATEWAY_ENV} 格式错误") from None
    if not host or parts.scheme not in ("https", "http"):
        raise TasknetConfigError(f"{GATEWAY_ENV} 须是完整的 https:// 地址")
    if parts.username is not None or parts.query or parts.fragment:
        raise TasknetConfigError(f"{GATEWAY_ENV} 不能带账号、查询参数或片段")
    if parts.scheme == "http" and not _is_loopback(host):
        raise TasknetConfigError(
            f"{GATEWAY_ENV} 须用 HTTPS（只有本机地址可用 HTTP，模拟服务端除外）"
        )
    return url.strip().rstrip("/"), host


@dataclass(frozen=True)
class DeploymentConfig:
    """部署模式配置：模式开关只影响连接方式与分级上限，不影响治理语义。"""

    mode: str = MODE_PUBLIC
    channel: str = CHANNEL_OUTBOUND_POLL
    gateway_url: str = ""
    data_class_max: str = DATA_PUBLIC
    identity_source: str = "local"
    token: str = field(default="", repr=False)
    timeout: float = TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if self.mode not in (MODE_PUBLIC, MODE_INTRANET):
            raise TasknetConfigError(f"未知的部署模式: {self.mode}")
        if self.channel not in (CHANNEL_OUTBOUND_POLL, CHANNEL_DIRECT):
            raise TasknetConfigError(f"未知的领单通道: {self.channel}")
        if self.data_class_max not in _DATA_RANK:
            raise TasknetConfigError(f"未知的数据分级上限: {self.data_class_max}")
        if self.identity_source not in ("local", "feishu", "sso"):
            raise TasknetConfigError(f"未知的身份来源: {self.identity_source}")
        # fail-close：矛盾组合直接拒绝，不靠部署者自觉
        if self.mode == MODE_PUBLIC and self.data_class_max != DATA_PUBLIC:
            raise TasknetConfigError(
                "public 模式数据分级上限只能是 public；"
                "要接 internal 任务请部署为 intranet 模式"
            )
        if self.mode == MODE_PUBLIC and self.channel != CHANNEL_OUTBOUND_POLL:
            raise TasknetConfigError("public 模式只能出站轮询领单（direct 仅限内网）")
        if self.identity_source == "sso" and self.mode != MODE_INTRANET:
            raise TasknetConfigError("sso 身份来源仅限 intranet 模式")
        if self.token and any(not (33 <= ord(c) <= 126) for c in self.token):
            # 提前检查：http.client 遇到非法请求头，报错里会带出凭据原文
            raise TasknetConfigError(f"{TOKEN_ENV} 含有空白或非 ASCII 字符")
        if self.gateway_url:
            url, _host = _parse_gateway_url(self.gateway_url)
            object.__setattr__(self, "gateway_url", url)

    @property
    def gateway_host(self) -> str:
        return urllib.parse.urlsplit(self.gateway_url).hostname or ""

    def allows(self, data_classification: str) -> bool:
        return _DATA_RANK.get(data_classification, 99) <= _DATA_RANK[self.data_class_max]

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None, *, require_gateway: bool = True
    ) -> "DeploymentConfig":
        env = os.environ if env is None else env
        mode = (env.get(MODE_ENV) or MODE_PUBLIC).strip()
        channel = (env.get(CHANNEL_ENV) or "").strip()
        if not channel:
            channel = CHANNEL_DIRECT if mode == MODE_INTRANET else CHANNEL_OUTBOUND_POLL
        gateway = (env.get(GATEWAY_ENV) or "").strip()
        if require_gateway and not gateway:
            raise TasknetConfigError(
                f"缺少环境变量：{GATEWAY_ENV}（任务网网关地址，部署机注入）"
            )
        data_class_max = (env.get(DATA_CLASS_MAX_ENV) or "").strip()
        if not data_class_max:
            data_class_max = DATA_INTERNAL if mode == MODE_INTRANET else DATA_PUBLIC
        return cls(
            mode=mode,
            channel=channel,
            gateway_url=gateway,
            data_class_max=data_class_max,
            identity_source=(env.get(IDENTITY_SOURCE_ENV) or "local").strip(),
            token=env.get(TOKEN_ENV, ""),
        )

    def summary(self) -> dict:
        """可打印的配置摘要（不含凭据与网关完整地址）。"""
        return {
            "mode": self.mode,
            "channel": self.channel,
            "gateway_host": self.gateway_host or "-",
            "data_class_max": self.data_class_max,
            "identity_source": self.identity_source,
            "token_configured": bool(self.token),
        }


@dataclass(frozen=True)
class Task:
    """一张任务单（通用字段，非任何现行系统的内部字段）。"""

    task_id: str
    title: str
    goal: str = ""
    inputs: dict = field(default_factory=dict)
    acceptance: str = ""
    risk_level: str = RISK_L1
    data_classification: str = DATA_PUBLIC
    deadline: str = ""
    idempotency_key: str = ""
    target_group: str = ""

    def __post_init__(self) -> None:
        for name in ("task_id", "title"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise TaskValidationError(f"任务单缺少必填字段: {name}")
            object.__setattr__(self, name, value.strip())
        if not isinstance(self.inputs, dict):
            raise TaskValidationError("任务单 inputs 必须是对象")
        if self.risk_level not in (RISK_L1, RISK_L2):
            raise TaskValidationError(f"未知风险等级: {self.risk_level}（只认 L1/L2）")
        if self.data_classification not in _DATA_RANK:
            raise TaskValidationError(f"未知数据分级: {self.data_classification}")
        if not self.idempotency_key:
            object.__setattr__(self, "idempotency_key", self.task_id)

    @classmethod
    def from_dict(cls, data) -> "Task":
        if not isinstance(data, dict):
            raise TaskValidationError("任务单必须是对象")
        title = data.get("title") or data.get("goal") or ""
        return cls(
            task_id=data.get("task_id", ""),
            title=title,
            goal=data.get("goal", "") or "",
            inputs=data.get("inputs") or {},
            acceptance=data.get("acceptance", "") or "",
            risk_level=data.get("risk_level", RISK_L1),
            data_classification=data.get("data_classification", DATA_PUBLIC),
            deadline=data.get("deadline", "") or "",
            idempotency_key=data.get("idempotency_key", "") or "",
            target_group=data.get("target_group", "") or "",
        )

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "goal": self.goal,
            "inputs": dict(self.inputs),
            "acceptance": self.acceptance,
            "risk_level": self.risk_level,
            "data_classification": self.data_classification,
            "deadline": self.deadline,
            "idempotency_key": self.idempotency_key,
            "target_group": self.target_group,
        }


@dataclass(frozen=True)
class Receipt:
    """交回任务网的回执摘要（审计日志本身不出实例）。"""

    task_id: str
    idempotency_key: str
    status: str  # completed / failed / rejected
    summary: str = ""
    draft_id: str = ""
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "summary": self.summary,
            "draft_id": self.draft_id,
            "reason": self.reason,
        }


class TaskTransport(Protocol):
    """领单传输接口：治理层只见任务单与回执，不见传输细节。"""

    channel: str

    def register(self, card: dict) -> dict: ...
    def poll(self, capabilities: dict) -> Task | None: ...
    def progress(self, task_id: str, note: str, idempotency_key: str = "") -> dict: ...
    def receipt(self, task_id: str, result: dict) -> dict: ...
    def heartbeat(self) -> dict: ...


class HttpTaskTransport:
    """同一 HTTP 协议的通用实现；两种通道只差配置，不写两套逻辑。

    端点（通用协议，真实注册/领单协议以接入时对方公开规范为准）：
    POST /v1/agents/register   {card}
    POST /v1/agents/heartbeat  {}
    POST /v1/tasks/poll        {capabilities} -> {"task": {...} | null}
    POST /v1/tasks/{id}/progress {note, idempotency_key}
    POST /v1/tasks/{id}/receipt  {result}
    携带凭据的请求走 safe_http，禁止重定向带出凭据。
    """

    channel = ""

    def __init__(self, config: DeploymentConfig, opener=None):
        if self.channel and config.channel != self.channel:
            raise TasknetConfigError(
                f"通道配置为 {config.channel}，与传输 {self.channel} 不一致"
            )
        if not config.gateway_url:
            raise TasknetConfigError(f"缺少环境变量：{GATEWAY_ENV}")
        self.config = config
        # 本机请求不走代理，否则明文请求连同凭据会经过代理服务器
        self._opener = opener or build_opener(
            use_proxy=not _is_loopback(config.gateway_host)
        )

    def _post(self, path: str, payload: dict) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.config.gateway_url + path,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        if self.config.token:
            request.add_header("Authorization", f"Bearer {self.config.token}")
        try:
            with self._opener.open(request, timeout=self.config.timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            raise TasknetError(f"任务网网关返回 HTTP {exc.code}（{path}）") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise TasknetError(f"任务网网关不可达（{path}）") from None
        if not body:
            return {}
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise TasknetError(f"任务网网关响应不是 JSON（{path}）") from None
        if not isinstance(parsed, dict):
            raise TasknetError(f"任务网网关响应格式错误（{path}）")
        return parsed

    def register(self, card: dict) -> dict:
        return self._post("/v1/agents/register", {"card": card})

    def heartbeat(self) -> dict:
        return self._post("/v1/agents/heartbeat", {})

    def poll(self, capabilities: dict) -> Task | None:
        response = self._post("/v1/tasks/poll", {"capabilities": capabilities})
        raw = response.get("task")
        if raw is None:
            return None
        return Task.from_dict(raw)

    def progress(self, task_id: str, note: str, idempotency_key: str = "") -> dict:
        quoted = urllib.parse.quote(task_id, safe="")
        return self._post(
            f"/v1/tasks/{quoted}/progress",
            {"note": note, "idempotency_key": idempotency_key},
        )

    def receipt(self, task_id: str, result: dict) -> dict:
        quoted = urllib.parse.quote(task_id, safe="")
        return self._post(f"/v1/tasks/{quoted}/receipt", {"result": result})


class OutboundPollTransport(HttpTaskTransport):
    """公网模式：实例主动出站轮询领单，内网不开放入站。"""

    channel = CHANNEL_OUTBOUND_POLL


class DirectTransport(HttpTaskTransport):
    """内网模式：直连内网任务网服务，协议与出站轮询相同。"""

    channel = CHANNEL_DIRECT


def transport_from_config(config: DeploymentConfig) -> HttpTaskTransport:
    if config.channel == CHANNEL_DIRECT:
        return DirectTransport(config)
    return OutboundPollTransport(config)


class TaskStateStore:
    """幂等去重与任务处理状态落盘（tasknet.json，跨进程锁内读写）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("任务状态文件格式错误：应为对象")
        return data

    def get(self, idempotency_key: str) -> dict | None:
        entry = self._load().get(idempotency_key)
        return dict(entry) if entry else None

    def find_by_draft(self, draft_id: str) -> dict | None:
        for entry in self._load().values():
            if entry.get("draft_id") == draft_id:
                return dict(entry)
        return None

    def put(self, idempotency_key: str, entry: dict) -> dict:
        with file_lock(self.path):
            data = self._load()
            merged = {**data.get(idempotency_key, {}), **entry,
                      "updated_at": utc_now_iso()}
            data[idempotency_key] = merged
            write_json(self.path, data)
            return dict(merged)


def default_executor(task: Task) -> str:
    """默认执行器：只起草处理结果文本，不调用模型、不外发。

    真实执行（读群/查系统/调模型）由部署方注入回调，并受档案
    scopes 与外发授权约束；本期不内置任何业务执行。
    """
    lines = [f"任务「{task.title}」处理结果（草稿，未外发）："]
    if task.goal:
        lines.append(f"目标：{task.goal}")
    if task.inputs:
        lines.append("输入：" + json.dumps(task.inputs, ensure_ascii=False))
    if task.acceptance:
        lines.append(f"验收标准：{task.acceptance}")
    lines.append("以上为只读整理，结论待人工复核后使用。")
    return "\n".join(lines)


class TasknetClient:
    """领单治理层：把任务单映射到档案/草稿门/审计，不见传输细节。"""

    def __init__(
        self,
        onboarding: Onboarding,
        transport: TaskTransport,
        config: DeploymentConfig,
        drafts: DraftQueue,
        audit: AuditLog,
        state: TaskStateStore,
        executor: Callable[[Task], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = MAX_ATTEMPTS,
        backoff_base: float = BACKOFF_BASE_SECONDS,
    ):
        self.onboarding = onboarding
        self.transport = transport
        self.config = config
        self.drafts = drafts
        self.audit = audit
        self.state = state
        self.executor = executor or default_executor
        self._sleep = sleep
        self.max_attempts = max(1, max_attempts)
        self.backoff_base = backoff_base

    @property
    def actor(self) -> str:
        return self.onboarding.profile.name

    def _audit(self, action: str, task: Task | None, detail: str, actor: str = "") -> None:
        target = task.task_id if task else self.actor
        key = f" idempotency_key={task.idempotency_key}" if task else ""
        self.audit.append(actor or self.actor, action, target,
                          detail + key, via="tasknet")

    def _with_retry(self, what: str, call: Callable[[], object]):
        """有上限+退避的重试；超限抛 TasknetError，不静默吞掉。"""
        last: Exception | None = None
        for attempt in range(self.max_attempts):
            try:
                return call()
            except TasknetError as exc:
                last = exc
                if attempt + 1 < self.max_attempts:
                    self._sleep(self.backoff_base * (2 ** attempt))
        raise TasknetError(f"{what}失败（已重试 {self.max_attempts} 次）：{last}")

    def capability_card(self) -> dict:
        profile = self.onboarding.profile
        return {
            "name": profile.name,
            "department": profile.department,
            "supervisor": profile.supervisor,
            "skills": list(profile.scopes),
            "risk_levels": [RISK_L1, RISK_L2],
            "data_class_max": self.config.data_class_max,
            "task_intake": {"mode": self.config.channel},
            "deployment_mode": self.config.mode,
        }

    def register(self) -> dict:
        if not self.onboarding.is_active:
            raise TasknetError(
                f"同事状态为 {self.onboarding.status}，入职审批通过（active）前不能注册领单"
            )
        response = self._with_retry(
            "注册能力卡片", lambda: self.transport.register(self.capability_card())
        )
        self._audit("task.register", None,
                    f"mode={self.config.mode} channel={self.config.channel} "
                    f"data_class_max={self.config.data_class_max}")
        return response

    def heartbeat(self) -> dict:
        return self._with_retry("心跳", self.transport.heartbeat)

    def _send_receipt(self, task: Task, receipt: Receipt) -> None:
        self._with_retry(
            "交回执",
            lambda: self.transport.receipt(task.task_id, receipt.to_dict()),
        )
        self._audit("task.receipt", task,
                    f"status={receipt.status} draft={receipt.draft_id or '-'} "
                    f"reason={receipt.reason or '-'}")

    def _finish(self, task: Task, receipt: Receipt, state_status: str) -> dict:
        # 先落盘回执再发送：发送失败/进程崩溃后，重复投递会重发同一回执
        self.state.put(task.idempotency_key, {
            "task_id": task.task_id, "status": "receipt_pending",
            "final_status": state_status, "draft_id": receipt.draft_id,
            "receipt": receipt.to_dict(), "task": task.to_dict(),
        })
        self._send_receipt(task, receipt)
        self.state.put(task.idempotency_key, {"status": state_status})
        return {"outcome": state_status, "task_id": task.task_id,
                "draft_id": receipt.draft_id, "receipt": receipt.to_dict()}

    def run_once(self) -> dict:
        """领一张单并处理；无单返回 idle。L2 只进草稿门，不回执。"""
        if not self.onboarding.is_active:
            self._audit("task.reject", None,
                        f"reason=not_active status={self.onboarding.status}")
            return {"outcome": "rejected_not_active", "task_id": "", "draft_id": ""}
        capabilities = {
            "risk_levels": [RISK_L1, RISK_L2],
            "data_class_max": self.config.data_class_max,
            "skills": list(self.onboarding.profile.scopes),
        }
        task = self._with_retry("领单", lambda: self.transport.poll(capabilities))
        if task is None:
            return {"outcome": "idle", "task_id": "", "draft_id": ""}

        seen = self.state.get(task.idempotency_key)
        if seen is not None:
            self._audit("task.claim", task, f"duplicate=1 status={seen.get('status')}")
            if seen.get("status") in ("receipt_pending", "completed",
                                      "failed", "rejected") and seen.get("receipt"):
                receipt = Receipt(**{k: seen["receipt"].get(k, "") for k in
                                     ("task_id", "idempotency_key", "status",
                                      "summary", "draft_id", "reason")})
                self._send_receipt(task, receipt)  # 同幂等键重发回执，不重复执行
                if seen.get("status") == "receipt_pending":
                    self.state.put(task.idempotency_key,
                                   {"status": seen.get("final_status", "completed")})
                return {"outcome": "duplicate", "task_id": task.task_id,
                        "draft_id": receipt.draft_id}
            return {"outcome": "duplicate_pending_approval",
                    "task_id": task.task_id, "draft_id": seen.get("draft_id", "")}

        self._audit("task.claim", task,
                    f"risk={task.risk_level} data_class={task.data_classification} "
                    f"mode={self.config.mode}")
        if not self.config.allows(task.data_classification):
            receipt = Receipt(
                task.task_id, task.idempotency_key, "rejected",
                reason=(f"data_classification={task.data_classification} 超过本实例上限 "
                        f"{self.config.data_class_max}（{self.config.mode} 模式）"),
            )
            self._audit("task.reject", task,
                        f"reason=data_class_exceeds class={task.data_classification} "
                        f"max={self.config.data_class_max}")
            return self._finish(task, receipt, "rejected")

        self._report_progress(task, "已领单，开始处理")
        try:
            content = self._execute(task)
        except TasknetError as exc:
            receipt = Receipt(task.task_id, task.idempotency_key, "failed",
                              reason=str(exc))
            return self._finish(task, receipt, "failed")

        draft = self.drafts.add(
            content, task.target_group or "tasknet", created_by=self.actor,
            reply_to=f"task:{task.idempotency_key}", question=task.title,
            external=task.target_group in self.onboarding.profile.external_groups,
        )
        self._audit("task.draft", task, f"draft={draft['id']} risk={task.risk_level}")
        if task.risk_level == RISK_L2:
            self.state.put(task.idempotency_key, {
                "task_id": task.task_id, "status": "pending_approval",
                "draft_id": draft["id"], "task": task.to_dict(),
            })
            self._report_progress(task, "已起草，等待人工批准（L2 草稿门）")
            return {"outcome": "pending_approval", "task_id": task.task_id,
                    "draft_id": draft["id"]}
        receipt = Receipt(task.task_id, task.idempotency_key, "completed",
                          summary=content, draft_id=draft["id"])
        return self._finish(task, receipt, "completed")

    def _report_progress(self, task: Task, note: str) -> None:
        try:
            self._with_retry(
                "报进度",
                lambda: self.transport.progress(
                    task.task_id, note, task.idempotency_key),
            )
            self._audit("task.progress", task, f"note={note}")
        except TasknetError as exc:
            # 进度报不出去不丢单，但必须留痕（静默错误零容忍）
            self._audit("task.progress", task, f"status=failed error={exc}")

    def _execute(self, task: Task) -> str:
        last: Exception | None = None
        for attempt in range(self.max_attempts):
            try:
                content = self.executor(task)
            except Exception as exc:  # 执行器是部署方回调，失败统一按可重试处理
                last = exc
                if attempt + 1 < self.max_attempts:
                    self._sleep(self.backoff_base * (2 ** attempt))
                continue
            if not isinstance(content, str) or not content.strip():
                raise TasknetError("执行器返回为空")
            return content.strip()
        raise TasknetError(
            f"执行失败（已重试 {self.max_attempts} 次）：{type(last).__name__}: {last}"
        )

    def submit_approved(self, draft_id: str, actor: str) -> dict:
        """L2 草稿人工裁决后交回执：批准才 completed，拒绝回 rejected。

        草稿仍 pending 时拒绝交回执——未经人工批准零回执、零发送。
        """
        if not actor.strip():
            raise TasknetError("操作人不能为空")
        entry = self.state.find_by_draft(draft_id)
        if entry is None:
            raise TasknetError(f"草稿 {draft_id} 不是任务网 L2 草稿")
        if entry.get("status") != "pending_approval":
            raise TasknetError(
                f"任务 {entry.get('task_id')} 状态为 {entry.get('status')}，不能重复交回执"
            )
        task = Task.from_dict(entry["task"])
        draft = self.drafts.get(draft_id)
        if draft["status"] == "pending":
            raise TasknetError(f"草稿 {draft_id} 尚未人工批准，不能交回执")
        if draft["status"] == "rejected":
            self._audit("task.reject", task, f"reason=draft_rejected draft={draft_id}",
                        actor=actor)
            receipt = Receipt(task.task_id, task.idempotency_key, "rejected",
                              draft_id=draft_id, reason="人工批准环节拒绝")
            return self._finish(task, receipt, "rejected")
        if draft["status"] not in ("sendable", "sent"):
            raise TasknetError(f"草稿 {draft_id} 状态为 {draft['status']}，不能交回执")
        self._audit("task.approve", task, f"draft={draft_id}", actor=actor)
        receipt = Receipt(task.task_id, task.idempotency_key, "completed",
                          summary=draft["content"], draft_id=draft_id)
        return self._finish(task, receipt, "completed")
