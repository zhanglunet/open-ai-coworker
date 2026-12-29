"""只读后台的网页服务，见 docs/WEB-DESIGN.md。

独立进程，只监听本机；内网访问须经 HTTPS 反向代理。除登录和退出外只接受读取请求，
从不写数据目录：会话和「登录码已用」都在内存里，重启后全部失效。
登录成败和错误写到标准错误，由 systemd 等收走。
"""
from __future__ import annotations

import ipaddress
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from .web_data import View
from .web_login import supervisor_for_login
from .web_pages import PAGES, STYLE, login_page, message_page, render

SESSION_SECONDS = 8 * 3600
MAX_BODY_BYTES = 1024
IDLE_SECONDS = 15
COOKIE = "coworker_web"
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; "
                               "base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # 不能用 no-referrer：那样浏览器提交登录表单时 Origin 是 null，分不清来源
    "Referrer-Policy": "same-origin",
}


@dataclass(frozen=True)
class Session:
    person_id: str  # 空表示管理员
    name: str
    expires_at: float


class Sessions:
    """登录码换会话，以及每次请求时核对会话仍然有效。"""

    def __init__(self, store, clock: Callable[[], float] = time.time):
        self._store = store
        self._clock = clock
        self._started = clock()
        self._lock = threading.Lock()
        self._used: dict[str, float] = {}  # 登录码的哈希 -> 过期时间
        self._sessions: dict[str, Session] = {}

    def _allowed(self, person_id: str) -> bool:
        """管理员的会话到期前一直有效；上级须仍是档案固定的那个人，绑定没有停用。"""
        if not person_id:
            return True
        current = supervisor_for_login(self._store.coworker, self._store.approvals)
        return current is not None and current["id"] == person_id

    def login(self, code: str) -> tuple[str, Session] | None:
        """登录码有效时返回（会话令牌, 会话）。同一个码只能用一次。"""
        record = self._store.login_codes.find(code)
        now = self._clock()
        # 启动前发的码不知道用没用过，一律不认
        if record is None or record["issued_at"] < self._started or not self._allowed(record["person_id"]):
            return None
        with self._lock:
            self._used = {key: until for key, until in self._used.items() if until > now}
            self._sessions = {key: s for key, s in self._sessions.items() if s.expires_at > now}
            if record["hash"] in self._used:
                return None
            self._used[record["hash"]] = record["expires_at"]
            token = secrets.token_urlsafe(32)
            session = Session(record["person_id"], record["name"], now + SESSION_SECONDS)
            self._sessions[token] = session
        return token, session

    def get(self, token: str) -> Session | None:
        with self._lock:
            session = self._sessions.get(token)
        if session is None:
            return None
        if session.expires_at <= self._clock() or not self._allowed(session.person_id):
            self.logout(token)
            return None
        return session

    def logout(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)


def check_host(host: str) -> str:
    """只允许本机的 IPv4 地址，免得没有 HTTPS 就开放到网络上。"""
    try:
        if host == "localhost" or ipaddress.IPv4Address(host).is_loopback:
            return host
    except ValueError:
        pass
    raise ValueError(f"后台只能监听本机的 IPv4 地址（如 127.0.0.1），不能是 {host}；内网访问请用 HTTPS 反向代理，见 docs/WEB-DESIGN.md")


def check_public_url(url: str) -> str:
    """返回「https://主机[:端口]」；没填为空串。"""
    if not url:
        return ""
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/")
            or parts.query or parts.fragment or parts.username is not None):
        raise ValueError("--public-url 须是 https 开头、不带路径的网址，如 https://coworker.example.com")
    return f"https://{parts.netloc.lower()}"


class Server(ThreadingHTTPServer):
    request_queue_size = 64  # 默认 5，几个人同时打开时会有连接被拒


def make_server(store, host: str, port: int, public_url: str = "",
                clock: Callable[[], float] = time.time) -> ThreadingHTTPServer:
    check_host(host)
    public_url = check_public_url(public_url)
    sessions = Sessions(store, clock)

    class Handler(BaseHTTPRequestHandler):
        timeout = IDLE_SECONDS
        server_version, sys_version = "coworker", ""

        def do_GET(self):  # noqa: N802
            self._guard(self._get)

        def do_POST(self):  # noqa: N802
            self._guard(self._post)

        def _guard(self, action: Callable[[], None]) -> None:
            if self.headers.get("Host", "").lower() not in hosts:  # 防 DNS 重绑定
                self._send(HTTPStatus.MISDIRECTED_REQUEST, message_page("网址不对", "请用管理员给的网址打开后台。"))
                return
            try:
                action()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except Exception as exc:  # 数据文件损坏等；页面上不显示细节
                print(f"[web] {urlsplit(self.path).path} 出错：{type(exc).__name__}: {exc}", file=sys.stderr)
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR,
                           message_page("这一页打不开", "读取数据时出错，请管理员查看后台日志。"))

        def _token(self) -> str:
            try:
                found = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            except CookieError:
                return ""
            return found.value if found else ""

        def _get(self) -> None:
            parts = urlsplit(self.path)
            if parts.path == "/style.css":
                self._send(HTTPStatus.OK, STYLE, "text/css")
                return
            session = sessions.get(self._token())
            if session is None:
                if parts.path == "/login":
                    self._send(HTTPStatus.OK, login_page())
                else:
                    self._redirect("/login")
            elif parts.path == "/login":
                self._redirect("/")
            elif parts.path not in PAGES:
                self._send(HTTPStatus.NOT_FOUND, message_page("没有这一页", "网址可能写错了。"))
            else:
                params = {key: values[0] for key, values in parse_qs(parts.query).items()}
                self._send(HTTPStatus.OK, render(View(store, clock), parts.path, params, session.name))

        def _post(self) -> None:
            self.close_connection = True  # 被拒绝的请求体不读，连接不能再用
            origin = self.headers.get("Origin", "").lower()
            if origin not in origins:
                self._send(HTTPStatus.FORBIDDEN, message_page("没有执行", "请求不是从后台页面发出的。"))
                return
            length = self.headers.get("Content-Length", "")
            if not (length.isascii() and length.isdigit()) or int(length) > MAX_BODY_BYTES:
                self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, message_page("没有执行", "提交的内容不对。"))
                return
            body = self.rfile.read(int(length)).decode("utf-8", "replace")
            path = urlsplit(self.path).path
            if path == "/logout":
                sessions.logout(self._token())
                self._redirect("/login", self._cookie("", 0, origin))
            elif path == "/login":
                result = sessions.login(parse_qs(body).get("code", [""])[0])
                if result is None:
                    print("[web] 登录失败：登录码无效、过期或用过", file=sys.stderr)
                    self._send(HTTPStatus.FORBIDDEN, login_page("登录码无效、过期或已经用过，请重新要一个。"))
                    return
                token, session = result
                print(f"[web] {session.name} 已登录（{'直属上级' if session.person_id else '管理员'}）", file=sys.stderr)
                self._redirect("/", self._cookie(token, SESSION_SECONDS, origin))
            else:
                self._send(HTTPStatus.NOT_FOUND, message_page("没有这一页", "后台只能看，不能改。"))

        @staticmethod
        def _cookie(value: str, seconds: int, origin: str) -> str:
            return (f"{COOKIE}={value}; Path=/; Max-Age={seconds}; HttpOnly; SameSite=Strict"
                    + ("; Secure" if origin.startswith("https:") else ""))

        def _redirect(self, path: str, cookie: str = "") -> None:
            self._send(HTTPStatus.SEE_OTHER, "", extra={
                "Location": path, **({"Set-Cookie": cookie} if cookie else {})})

        def _send(self, status: int, text: str, kind: str = "text/html", extra: dict | None = None) -> None:
            data = text.encode("utf-8", "replace")
            self.send_response(status)
            for key, value in {"Content-Type": f"{kind}; charset=utf-8", "Content-Length": str(len(data)),
                               **HEADERS, **(extra or {})}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args) -> None:
            pass

    server = Server((host, port), Handler)
    port = server.server_address[1]
    hosts = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", host)}
    origins = {f"http://{name}" for name in hosts}
    if public_url:
        hosts.add(urlsplit(public_url).netloc)
        origins.add(public_url)
    return server


def serve(store, host: str, port: int, public_url: str = "") -> int:
    if not store.coworker.exists():
        print("尚未初始化：先运行 init 建档案", file=sys.stderr)
        return 1
    try:
        server = make_server(store, host, port, public_url)
    except (OSError, ValueError, OverflowError) as exc:
        print(f"后台没有启动：{exc}", file=sys.stderr)
        return 1
    print(f"后台监听 http://{host}:{server.server_address[1]}（只读；启动之前发的登录码无效）", flush=True)
    if public_url:
        print(f"对外网址：{public_url}（须由反向代理提供 HTTPS）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
