"""模型客户端：OpenAI 兼容的 chat/completions，纯标准库。

只把消息变成一段文字：不传工具，不执行模型返回的任何调用。
谁能调用、发什么内容由 drafting 与 permissions 决定。

- 密钥只从环境变量读取，报错不含密钥、请求内容和服务端返回的原文。
- 只允许 HTTPS（本机地址例外），禁止重定向。
- 空输出、截断、超长一律算失败，不返回半截内容。
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Mapping

from .im import strip_mentions
from .safe_http import build_opener

BASE_URL_ENV = "COWORKER_MODEL_BASE_URL"
API_KEY_ENV = "COWORKER_MODEL_API_KEY"
OPTIONS_ENV = "COWORKER_MODEL_OPTIONS"
IMAGES_ENV = "COWORKER_MODEL_IMAGES"  # 设为 on 表示所用模型能看图
TIMEOUT_ENV = "COWORKER_MODEL_TIMEOUT"
BACKGROUND_TIMEOUT_ENV = "COWORKER_MODEL_BACKGROUND_TIMEOUT"

TIMEOUT_SECONDS = 120  # 有人在等的：提问、写资料、建任务、约会议
BACKGROUND_TIMEOUT_SECONDS = 300  # 没人在等的：定时任务、巡检、自动了解团队
MAX_TIMEOUT_SECONDS = 900
TIMEOUT_GRACE_SECONDS = 0.5
MAX_RETRIES = 2
MAX_RETRY_WAIT_SECONDS = 30
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_CHARS = 2000

# 可由配置补充的参数。用允许名单：工具、联网搜索之类的参数会让
# 服务端替模型执行动作，不能借配置打开。
ALLOWED_OPTIONS = frozenset({
    "max_tokens", "max_completion_tokens", "temperature", "top_p", "seed",
    "frequency_penalty", "presence_penalty", "reasoning_effort",
    "enable_thinking", "thinking",
})


class ModelError(RuntimeError):
    """模型调用失败（不含密钥和消息内容）。输出不能用但服务端报了 token 数的，一并带上。"""

    input_tokens: int | None = None
    output_tokens: int | None = None


class ModelConfigError(ModelError):
    """模型配置缺失或不合法。"""


class _Retryable(Exception):
    def __init__(self, reason: str, wait: float = 0):
        super().__init__(reason)
        self.wait = wait


@dataclass(frozen=True)
class Completion:
    """一次成功的输出。服务端没给 token 数时为 None，不估算。"""

    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parse_base_url(base_url: str) -> tuple[str, str]:
    """校验地址，返回（去掉结尾斜杠的地址，主机名）。"""
    try:
        parts = urllib.parse.urlsplit(base_url.strip())
        host = parts.hostname or ""
        parts.port  # 端口非法时抛 ValueError
    except ValueError:
        raise ModelConfigError("模型服务地址格式错误") from None
    if not host or parts.scheme not in ("https", "http"):
        raise ModelConfigError("模型服务地址须是完整的 https:// 地址")
    if parts.username is not None or parts.query or parts.fragment:
        raise ModelConfigError("模型服务地址不能带账号、查询参数或片段")
    if parts.scheme == "http" and not _is_loopback(host):
        raise ModelConfigError("模型服务地址须用 HTTPS（只有本机地址可用 HTTP）")
    return base_url.strip().rstrip("/"), host


def _timeout_from_env(env: Mapping[str, str], name: str, default: int) -> int:
    text = (env.get(name) or "").strip() or str(default)
    if not re.fullmatch(r"[0-9]{1,4}", text) or not 1 <= int(text) <= MAX_TIMEOUT_SECONDS:
        raise ModelConfigError(f"环境变量 {name} 须是 1 到 {MAX_TIMEOUT_SECONDS} 的整数（秒）")
    return int(text)


def _token_count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


class ModelClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        options: Mapping | None = None,
        timeout: float = TIMEOUT_SECONDS,
        images: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._base_url, self.host = _parse_base_url(base_url)
        self.model = model.strip()
        if not self.model:
            raise ModelConfigError("模型名不能为空")
        self._api_key = api_key.strip()
        # 提前检查：http.client 遇到非法请求头，报错里会带出密钥原文
        if not re.fullmatch(r"[!-~]*", self._api_key):
            raise ModelConfigError("模型密钥含有空白或非 ASCII 字符")
        self._options = dict(options or {})
        unknown = sorted(set(self._options) - ALLOWED_OPTIONS)
        if unknown:
            raise ModelConfigError(f"不支持的模型参数: {unknown}")
        self._timeout = timeout
        self.images = images  # 模型能不能看图；接口查不出来，由管理员写明
        self._sleep = sleep
        # 本机请求不走代理，否则明文请求连同密钥会经过代理服务器
        self._opener = build_opener(use_proxy=not _is_loopback(self.host))

    @classmethod
    def from_env(
        cls, model: str, env: Mapping[str, str] | None = None, background: bool = False, **kwargs
    ) -> "ModelClient":
        """地址、密钥、附加参数（JSON 对象）和等待时间取自环境变量。

        密钥可为空（部分自建服务不需要）。background 表示没人在等结果，可以等得更久。
        """
        env = os.environ if env is None else env
        if not env.get(BASE_URL_ENV):
            raise ModelConfigError(f"缺少环境变量：{BASE_URL_ENV}")
        try:
            options = json.loads(env.get(OPTIONS_ENV) or "{}")
        except ValueError:
            options = None
        if not isinstance(options, dict):
            raise ModelConfigError(f"环境变量 {OPTIONS_ENV} 须是 JSON 对象")
        images = (env.get(IMAGES_ENV) or "off").strip().lower()
        if images not in ("on", "off"):
            raise ModelConfigError(f"环境变量 {IMAGES_ENV} 只能是 on 或 off")
        # 两个都检查：填错了在启动时就报，不等到定时任务运行
        timeout = _timeout_from_env(env, TIMEOUT_ENV, TIMEOUT_SECONDS)
        background_timeout = _timeout_from_env(env, BACKGROUND_TIMEOUT_ENV, BACKGROUND_TIMEOUT_SECONDS)
        kwargs.setdefault("timeout", background_timeout if background else timeout)
        return cls(
            env[BASE_URL_ENV], model, api_key=env.get(API_KEY_ENV, ""), options=options,
            images=images == "on", **kwargs
        )

    def complete(
        self, messages: list[dict], before_send: Callable[[], None] | None = None,
        max_chars: int = MAX_OUTPUT_CHARS,
    ) -> Completion:
        """调用一次模型。429、5xx 和网络错误最多重试 2 次；超时不重试。

        before_send 在每次发送（含重试）前调用，抛错即中止。输出超过 max_chars 字算出错。
        """
        body = {**self._options, "model": self.model, "messages": messages}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        for attempt in range(MAX_RETRIES + 1):
            if before_send is not None:
                before_send()
            try:
                return self._parse(self._post(data), max_chars)
            except _Retryable as exc:
                if attempt == MAX_RETRIES:
                    raise ModelError(f"{exc}（已重试 {MAX_RETRIES} 次）") from None
                self._sleep(min(max(2 ** attempt, exc.wait), MAX_RETRY_WAIT_SECONDS))
        raise AssertionError("unreachable")

    def _post(self, data: bytes) -> bytes:
        """在独立线程里请求，到时间就放弃。

        socket 超时只管单次读写，服务端持续慢速返回时不会触发。被放弃的
        线程是守护线程，结果丢弃；稍留余量，让正常报错先返回。
        """
        results: queue.SimpleQueue = queue.SimpleQueue()

        def run() -> None:
            try:
                results.put((self._request(data), None))
            except Exception as exc:
                results.put((b"", exc))

        threading.Thread(target=run, name="model-request", daemon=True).start()
        try:
            raw, error = results.get(timeout=self._timeout + TIMEOUT_GRACE_SECONDS)
        except queue.Empty:
            raise self._timed_out() from None
        if error is not None:
            raise error
        return raw

    def _timed_out(self) -> ModelError:
        """不重试：同样的内容多半还是超时，服务端却可能每次都计费。"""
        return ModelError(f"模型服务超时：等了 {self._timeout:g} 秒没有返回完整结果")

    def _request(self, data: bytes) -> bytes:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(
            self._base_url + "/chat/completions", data=data, headers=headers, method="POST"
        )
        deadline = time.monotonic() + self._timeout
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return self._read(response, deadline)
        except urllib.error.HTTPError as exc:
            with exc:
                self._raise_http_error(exc, deadline)
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError):
                raise self._timed_out() from None
            raise _Retryable(f"模型服务网络错误：{type(reason).__name__}") from None

    @staticmethod
    def _read(response, deadline: float) -> bytes:
        """限制正文大小；超过时限就停，让被放弃的线程也能退出。"""
        chunks, size = [], 0
        while chunk := response.read1(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise ModelError("模型服务响应过大")
            if time.monotonic() > deadline:
                raise TimeoutError
        return b"".join(chunks)

    def _raise_http_error(self, exc: urllib.error.HTTPError, deadline: float) -> None:
        if 300 <= exc.code < 400:
            raise ModelError(f"模型服务返回重定向 HTTP {exc.code}，已拒绝；请检查服务地址")
        message = f"模型服务 HTTP {exc.code}{self._error_code(exc, deadline)}"
        if exc.code == 429 or exc.code >= 500:
            retry_after = exc.headers.get("Retry-After", "")
            wait = int(retry_after) if re.fullmatch(r"[0-9]{1,6}", retry_after) else 0
            raise _Retryable(message, wait)
        raise ModelError(message)

    def _error_code(self, exc: urllib.error.HTTPError, deadline: float) -> str:
        """只取错误代码：错误说明可能回显密钥片段或消息内容。"""
        try:
            error = json.loads(self._read(exc, deadline))["error"]
            code = error.get("code") or error.get("type")
        except (ModelError, OSError, http.client.HTTPException, ValueError, KeyError,
                TypeError, AttributeError):
            return ""
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z_]{0,63}", code):
            return ""
        return f"（{code}）"

    @classmethod
    def _parse(cls, raw: bytes, max_chars: int = MAX_OUTPUT_CHARS) -> Completion:
        try:
            data = json.loads(raw)
            choice = data["choices"][0]
            text = choice["message"].get("content")
            finish = choice.get("finish_reason")
            usage = data.get("usage")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ModelError("模型服务响应格式不符合 chat/completions") from None
        usage = usage if isinstance(usage, dict) else {}
        tokens = _token_count(usage.get("prompt_tokens")), _token_count(usage.get("completion_tokens"))
        try:
            return Completion(cls._usable_text(text, finish, max_chars), *tokens)
        except ModelError as exc:  # 截断、过长的输出同样花了钱
            exc.input_tokens, exc.output_tokens = tokens
            raise

    @staticmethod
    def _usable_text(text: object, finish: object, max_chars: int = MAX_OUTPUT_CHARS) -> str:
        if finish == "length":
            raise ModelError("模型输出被截断，请调大输出长度上限")
        if finish not in (None, "stop"):
            raise ModelError("模型没有正常结束输出（可能被内容过滤或要求调用工具）")
        if not isinstance(text, str):
            raise ModelError("模型没有返回文字")
        if len(text) > max_chars:  # 先限长，避免超长文本拖慢标签处理
            raise ModelError(f"模型输出超过 {max_chars} 字")
        text = strip_mentions(text).strip()
        if not text:
            raise ModelError("模型输出为空")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise ModelError("模型输出含有无效字符") from None
        return text
