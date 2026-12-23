"""禁止重定向的 HTTP 打开器，凡是携带凭据的请求都用它。

urllib 默认跟随重定向时会把 Authorization 头原样带到另一个主机，
等于泄露凭据。这里遇到 3xx 一律抛 HTTPError。
"""
from __future__ import annotations

import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_opener(use_proxy: bool = True) -> urllib.request.OpenerDirector:
    """use_proxy 为假时忽略代理环境变量（访问本机服务用）。"""
    handlers: list = [_NoRedirect()]
    if not use_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)
