"""飞书长连接：主动连到飞书接收事件和卡片点击，不需要公网入口。

用官方 SDK lark-oapi（可选依赖，requirements-ws.txt），只在 serve-ws 时导入。
SDK 只负责建连、鉴权和重连；收到的内容原样交给与 webhook 相同的处理流程，
消息仍须过白名单，点击仍须过审批检查。

依赖了 SDK 的几处内部接口（下面标了「内部」），所以版本固定；升级时先跑
tests/test_feishu_ws.py。
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from .feishu import DEFAULT_BASE_URL

SDK_VERSION = "1.10.0"
# 断开这么久还没连上就退出，由 systemd 等重启。SDK 遇到凭据失效之类的错误会停止
# 重连但不退出进程，不这样处理就会一直收不到消息也没人知道。
MAX_OFFLINE_SECONDS = 10 * 60
POLL_SECONDS = 1.0

# process(payload) -> (HTTP 风格的状态, 响应体, 响应之后要做的事)
Process = Callable[[dict], "tuple[int, dict, Callable[[], None]]"]


class LongConnectionError(RuntimeError):
    """长连接无法使用（不含凭据）。"""


def _load_sdk():
    from importlib.metadata import PackageNotFoundError, version

    try:
        installed = version("lark-oapi")
    except PackageNotFoundError:
        raise LongConnectionError(
            "没有安装飞书 SDK。请运行 python3 -m pip install --require-hashes "
            "-r requirements-ws.txt"
        ) from None
    if installed != SDK_VERSION:
        raise LongConnectionError(f"飞书 SDK 须是 {SDK_VERSION}，当前是 {installed}")
    import lark_oapi
    from lark_oapi.ws import client

    return lark_oapi, client


def uses_proxy() -> bool:
    """本机是否配置了 HTTPS 代理。SDK 建立长连接时不走代理。"""
    return "https" in urllib.request.getproxies()


class _Bridge:
    """代替 SDK 的事件分发器：拿到原始内容，交给本项目的处理流程。"""

    def __init__(self, process: Process, later: Callable[[Callable[[], None]], None]):
        self._process = process
        self._later = later

    def _do_without_validation(self, raw: bytes) -> dict | None:  # 内部：SDK 收到事件时调用
        payload = json.loads(raw.decode("utf-8"))
        status, body, after = self._process(payload)
        self._later(after)  # 飞书要求 3 秒内响应，发消息放到后台
        if status != 200:
            raise LongConnectionError(f"事件未通过检查（{status}）")
        header = payload.get("header") or {}
        # 只有卡片点击需要响应内容；普通事件与 SDK 自带的处理一样不带内容
        return body if header.get("event_type") == "card.action.trigger" else None


def _run_logged(after: Callable[[], None]) -> None:
    try:
        after()
    except Exception as exc:  # 线程池会吞掉异常，这里留下记录
        print(f"[ws] 后续处理出错：{type(exc).__name__}: {exc}", file=sys.stderr)


class LongConnection:
    def __init__(
        self, app_id: str, app_secret: str, process: Process, domain: str = DEFAULT_BASE_URL,
        max_offline: float = MAX_OFFLINE_SECONDS, poll: float = POLL_SECONDS,
    ):
        lark, self._sdk = _load_sdk()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="feishu-after")
        self._client = lark.ws.Client(
            app_id, app_secret, domain=domain,
            event_handler=_Bridge(process, lambda after: self._pool.submit(_run_logged, after)),
            # INFO 会把带访问密钥的连接地址写进日志，DEBUG 会写消息内容
            log_level=lark.LogLevel.WARNING,
        )
        self._max_offline = max_offline
        self._poll = poll
        self._stop = threading.Event()
        self._error: BaseException | None = None

    @property
    def connected(self) -> bool:
        return self._client._conn is not None  # 内部

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        """阻塞运行，直到 stop()、Ctrl-C，或长时间连不上（抛 LongConnectionError）。"""
        thread = threading.Thread(target=self._run_client, name="feishu-ws", daemon=True)
        thread.start()
        online, last_seen = False, time.monotonic()
        try:
            while not self._stop.wait(self._poll):
                if self.connected != online:
                    online = not online
                    print("[ws] 已连上飞书" if online else "[ws] 连接断开，正在重连")
                if online:
                    last_seen = time.monotonic()
                elif not thread.is_alive():
                    raise LongConnectionError(f"连接飞书失败：{self._error}")
                elif time.monotonic() - last_seen > self._max_offline:
                    raise LongConnectionError(
                        f"超过 {self._max_offline:.0f} 秒没有连上飞书，已退出，请检查网络和凭据")
        finally:
            self._cancel()
            thread.join(5)
            self._pool.shutdown(wait=True)  # 已批准的草稿要发完

    def _run_client(self) -> None:
        loop = self._sdk.loop  # 内部：SDK 用模块级事件循环
        try:
            self._client.start()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._error = exc
        try:  # 正常关闭，免得飞书以为连接还在、继续往这里推送
            loop.run_until_complete(asyncio.wait_for(self._client._disconnect(), 3))
            rest = asyncio.all_tasks(loop)
            for task in rest:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*rest, return_exceptions=True))
        except Exception:
            pass

    def _cancel(self) -> None:
        loop = self._sdk.loop

        def cancel() -> None:
            for task in asyncio.all_tasks(loop):
                task.cancel()

        if loop.is_running():
            loop.call_soon_threadsafe(cancel)
