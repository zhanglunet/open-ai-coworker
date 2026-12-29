"""上网搜索：认出「上网查：……」、检查搜索词能不能发出去、调用博查搜索（方案见 docs/MODEL-DESIGN.md）。

只连博查的搜索接口，不打开结果里的网页，所以不能借它访问内网。搜索词是提问人写的原文，不由模型
改写。密钥只从环境变量读取；报错不含密钥、搜索词和服务端返回的说明。能不能搜由 permissions 判定，
次数上限见 usage，怎么根据结果回答见 search_answer。
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from .im import strip_mentions
from .safe_http import build_opener

HOST = "api.bocha.cn"  # 写进档案，换服务要重新入职审批
API_KEY_ENV = "COWORKER_SEARCH_API_KEY"
BLOCKED_WORDS_ENV = "COWORKER_SEARCH_BLOCKED_WORDS"

MAX_QUERY_CHARS = 100
MAX_PAGES = 5
FETCH_COUNT = 10  # 多要几条，去掉没有摘要或网址不合格的还够用
MAX_TITLE_CHARS = 60
MAX_SNIPPET_CHARS = 1200
MAX_URL_CHARS = 500
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 15
RETRY_WAIT_SECONDS = 1.5  # 试用账号每秒只能搜 1 次，几个群同时搜会撞上

BLOCKED_NOTICE = ("这次没有上网搜：搜索词会发给外部的搜索服务，里面可能有内部信息"
                  "（人名、资料名称、联系方式、链接，或管理员设的禁用词）。请去掉后重新 @ 我。")
TOO_LONG_NOTICE = f"这次没有上网搜：搜索词最多 {MAX_QUERY_CHARS} 字，请写短一些后重新 @ 我。"
FAILED_NOTICE = "上网搜索没有成功，所以没有回答。可以稍后再试；一直不行的话，请联系管理员。"

# 冒号必须有，否则「上网查得到吗」这类普通提问也会被发出去
_REQUEST = re.compile(
    r"(?:请|麻烦)?(?:你|帮我|帮忙)?(?:上网|联网|网上)(?:查|搜|搜索|查询)(?:一下|一查|一搜)?\s*[：:]\s*(?P<query>\S.*)",
    re.DOTALL)
_PRIVATE = (
    ("mention", re.compile(r"@")),  # 邮箱，或 @ 了别人
    ("link", re.compile(r"https?:|www\.|feishu\.|larkoffice\.", re.IGNORECASE)),
    ("ip", re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")),
    ("number", re.compile(r"\d(?:[ -]?\d){9,}")),  # 手机号、证件号、账号、订单号
    ("id", re.compile(r"(?<![a-z])(?:oc|ou|om|on|cli)_[0-9a-z]{6,}", re.IGNORECASE)),
)


class SearchError(RuntimeError):
    """没搜成（不含密钥、搜索词）。notice 是可以直接发给提问人的固定文字。"""

    notice = FAILED_NOTICE


class QueryRefused(ValueError):
    """搜索词不能发出去。"""

    def __init__(self, reason: str, notice: str = BLOCKED_NOTICE):
        super().__init__(reason)
        self.notice = notice


class _Busy(Exception):
    """搜索服务说太频繁了，可以马上再试一次。"""


@dataclass(frozen=True)
class Page:
    """一条搜索结果。都是网页上的文字，不可信。"""

    title: str
    url: str
    snippet: str
    site: str = ""
    date: str = ""


def parse_request(text: str) -> str | None:
    """「上网查：……」返回要搜的内容，其余返回 None，当普通提问。只按固定说法识别，不调用模型。"""
    match = _REQUEST.fullmatch(text.strip())
    return " ".join(match["query"].split()) if match else None


def _fold(text: str) -> str:
    """比对用：全角半角、大小写、空白和隐形字符的差别都不算。"""
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(c for c in text if not c.isspace() and unicodedata.category(c) != "Cf")


def blocked_words(env: Mapping[str, str] | None = None) -> list[str]:
    """管理员设的禁用词，如客户名、项目代号，用逗号分隔。"""
    raw = (os.environ if env is None else env).get(BLOCKED_WORDS_ENV, "")
    return [word.strip() for word in re.split(r"[,，]", raw) if word.strip()]


def check_query(query: str, private: Iterable[str]) -> None:
    """搜索词里有不能发出去的内容就抛 QueryRefused。private 是人名、资料名称和禁用词。

    原因只写是哪一类，不写是哪个词：别的群登记了什么、谁在名册里，不能借此试出来。
    """
    if len(query) > MAX_QUERY_CHARS:
        raise QueryRefused(f"搜索词超过 {MAX_QUERY_CHARS} 字", TOO_LONG_NOTICE)
    plain = "".join(c for c in unicodedata.normalize("NFKC", query) if unicodedata.category(c) != "Cf")
    for kind, pattern in _PRIVATE:
        if pattern.search(plain):
            raise QueryRefused(f"搜索词里可能有内部信息（{kind}），没有搜")
    folded = _fold(query)
    # 单字的名称到处都会碰上，不比
    if any(len(word := _fold(item)) > 1 and word in folded for item in private):
        raise QueryRefused("搜索词里有人名、资料名称或禁用词，没有搜")


def _clean(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(strip_mentions(value[:limit * 4]).split())
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs"))
    return text if len(text) <= limit else text[:limit] + "…"


def safe_url(value: object) -> str:
    """能放进群消息的公开网址；认不准的返回空串。只用来展示，程序不访问。"""
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS:
        return ""
    try:
        value = urllib.parse.quote(value.strip(), safe="%/:=&?~#+!$,;'@()*[]")
        parts = urllib.parse.urlsplit(value)
        host, _ = parts.hostname or "", parts.port
    except ValueError:  # 含无法编码的字符，或端口不对
        return ""
    if (len(value) > MAX_URL_CHARS or parts.scheme not in ("http", "https") or "@" in parts.netloc
            or not re.fullmatch(r"[a-z0-9.-]+\.[a-z][a-z0-9-]*", host)
            or host.endswith((".local", ".internal", ".lan", ".localhost"))):
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return value
    return ""


class SearchClient:
    def __init__(
        self, api_key: str, base_url: str = f"https://{HOST}/v1",
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._key = api_key.strip()
        # 提前检查：http.client 遇到非法请求头，报错里会带出密钥原文
        if not re.fullmatch(r"[!-~]+", self._key):
            raise SearchError(f"环境变量 {API_KEY_ENV} 没有设，或含有空白、非 ASCII 字符")
        self._url = base_url + "/web-search"
        self.host = urllib.parse.urlsplit(base_url).hostname or ""
        self._sleep = sleep
        self._opener = build_opener()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "SearchClient":
        return cls((os.environ if env is None else env).get(API_KEY_ENV, ""))

    def search(self, query: str, before_send: Callable[[], None] = lambda: None) -> list[Page]:
        """搜一次，最多返回 MAX_PAGES 条。before_send 在每次发送前调用，抛错即中止。

        只有「太频繁」会再试一次；超时不重试，服务端可能已经计费。
        """
        data = json.dumps({"query": query, "summary": True, "count": FETCH_COUNT},
                          ensure_ascii=False).encode("utf-8")
        for last in (False, True):
            before_send()
            try:
                return self._parse(self._post(data))
            except _Busy:
                if last:
                    raise SearchError("搜索服务说请求太频繁（HTTP 429），已重试 1 次") from None
                self._sleep(RETRY_WAIT_SECONDS)
        raise AssertionError("unreachable")

    def _post(self, data: bytes) -> bytes:
        request = urllib.request.Request(self._url, data=data, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self._key}"})
        deadline = time.monotonic() + TIMEOUT_SECONDS
        try:
            with self._opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                chunks, size = [], 0
                while chunk := response.read1(65536):
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise SearchError("搜索服务的响应过大")
                    if time.monotonic() > deadline:
                        raise SearchError("搜索服务超时")
                return b"".join(chunks)
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code == 429:
                    raise _Busy from None
                hint = {401: "，密钥不对", 403: "，可能是余额或试用次数用完"}.get(exc.code, "")
                raise SearchError(f"搜索服务 HTTP {exc.code}{hint}") from None
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise SearchError(f"搜索服务网络错误：{type(reason).__name__}") from None

    @staticmethod
    def _parse(raw: bytes) -> list[Page]:
        try:
            body = json.loads(raw)
            code = str(body.get("code"))
            if code == "429":
                raise _Busy
            if code != "200":
                raise SearchError(f"搜索服务返回错误（{code if re.fullmatch('[0-9]{1,6}', code) else '未知代码'}）")
            items = (body["data"].get("webPages") or {}).get("value") or []
            if not isinstance(items, list):
                raise TypeError
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise SearchError("搜索服务的响应格式不对") from None
        pages: list[Page] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            url = safe_url(item.get("url"))
            snippet = _clean(item.get("summary") or item.get("snippet"), MAX_SNIPPET_CHARS)
            if not url or not snippet or url in [page.url for page in pages]:
                continue
            date = item.get("datePublished")
            date = date[:10] if isinstance(date, str) and re.match(r"\d{4}-\d{2}-\d{2}", date) else ""
            pages.append(Page(_clean(item.get("name"), MAX_TITLE_CHARS) or "（没有标题）", url, snippet,
                              _clean(item.get("siteName"), 30), date))
        return pages[:MAX_PAGES]
