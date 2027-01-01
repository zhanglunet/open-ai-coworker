"""飞书真接入（公网开源版口径）：企业自建应用机器人。

- 凭据只从环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET /
  FEISHU_VERIFICATION_TOKEN / FEISHU_ENCRYPT_KEY 读取（FeishuAdapter.from_env），
  绝不写文件、日志或提交进仓库；报错只报变量名，不报值。
- 发送：tenant_access_token（缓存 + 提前刷新）+
  POST /open-apis/im/v1/messages?receive_id_type=chat_id。
- 接收：事件订阅 webhook 或长连接（见 feishu_ws），解析 im.message.receive_v1 为 InboundMessage。
  webhook 始终校验 verification token；配置了 Encrypt Key 时另外验签、解密，
  且不再接受明文请求（见 decode_callback 与 feishu_crypto）。
- HTTP 层可注入（transport callable），单测用 mock，不真连飞书；
  真实租户的验收清单和结果见 docs/FEISHU.md（webhook 与加密回调未经真实租户验收）。

发送必须过草稿门：用 drafts.send_draft(queue, draft_id, adapter, authorize)，
只发 sendable 且通过授权检查的草稿，发完标记 sent 并写审计。
"""
from __future__ import annotations

import hmac
import http.client
import itertools
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterator, Mapping

from . import feishu_crypto
from .im import TEXT_TYPES, InboundMessage
from .safe_http import build_opener

DEFAULT_BASE_URL = "https://open.feishu.cn"
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
SEND_PATH = "/open-apis/im/v1/messages?receive_id_type="
REPLY_PATH = "/open-apis/im/v1/messages/{}/reply"
BOT_INFO_PATH = "/open-apis/bot/v3/info"
CHATS_PATH = "/open-apis/im/v1/chats"
SCOPES_PATH = "/open-apis/application/v6/scopes"
MEMBERS_PATH = "/open-apis/im/v1/chats/{}/members"
HISTORY_PATH = "/open-apis/im/v1/messages"
REACTIONS_PATH = "/open-apis/im/v1/messages/{}/reactions"
MESSAGE_PATH = "/open-apis/im/v1/messages/{}"
IMAGES_PATH = "/open-apis/im/v1/images"
FILES_PATH = "/open-apis/im/v1/files"
RESOURCE_PATH = "/open-apis/im/v1/messages/{}/resources/{}"
WIKI_NODE_PATH = "/open-apis/wiki/v2/spaces/get_node"
DOCUMENT_PATH = "/open-apis/docx/v1/documents/{}/raw_content"
BLOCKS_PATH = "/open-apis/docx/v1/documents/{0}/blocks/{0}/children"  # 文档本身就是根块
TABLE_PATH = "/open-apis/bitable/v1/apps/{}/tables/{}"
TASKS_PATH = "/open-apis/task/v2/tasks"
CALENDAR_PATH = "/open-apis/calendar/v4/calendars/primary"
EVENTS_PATH = "/open-apis/calendar/v4/calendars/{}/events"
FREEBUSY_PATH = "/open-apis/calendar/v4/freebusy/batch"
FREEBUSY_ONE_PATH = "/open-apis/calendar/v4/freebusy/list"
APPROVALS_PATH = "/open-apis/approval/v4/approvals/{}"
INSTANCES_PATH = "/open-apis/approval/v4/instances"
MAILS_PATH = "/open-apis/mail/v1/user_mailboxes/{}/messages"
MINUTE_PATH = "/open-apis/minutes/v1/minutes/{}"
MAIL_PAGE = 20  # 飞书一页最多给 20 封
# 审批附件的地址由飞书给出，只从飞书自己的域名下载
_FILE_HOST = re.compile(r"([a-z0-9-]+\.)+(feishu\.cn|feishucdn\.com|larkoffice\.com)")
FREEBUSY_USERS = 10  # 一次最多查几个人
FREEBUSY_PROOF_DAYS = (60, 28)  # 证明看得到某人的日历时，往前、往后看几天；飞书一次最多 90 天
# token 过期前提前刷新的秒数，避免临界过期导致发送失败
TOKEN_REFRESH_MARGIN_SECONDS = 60

# transport(method, url, headers, body) -> 解析后的 JSON dict
Transport = Callable[[str, str, dict, "dict | None"], dict]
# download(url, headers, limit) -> 文件内容；超过 limit 字节抛 FileTooLarge
Download = Callable[[str, dict, int], bytes]
# upload(url, headers, fields, field, filename, data) -> 解析后的 JSON dict；字段和文件按 multipart/form-data 发
Upload = Callable[[str, dict, dict, str, str, bytes], dict]
UPLOAD_SECONDS = 60
DOWNLOAD_SECONDS = 60  # 整个下载的时限；socket 超时只管单次读取


# 飞书卡片上限 30 KB，留出余量
MAX_CARD_BYTES = 28 * 1024


@dataclass(frozen=True)
class CardAction:
    """一次卡片按钮点击。open_id 是飞书认证过的点击人。"""

    open_id: str
    value: dict
    event_id: str = ""


@dataclass(frozen=True)
class ApprovalTask:
    """审批单到了某个审批人手里，或这一步有了变化。open_id 是审批人，自动通过的为空。"""

    code: str
    instance_code: str
    task_id: str
    open_id: str
    status: str
    time: float = 0.0


def _card(title: str, template: str, lines: list[str], buttons: list[dict]) -> dict:
    """卡片 JSON 2.0。正文只用 plain_text：内容不按 Markdown 解释，
    审批人看到的就是原文，不会被伪装成链接或排版。"""
    return {
        "schema": "2.0",
        "config": {"enable_forward": False, "enable_forward_interaction": False},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "body": {
            "elements": [
                {"tag": "div", "text": {"tag": "plain_text", "content": line}} for line in lines
            ] + buttons
        },
    }


def approval_card(
    title: str, lines: list[str], request_id: str, approve_label: str, person_open_id: str = "",
    reject_label: str = "拒绝",
) -> dict:
    """待审批卡片。按钮只带请求 ID 和动作，不带任何身份或权限信息。

    person_open_id 给定时在顶部展示该成员的头像和姓名，由飞书按 ID 显示。
    """
    def button(label: str, style: str, decision: str) -> dict:
        value = {"request_id": request_id, "decision": decision}
        return {
            "tag": "button", "type": style,
            "text": {"tag": "plain_text", "content": label},
            "behaviors": [{"type": "callback", "value": value}],
        }

    card = _card(title, "orange", lines, [
        button(approve_label, "primary", "approve"),
        button(reject_label, "danger", "reject"),
    ])
    if person_open_id:
        card["body"]["elements"].insert(0, {
            "tag": "person", "user_id": person_open_id, "size": "small", "show_name": True,
        })
    return _checked(card)


def _checked(card: dict) -> dict:
    if len(json.dumps(card, ensure_ascii=False).encode("utf-8")) > MAX_CARD_BYTES:
        raise ValueError("内容过长，卡片放不下全文；请缩短后重新发起")
    return card


def notice_card(title: str, lines: list[str], request_id: str = "", label: str = "") -> dict:
    """给一个人看的说明。label 给定时带一个按钮，点了等于同意 request_id 那件事；没有「拒绝」。"""
    buttons = [{
        "tag": "button", "type": "default", "text": {"tag": "plain_text", "content": label},
        "behaviors": [{"type": "callback", "value": {"request_id": request_id, "decision": "approve"}}],
    }] if label else []
    return _checked(_card(title, "blue", lines, buttons))


def toast_response(message: str) -> dict:
    """点击未生效：只提示，原卡片不变。"""
    return {"toast": {"type": "warning", "content": message}}


def done_response(message: str) -> dict:
    """点击已生效，但原卡片还要留着看，不换掉。"""
    return {"toast": {"type": "success", "content": message}}


def decision_response(message: str, lines: list[str], approved: bool) -> dict:
    """裁决已生效：提示并把原卡片换成无按钮的结果。"""
    card = _card(message, "green" if approved else "grey", lines, [])
    return {
        "toast": {"type": "success", "content": message},
        "card": {"type": "raw", "data": card},
    }


class FeishuError(RuntimeError):
    """飞书 API 调用失败（不含任何凭据信息）。code 是飞书错误码，不知道则为 None。"""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class FeishuConfigError(FeishuError):
    """缺少必要的环境变量配置。"""


class FileTooLarge(FeishuError):
    """文件超过大小上限，没有下载完。"""


@dataclass(frozen=True)
class Attachment:
    """消息里的一个文件或一张图片。kind 是 file、image，或读不了的种类（media、audio 等）。"""

    kind: str
    key: str = ""
    name: str = ""


class FeishuVerificationError(FeishuError):
    """回调来源校验失败（token、签名、解密），或未配置校验凭据。"""


def urllib_transport(method: str, url: str, headers: dict, body: dict | None) -> dict:
    """默认 HTTP 传输：纯标准库 urllib，超时 15 秒，不跟随重定向。"""
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with build_opener().open(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise _http_error(method, url, exc) from exc
    except urllib.error.URLError as exc:
        raise FeishuError(f"飞书 API 网络错误：{exc.reason}") from exc


def urllib_upload(url: str, headers: dict, fields: dict, field: str, filename: str, data: bytes) -> dict:
    """默认的文件上传：标准库拼 multipart/form-data。"""
    boundary = uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
             for name, value in fields.items()]
    safe = re.sub(r'[\r\n"\\]', "_", filename)
    parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{safe}"\r\n'
              "Content-Type: application/octet-stream\r\n\r\n".encode(), data, f"\r\n--{boundary}--\r\n".encode()]
    request = urllib.request.Request(
        url, data=b"".join(parts), method="POST",
        headers={**headers, "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with build_opener().open(request, timeout=UPLOAD_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise _http_error("POST", url, exc) from exc
    except urllib.error.URLError as exc:
        raise FeishuError(f"飞书 API 网络错误：{exc.reason}") from exc


def urllib_download(url: str, headers: dict, limit: int) -> bytes:
    """默认的文件下载：边读边数，超过 limit 就停，不相信响应头里写的大小。"""
    deadline, data = time.monotonic() + DOWNLOAD_SECONDS, bytearray()
    try:
        with build_opener().open(urllib.request.Request(url, headers=headers), timeout=15) as response:
            while chunk := response.read1(64 * 1024):
                data += chunk
                if len(data) > limit:
                    raise FileTooLarge("文件超过大小上限")
                if time.monotonic() > deadline:
                    raise FeishuError("下载文件超时")
            if response.length:
                raise FeishuError("文件没有下载完整")
    except urllib.error.HTTPError as exc:
        raise _http_error("GET", url, exc) from exc
    except urllib.error.URLError as exc:
        raise FeishuError(f"飞书 API 网络错误：{exc.reason}") from exc
    except http.client.HTTPException as exc:
        raise FeishuError(f"飞书 API 网络错误：{type(exc).__name__}") from exc
    return bytes(data)


def _http_error(method: str, url: str, exc: urllib.error.HTTPError) -> FeishuError:
    code = _error_code(exc)
    return FeishuError(
        f"飞书 API HTTP {exc.code}（{method} {url.split('?')[0]}）"
        + (f" code={code}" if code is not None else ""), code)


def _error_code(exc: urllib.error.HTTPError) -> int | None:
    """响应体里的飞书错误码。只取数字：原文可能含资源信息，不带进日志。"""
    try:
        code = json.loads(exc.read(64 * 1024)).get("code")
    except (OSError, ValueError, AttributeError):
        return None
    return code if isinstance(code, int) else None


class FeishuAdapter:
    """飞书企业自建应用机器人适配器，实现 im.IMAdapter。"""

    name = "feishu"

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        verification_token: str | None = None,
        transport: Transport | None = None,
        base_url: str = DEFAULT_BASE_URL,
        clock: Callable[[], float] = time.monotonic,
        encrypt_key: str | None = None,
        wall_clock: Callable[[], float] = time.time,
        long_connection: bool = False,
        download: Download | None = None,
        upload: Upload | None = None,
    ):
        if not app_id or not app_secret:
            raise FeishuConfigError("app_id / app_secret 不能为空")
        self._app_id = app_id
        self._app_secret = app_secret
        self._verification_token = verification_token or None
        self._transport = transport or urllib_transport
        self._download = download or urllib_download
        self._upload = upload or urllib_upload
        self._base_url = base_url.rstrip("/")
        self._clock = clock
        self._encrypt_key = encrypt_key or None
        self._wall_clock = wall_clock
        self._long_connection = long_connection
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        transport: Transport | None = None,
        require_verification_token: bool = False,
        long_connection: bool = False,
    ) -> "FeishuAdapter":
        """从环境变量建适配器。缺变量时报错只列变量名，不泄露值。"""
        env = os.environ if env is None else env
        required = ["FEISHU_APP_ID", "FEISHU_APP_SECRET"]
        if require_verification_token:
            required.append("FEISHU_VERIFICATION_TOKEN")
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise FeishuConfigError(
                "缺少环境变量：" + ", ".join(missing)
                + "（在飞书开放平台建企业自建应用后配置，见 docs/FEISHU.md）"
            )
        encrypt_key = env.get("FEISHU_ENCRYPT_KEY") or None
        # 只有接收回调才要解密，发送不受影响
        if require_verification_token and encrypt_key and not feishu_crypto.crypto_available():
            raise FeishuConfigError(
                "已配置 FEISHU_ENCRYPT_KEY，但没有安装 cryptography。"
                "请运行 python3 -m pip install -r requirements-encrypt.txt"
            )
        return cls(
            app_id=env["FEISHU_APP_ID"],
            app_secret=env["FEISHU_APP_SECRET"],
            verification_token=env.get("FEISHU_VERIFICATION_TOKEN") or None,
            transport=transport,
            encrypt_key=encrypt_key,
            long_connection=long_connection,
        )

    @property
    def encrypted(self) -> bool:
        """是否已启用加密回调。"""
        return self._encrypt_key is not None

    # ---- 发送 ----

    def tenant_access_token(self) -> str:
        """取 tenant_access_token，缓存并在过期前提前刷新。"""
        now = self._clock()
        if self._token and now < self._token_expires_at - TOKEN_REFRESH_MARGIN_SECONDS:
            return self._token
        resp = self._transport(
            "POST",
            self._base_url + TOKEN_PATH,
            {"Content-Type": "application/json; charset=utf-8"},
            {"app_id": self._app_id, "app_secret": self._app_secret},
        )
        if resp.get("code") != 0 or not resp.get("tenant_access_token"):
            raise FeishuError(
                f"获取 tenant_access_token 失败：code={resp.get('code')} msg={resp.get('msg')}"
            )
        self._token = resp["tenant_access_token"]
        expire = resp.get("expire") or 7200
        self._token_expires_at = now + float(expire)
        return self._token

    def bot_open_id(self) -> str:
        """本机器人的 open_id，用来判断消息是否 @ 了自己。"""
        resp = self._transport(
            "GET", self._base_url + BOT_INFO_PATH,
            {"Authorization": f"Bearer {self.tenant_access_token()}"}, None,
        )
        open_id = (resp.get("bot") or {}).get("open_id")
        if resp.get("code") != 0 or not open_id:
            raise FeishuError(f"获取机器人信息失败：code={resp.get('code')} msg={resp.get('msg')}")
        return open_id

    # ---- 读群信息（自动了解团队用，见 learning） ----

    def _fetch(
        self, method: str, path: str, what: str, query: dict, body: dict | None = None,
    ) -> dict:
        """调一次接口，返回 data。"""
        headers = {"Authorization": f"Bearer {self.tenant_access_token()}"}
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        url = f"{self._base_url}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        resp = self._transport(method, url, headers, body)
        if resp.get("code") != 0:
            raise FeishuError(
                f"{what}失败：code={resp.get('code')} msg={resp.get('msg')}", resp.get("code"))
        return resp.get("data") or {}

    def _pages(self, path: str, what: str, **params) -> Iterator:
        """逐页取列表接口的 items。"""
        page_token = ""
        while True:
            query = {**params, **({"page_token": page_token} if page_token else {})}
            data = self._fetch("GET", path, what, query)
            yield from data.get("items") or []
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                return

    def granted_scopes(self) -> set[str]:
        """企业已经批准给应用的权限（应用身份的）。这个接口本身不用另开权限。"""
        scopes = self._fetch("GET", SCOPES_PATH, "查询应用权限", {}).get("scopes")
        if not isinstance(scopes, list):
            raise FeishuError("查询应用权限的响应里没有权限列表")
        return {s["scope_name"] for s in scopes
                if s.get("scope_name") and s.get("grant_status") == 1 and s.get("scope_type") != "user"}

    def joined_chats(self) -> list[dict]:
        """机器人所在的群（不含单聊），含 chat_id、name、description、external、tenant_key。"""
        return list(self._pages(CHATS_PATH, "获取所在的群", page_size=100))

    def chat_members(self, chat_id: str) -> dict[str, str]:
        """群成员 open_id -> 姓名，不含机器人。"""
        return {open_id: name for open_id, (name, _) in self.chat_member_tenants(chat_id).items()}

    def chat_member_tenants(self, chat_id: str) -> dict[str, tuple[str, str]]:
        """群成员 open_id -> (姓名, 所在企业的 tenant_key)，不含机器人。"""
        path = MEMBERS_PATH.format(urllib.parse.quote(chat_id, safe=""))
        return {item["member_id"]: (item.get("name") or "", item.get("tenant_key") or "") for item in self._pages(
            path, "获取群成员", member_id_type="open_id", page_size=100) if item.get("member_id")}

    def history(self, chat_id: str, start: float, end: float) -> Iterator[InboundMessage]:
        """群里一段时间内的消息，从早到晚，不含已撤回的。起止只精确到秒。"""
        for item in self._pages(
            HISTORY_PATH, "获取群消息", container_id_type="chat", container_id=chat_id,
            start_time=int(start), end_time=int(end), sort_type="ByCreateTimeAsc", page_size=50,
        ):
            if item.get("deleted"):
                continue
            sender, mentions = item.get("sender") or {}, item.get("mentions") or []
            message_type = item.get("msg_type") or ""
            yield InboundMessage(
                platform=self.name, chat_id=chat_id, sender_id=sender.get("id") or "",
                text=_message_text(message_type, (item.get("body") or {}).get("content")),
                message_id=item.get("message_id") or "", chat_type="group",
                message_type=message_type,
                mentions=tuple(m.get("id") or "" for m in mentions),
                mention_keys=tuple(m.get("key") or "" for m in mentions),
                mention_names=tuple(m.get("name") or "" for m in mentions),
                sender_type=sender.get("sender_type") or "",
                created_at=_seconds(item.get("create_time")),
                reply_to=item.get("parent_id") or "",
                thread_id=item.get("thread_id") or "", root_id=item.get("root_id") or "",
            )

    # ---- 读群里发的文件和图片（只在有人提问时读，见 file_reader） ----

    def attachments(self, message_id: str) -> tuple[str, list[Attachment]]:
        """一条消息所在的群，以及其中的文件和图片。已撤回的抛错。"""
        path = MESSAGE_PATH.format(urllib.parse.quote(message_id, safe=""))
        items = self._fetch("GET", path, "读取消息", {}).get("items") or []
        item = next((i for i in items if i.get("message_id") == message_id), None)
        if item is None or item.get("deleted"):
            raise FeishuError("消息不存在或已撤回", 230110)
        return item.get("chat_id") or "", _attachments(
            item.get("msg_type") or "", (item.get("body") or {}).get("content"))

    def download(self, message_id: str, key: str, kind: str, limit: int) -> bytes:
        """下载消息里的文件（kind 为 file）或图片（image）到内存。"""
        path = RESOURCE_PATH.format(*(urllib.parse.quote(p, safe="") for p in (message_id, key)))
        return self._download(
            f"{self._base_url}{path}?{urllib.parse.urlencode({'type': kind})}",
            {"Authorization": f"Bearer {self.tenant_access_token()}"}, limit)

    # ---- 读云文档和多维表格（只读；能读哪些由档案登记，见 document_reader） ----

    def wiki_node(self, token: str) -> tuple[str, str]:
        """知识库节点对应的实际文档：(类型, token)。"""
        node = self._fetch("GET", WIKI_NODE_PATH, "获取知识库节点", {"token": token}).get("node") or {}
        return node.get("obj_type") or "", node.get("obj_token") or ""

    def document_text(self, token: str) -> str:
        """新版文档的纯文本，不含图片和嵌入的表格。"""
        path = DOCUMENT_PATH.format(urllib.parse.quote(token, safe=""))
        return self._fetch("GET", path, "读取文档", {}).get("content") or ""

    def table_fields(self, app_token: str, table_id: str, view_id: str = "") -> list[dict]:
        """数据表的字段，含 field_name、type、is_hidden。"""
        path = TABLE_PATH.format(*(urllib.parse.quote(p, safe="") for p in (app_token, table_id)))
        view = {"view_id": view_id} if view_id else {}
        return list(self._pages(path + "/fields", "获取表格字段", page_size=100, **view))

    def table_records(
        self, app_token: str, table_id: str, view_id: str, field_names: list[str], limit: int,
    ) -> tuple[list[dict], int]:
        """最多 limit 条记录（不超过 500），以及总数。用 POST 只因为查询条件在请求体里。"""
        path = TABLE_PATH.format(*(urllib.parse.quote(p, safe="") for p in (app_token, table_id)))
        body = {"field_names": field_names, **({"view_id": view_id} if view_id else {})}
        data = self._fetch("POST", path + "/records/search", "读取表格记录", {"page_size": limit}, body)
        items = data.get("items") or []
        return items, max(data.get("total") or 0, len(items) + bool(data.get("has_more")))

    # ---- 写云文档和多维表格（只写经人批准的内容，见 writing） ----
    # client_token 相同的重复请求，飞书按文档说明只执行一次

    def all_records(
        self, app_token: str, table_id: str, view_id: str, field_names: list[str], limit: int,
    ) -> tuple[list[dict], bool]:
        """逐页读，最多约 limit 条，以及是否读全了。人员以 open_id 表示。"""
        path = TABLE_PATH.format(*(urllib.parse.quote(p, safe="") for p in (app_token, table_id)))
        body = {"field_names": field_names, **({"view_id": view_id} if view_id else {})}
        records, page_token = [], ""
        while True:
            query = {"page_size": min(limit, 500), "user_id_type": "open_id",
                     **({"page_token": page_token} if page_token else {})}
            data = self._fetch("POST", path + "/records/search", "读取表格记录", query, body)
            records += data.get("items") or []
            page_token = data.get("page_token") or ""
            if not data.get("has_more"):
                return records, True
            if len(records) >= limit or not page_token:
                return records, False

    def table_record(self, app_token: str, table_id: str, record_id: str) -> dict | None:
        """按 ID 取一条记录；不存在或没有权限返回 None。"""
        path = TABLE_PATH.format(*(urllib.parse.quote(p, safe="") for p in (app_token, table_id)))
        data = self._fetch(
            "POST", path + "/records/batch_get", "读取表格记录", {}, {"record_ids": [record_id]})
        return next((r for r in data.get("records") or [] if r.get("record_id") == record_id), None)

    def add_record(self, app_token: str, table_id: str, fields: dict, client_token: str) -> None:
        path = TABLE_PATH.format(*(urllib.parse.quote(p, safe="") for p in (app_token, table_id)))
        self._fetch("POST", path + "/records", "新增表格记录", {"client_token": client_token},
                    {"fields": fields})

    def update_record(
        self, app_token: str, table_id: str, record_id: str, fields: dict, client_token: str,
    ) -> None:
        """只改 fields 里的字段，其余不动。"""
        path = TABLE_PATH.format(*(urllib.parse.quote(p, safe="") for p in (app_token, table_id)))
        self._fetch("PUT", f"{path}/records/{urllib.parse.quote(record_id, safe='')}", "更新表格记录",
                    {"client_token": client_token}, {"fields": fields})

    def append_text(self, document_id: str, paragraphs: list[str], client_token: str) -> None:
        """在新版文档末尾追加纯文本段落，一次最多 50 段。"""
        self._fetch(
            "POST", BLOCKS_PATH.format(urllib.parse.quote(document_id, safe="")), "追加文档内容",
            {"client_token": client_token},
            {"children": [{"block_type": 2, "text": {"elements": [{"text_run": {"content": text}}]}}
                          for text in paragraphs]})

    # ---- 飞书任务（只建经人批准的，只看自己建的，见 tasking） ----

    def create_task(
        self, title: str, description: str, assignee: str, due: dict, client_token: str,
    ) -> dict:
        """建任务，返回含 guid、url 的任务。assignee 是负责人的 open_id。"""
        task = self._fetch("POST", TASKS_PATH, "建任务", {"user_id_type": "open_id"}, {
            "summary": title, "description": description, "due": due, "client_token": client_token,
            "members": [{"id": assignee, "type": "user", "role": "assignee"}],
        }).get("task") or {}
        if not task.get("guid"):
            raise FeishuError("建任务的响应里没有任务编号")
        return task

    def get_task(self, guid: str) -> dict:
        """任务现在的状态、期限和成员。"""
        path = f"{TASKS_PATH}/{urllib.parse.quote(guid, safe='')}"
        task = self._fetch("GET", path, "读取任务", {"user_id_type": "open_id"}).get("task")
        if not task:
            raise FeishuError("读取任务的响应里没有任务")
        return task

    # ---- 日历（日程建在应用自己的主日历上，只办经人批准的，见 booking） ----

    def free_busy(self, open_ids: list[str], start: float, end: float) -> dict[str, list[tuple[float, float]]]:
        """各人主日历上忙的时段，不含日程内容；最多查两周。查不到的人不在结果里。

        那段时间没有日程的人，飞书的响应里没有，也不报错；应用可用范围以外的人也是这样（2027-01-01 在真实租户查过），
        说不准是没有安排还是看不到。所以给这些人另查较长的一段：查到过安排，证明看得到，那段就是有空；
        一条都没有的算查不到。这里只看有没有，时段不留。
        """
        def iso(timestamp: float) -> str:
            return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")

        def ask(path: str, who: dict, low: float, high: float) -> dict:
            return self._fetch("POST", path, "查询忙闲", {"user_id_type": "open_id"}, {
                **who, "time_min": iso(low), "time_max": iso(high), "only_busy": True, "need_rsvp_status": True})

        found: dict[str, list[tuple[float, float]]] = {}
        for index in range(0, len(open_ids), FREEBUSY_USERS):
            data = ask(FREEBUSY_PATH, {"user_ids": open_ids[index:index + FREEBUSY_USERS]}, start, end)
            for person in data.get("freebusy_lists") or []:
                found[person.get("user_id") or ""] = [
                    tuple(datetime.fromisoformat(item[key]).timestamp() for key in ("start_time", "end_time"))
                    for item in person.get("freebusy_items") or []
                    if item.get("rsvp_status") not in ("decline", "removed")]
        before, after = (days * 86400 for days in FREEBUSY_PROOF_DAYS)
        now = time.time()
        for open_id in open_ids:
            if open_id not in found:
                try:
                    if ask(FREEBUSY_ONE_PATH, {"user_id": open_id}, now - before, now + after).get("freebusy_list"):
                        found[open_id] = []
                except FeishuError as exc:
                    print(f"[meeting] 有一位参会人查不到忙闲：{exc}", file=sys.stderr)
        return found

    def own_calendar(self) -> str:
        """应用自己的主日历 ID。"""
        for item in self._fetch("POST", CALENDAR_PATH, "获取日历", {}).get("calendars") or []:
            if calendar_id := (item.get("calendar") or {}).get("calendar_id"):
                return calendar_id
        raise FeishuError("获取日历的响应里没有日历")

    @staticmethod
    def _event_path(calendar_id: str, event_id: str) -> str:
        return (EVENTS_PATH.format(urllib.parse.quote(calendar_id, safe=""))
                + f"/{urllib.parse.quote(event_id, safe='')}")

    def create_event(
        self, calendar_id: str, title: str, description: str, start: float, end: float, client_token: str,
        open_invite: bool = False,
    ) -> dict:
        """建日程，附飞书视频会议，还不邀请人。client_token 相同的重复请求只建一个。

        open_invite 表示参会人可以自己再加人。
        """
        event = self._fetch(
            "POST", EVENTS_PATH.format(urllib.parse.quote(calendar_id, safe="")), "建日程",
            {"idempotency_key": client_token}, {
                "summary": title, "description": description,
                "start_time": {"timestamp": str(int(start))}, "end_time": {"timestamp": str(int(end))},
                "vchat": {"vc_type": "vc"}, "attendee_ability": "can_invite_others" if open_invite else "can_see_others",
            }).get("event") or {}
        if not event.get("event_id"):
            raise FeishuError("建日程的响应里没有日程编号")
        return event

    def invite(self, calendar_id: str, event_id: str, open_ids: list[str]) -> list[str]:
        """邀请参会人，飞书会通知他们。返回响应里列出的人。"""
        data = self._fetch(
            "POST", self._event_path(calendar_id, event_id) + "/attendees", "邀请参会人",
            {"user_id_type": "open_id"},
            {"attendees": [{"type": "user", "user_id": open_id} for open_id in open_ids],
             "need_notification": True})
        return [a["user_id"] for a in data.get("attendees") or [] if a.get("user_id")]

    def get_event(self, calendar_id: str, event_id: str, attendees: bool = False) -> dict:
        """日程现在的样子。"""
        query = {"user_id_type": "open_id", "need_attendee": "true", "max_attendee_num": 100} if attendees else {}
        event = self._fetch("GET", self._event_path(calendar_id, event_id), "读取日程", query).get("event")
        if not event:
            raise FeishuError("读取日程的响应里没有日程")
        return event

    def move_event(self, calendar_id: str, event_id: str, start: float, end: float) -> None:
        """只改时间，并通知参会人。"""
        self._fetch("PATCH", self._event_path(calendar_id, event_id), "日程改期", {}, {
            "start_time": {"timestamp": str(int(start))}, "end_time": {"timestamp": str(int(end))},
            "need_notification": True})

    def delete_event(self, calendar_id: str, event_id: str, notify: bool = True) -> None:
        self._fetch("DELETE", self._event_path(calendar_id, event_id), "取消日程",
                    {"need_notification": "true" if notify else "false"})

    # ---- 飞书审批（只碰档案登记的几种，见 approval_types）。没有同意、拒绝、转交的接口：那是审批人自己的事 ----

    def approval_definition(self, code: str) -> dict:
        """一种审批的名称、表单控件和节点。"""
        path = APPROVALS_PATH.format(urllib.parse.quote(code, safe=""))
        return self._fetch("GET", path, "读取审批定义", {"user_id_type": "open_id"})

    def subscribe_approval(self, code: str) -> None:
        """让飞书把这种审批的进展推送给本应用。每种审批只需一次，已经订阅过的不算错。"""
        path = APPROVALS_PATH.format(urllib.parse.quote(code, safe="")) + "/subscribe"
        try:
            self._fetch("POST", path, "订阅审批", {})
        except FeishuError as exc:
            if exc.code != 1390007:
                raise

    def approval_instance(self, instance_code: str) -> dict:
        """一张审批单现在的样子，含表单内容。也可以用提交时的 uuid 查。"""
        path = f"{INSTANCES_PATH}/{urllib.parse.quote(instance_code, safe='')}"
        return self._fetch("GET", path, "读取审批单", {"user_id_type": "open_id"})

    def approvals_of(self, code: str, open_id: str, start: float, end: float) -> list[dict]:
        """某人在一段时间（最多 30 天）内提交的某种审批，最多 100 张。飞书说明这里可能有延迟。"""
        data = self._fetch("POST", INSTANCES_PATH + "/query", "查询审批单", {
            "user_id_type": "open_id", "page_size": 100}, {
            "approval_code": code, "user_id": open_id, "instance_status": "ALL",
            "instance_start_time_from": str(int(start * 1000)), "instance_start_time_to": str(int(end * 1000))})
        return [item["instance"] for item in data.get("instance_list") or [] if item.get("instance")]

    def submit_approval(self, code: str, open_id: str, widgets: list[dict], uuid: str) -> str:
        """以 open_id 本人的名义提交，返回审批单编码。须先由本人确认，见 applying。"""
        instance = self._fetch("POST", INSTANCES_PATH, "提交审批", {}, {
            "approval_code": code, "open_id": open_id, "form": json.dumps(widgets, ensure_ascii=False),
            "uuid": uuid}).get("instance_code")
        if not instance:
            raise FeishuError("提交审批的响应里没有审批单编码")
        return instance

    def approval_file(self, url: str, limit: int) -> bytes:
        """下载审批单里的附件。地址自带凭据，不带本应用的 token。"""
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not _FILE_HOST.fullmatch(parts.netloc.lower()):
            raise FeishuError("附件不在飞书的域名下，没有下载")
        return self._download(url, {}, limit)

    # ---- 邮件（只读档案登记的邮箱，见 mailing）。发信的接口只接受用户本人的授权，这里没有 ----

    def mail_ids(self, address: str, limit: int, unread: bool = False) -> list[str]:
        """收件箱里的邮件 ID，按飞书给的顺序，最多 limit 封。"""
        path = MAILS_PATH.format(urllib.parse.quote(address, safe=""))
        items = self._pages(path, "列出邮件", page_size=min(limit, MAIL_PAGE), folder_id="INBOX",
                            **({"only_unread": "true"} if unread else {}))
        return [item for item in itertools.islice(items, limit) if isinstance(item, str) and item]

    def mail(self, address: str, message_id: str, form: str) -> dict:
        """一封邮件。form 为 metadata 时不含正文，为 plain_text_full 时含纯文本正文。不会标为已读。"""
        path = f"{MAILS_PATH.format(urllib.parse.quote(address, safe=''))}/{urllib.parse.quote(message_id, safe='')}"
        message = self._fetch("GET", path, "读取邮件", {"format": form}).get("message")
        if not message:
            raise FeishuError("读取邮件的响应里没有邮件")
        return message

    # ---- 妙记（只读提问人指明的那一份，见 minutes） ----

    def minute(self, token: str) -> dict:
        """一份妙记的标题、所有者（open_id）、时间等，不含内容。"""
        path = MINUTE_PATH.format(urllib.parse.quote(token, safe=""))
        return self._fetch("GET", path, "读取妙记信息", {"user_id_type": "open_id"}).get("minute") or {}

    def minute_transcript(self, token: str, limit: int) -> bytes:
        """妙记的文字记录，纯文本，带发言人和时间。"""
        path = MINUTE_PATH.format(urllib.parse.quote(token, safe="")) + "/transcript"
        query = urllib.parse.urlencode({"need_speaker": "true", "need_timestamp": "true", "file_format": "txt"})
        data = self._download(f"{self._base_url}{path}?{query}",
                              {"Authorization": f"Bearer {self.tenant_access_token()}"}, limit)
        if data.lstrip().startswith(b"{"):  # 出错时可能仍是 HTTP 200，内容是错误信息
            try:
                code = json.loads(data).get("code")
            except ValueError:
                code = None
            if isinstance(code, int) and code != 0:
                raise FeishuError(f"读取妙记文字记录失败：code={code}", code)
        return data

    def send_text(
        self, chat_id: str, content: str, dedup_key: str = "", reply_to: str = ""
    ) -> dict:
        """以机器人身份向群 chat_id 发文本。调用方须先过草稿门；
        例外只有固定文字：进新群时的说明（learning.NOTICE）、回在提问下面的说明（autodraft），和开通功能的通知（notices）。

        dedup_key 作为飞书的 uuid：相同值 1 小时内至多成功发送一次。
        reply_to 给定时回复该消息，发到原消息所在的群。
        """
        return self._send("chat_id", chat_id, "text", {"text": content}, dedup_key, reply_to)

    def react(self, message_id: str, emoji: str) -> None:
        """给一条消息加表情回复。emoji 是飞书的 emoji_type，区分大小写。"""
        path = REACTIONS_PATH.format(urllib.parse.quote(message_id, safe=""))
        self._fetch("POST", path, "添加表情回复", {}, {"reaction_type": {"emoji_type": emoji}})

    def send_private_text(self, open_id: str, content: str, dedup_key: str = "") -> dict:
        """私聊发文本。直接调用只用于系统文案，以及拟给本人看的回信正文（见 mailing）；其余 AI 生成的内容须走草稿门。dedup_key 同 send_text。"""
        return self._send("open_id", open_id, "text", {"text": content}, dedup_key)

    def send_private_card(self, open_id: str, card: dict) -> dict:
        """私聊发审批卡片。"""
        return self._send("open_id", open_id, "interactive", card)

    def upload(self, name: str, data: bytes, image: bool) -> tuple[str, dict]:
        """上传一张图片或一个 PPT，返回可以直接发送的（消息种类，内容）。上传本身不会让任何人看到。"""
        path, fields, field = (IMAGES_PATH, {"image_type": "message"}, "image") if image else (
            FILES_PATH, {"file_type": "ppt", "file_name": name}, "file")
        key = f"{field}_key"
        resp = self._upload(self._base_url + path, {"Authorization": f"Bearer {self.tenant_access_token()}"},
                            fields, field, name, data)
        found = (resp.get("data") or {}).get(key)
        if resp.get("code") != 0 or not found:
            raise FeishuError(f"上传文件失败：code={resp.get('code')} msg={resp.get('msg')}", resp.get("code"))
        return field, {key: found}

    def send_uploaded(self, chat_id: str, message: tuple[str, dict], dedup_key: str, reply_to: str) -> dict:
        """把上传好的文件或图片回复到群里。调用方须先经人批准（见 making）。"""
        return self._send("chat_id", chat_id, *message, dedup_key, reply_to)

    def send_private_uploaded(self, open_id: str, message: tuple[str, dict], dedup_key: str = "") -> dict:
        """把上传好的文件或图片私聊发给审批人过目。"""
        return self._send("open_id", open_id, *message, dedup_key)

    def _send(
        self, id_type: str, receive_id: str, msg_type: str, content: dict,
        dedup_key: str = "", reply_to: str = "",
    ) -> dict:
        if not receive_id or not str(content.get("text", "card")).strip():
            raise ValueError(f"{id_type} 与 content 不能为空")
        body = {"msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False)}
        if reply_to:
            path = REPLY_PATH.format(urllib.parse.quote(reply_to, safe=""))
        else:
            path = SEND_PATH + id_type
            body["receive_id"] = receive_id
        if dedup_key:
            body["uuid"] = dedup_key
        token = self.tenant_access_token()
        resp = self._transport(
            "POST",
            self._base_url + path,
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            body,
        )
        if resp.get("code") != 0:
            raise FeishuError(
                f"飞书发送失败：code={resp.get('code')} msg={resp.get('msg')}", resp.get("code")
            )
        return resp.get("data") or {}

    # ---- 事件接收 ----

    def decode_callback(self, raw: bytes, headers: Mapping[str, str]) -> object:
        """原始请求体 -> 明文 payload。token 由后续解析步骤校验。

        请求体不是 JSON 抛 ValueError（调用方回 400）；来源校验失败抛
        FeishuVerificationError（调用方回 403）。启用加密后：
        - 明文请求一律拒绝，防止降级；
        - 必须带有效签名，唯一例外是请求地址验证（url_verification），
          飞书文档说明它不签名。它只保留回应 challenge 所需的字段，
          不能借这个例外触发消息或审批。
        """
        payload = json.loads(raw.decode("utf-8"))
        encrypted = payload.get("encrypt") if isinstance(payload, dict) else None
        if self._encrypt_key is None:
            if encrypted is not None:
                raise FeishuVerificationError("收到加密请求，但未配置 FEISHU_ENCRYPT_KEY")
            return payload
        if not isinstance(encrypted, str):
            raise FeishuVerificationError("已启用加密，拒绝明文请求")
        signed = headers.get(feishu_crypto.SIGNATURE_HEADER) is not None
        if signed:  # 先验签再解密，不处理来源不明的密文
            try:
                feishu_crypto.verify_signature(
                    headers, raw, self._encrypt_key, self._wall_clock()
                )
            except ValueError as exc:
                raise FeishuVerificationError(f"签名校验失败：{exc}") from exc
        try:
            plain = json.loads(feishu_crypto.decrypt(encrypted, self._encrypt_key).decode("utf-8"))
        except ValueError as exc:  # 含 base64、填充、UTF-8、JSON 错误
            raise FeishuVerificationError("解密失败，请核对 Encrypt Key") from exc
        if signed:
            return plain
        if not isinstance(plain, dict) or plain.get("type") != "url_verification":
            raise FeishuVerificationError("缺少签名，拒绝请求")
        return {key: plain.get(key) for key in ("type", "token", "challenge")}

    def _check_token(self, payload: dict) -> None:
        if self._long_connection:
            # 建连时已用 App Secret 鉴权，这里只核对事件属于本应用
            # 审批事件是 1.0 版格式，没有 header，应用编号在 event 里
            source = payload.get("event" if payload.get("type") == "event_callback" else "header")
            if not isinstance(source, dict) or source.get("app_id") != self._app_id:
                raise FeishuVerificationError("事件不属于本应用")
            return
        if not self._verification_token:
            raise FeishuVerificationError(
                "未配置 FEISHU_VERIFICATION_TOKEN，拒绝处理事件回调"
            )
        header = payload.get("header") or {}
        if not isinstance(header, dict):
            raise FeishuVerificationError("事件 header 格式错误")
        token = header.get("token") or payload.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(
            token.encode("utf-8"), self._verification_token.encode("utf-8")
        ):
            raise FeishuVerificationError("verification token 校验失败，拒绝事件")

    def handle_event(self, payload: dict) -> tuple[int, dict, InboundMessage | None]:
        """处理一个事件回调 payload，返回 (HTTP 状态, 响应体, 消息或 None)。

        url_verification 回 challenge；im.message.receive_v1 解析为
        InboundMessage；其他事件类型忽略（200 空响应）。
        token 校验失败抛 FeishuVerificationError（调用方回 403）。
        """
        if not isinstance(payload, dict):
            raise FeishuVerificationError("事件 payload 不是 JSON 对象")
        self._check_token(payload)
        if payload.get("type") == "url_verification":
            return 200, {"challenge": payload.get("challenge", "")}, None
        message = self._parse_message_event(payload)
        return 200, {}, message

    def parse_event(self, payload: dict) -> InboundMessage | None:
        """IMAdapter 接口：校验并解析，challenge/非消息事件返回 None。"""
        _, _, message = self.handle_event(payload)
        return message

    def parse_card_action(self, payload: dict) -> CardAction | None:
        """解析 card.action.trigger；其他回调返回 None，校验失败抛错。"""
        if not isinstance(payload, dict):
            raise FeishuVerificationError("事件 payload 不是 JSON 对象")
        self._check_token(payload)
        header = payload.get("header") or {}
        if header.get("event_type") != "card.action.trigger":
            return None
        if header.get("app_id") != self._app_id:
            raise FeishuVerificationError("回调不属于本应用")
        event = payload.get("event") or {}
        value = (event.get("action") or {}).get("value")
        return CardAction(
            open_id=(event.get("operator") or {}).get("open_id") or "",
            value=value if isinstance(value, dict) else {},
            event_id=header.get("event_id") or "",
        )

    def parse_recall(self, payload: dict) -> tuple[str, str] | None:
        """解析撤回消息的事件，返回（消息 ID，会话 ID）；其他事件返回 None，校验失败抛错。"""
        if not isinstance(payload, dict):
            raise FeishuVerificationError("事件 payload 不是 JSON 对象")
        self._check_token(payload)
        if (payload.get("header") or {}).get("event_type") != "im.message.recalled_v1":
            return None
        event = payload.get("event") or {}
        return str(event.get("message_id") or ""), str(event.get("chat_id") or "")

    def parse_approval_task(self, payload: dict) -> ApprovalTask | None:
        """解析「审批任务状态变更」；其他事件返回 None，校验失败抛错。"""
        if not isinstance(payload, dict):
            raise FeishuVerificationError("事件 payload 不是 JSON 对象")
        self._check_token(payload)
        event = payload.get("event")
        if payload.get("type") != "event_callback" or not isinstance(event, dict) \
                or event.get("type") != "approval_task":
            return None
        return ApprovalTask(
            *(str(event.get(key) or "") for key in ("approval_code", "instance_code", "task_id", "open_id", "status")),
            time=_seconds(event.get("operate_time")))

    def _parse_message_event(self, payload: dict) -> InboundMessage | None:
        header = payload.get("header") or {}
        event_type = header.get("event_type") or payload.get("event_type")
        event = payload.get("event") or {}
        if event_type != "im.message.receive_v1":
            return None
        message = event.get("message") or {}
        sender = (event.get("sender") or {}).get("sender_id") or {}
        message_type = message.get("message_type") or "text"
        mentions, keys, names = [], [], []
        for mention in message.get("mentions") or []:
            mention_id = (mention.get("id") or {}).get("open_id") or mention.get("name")
            if mention_id:
                mentions.append(mention_id)
                keys.append(mention.get("key") or "")
                names.append(mention.get("name") or "")
        return InboundMessage(
            platform=self.name,
            chat_id=message.get("chat_id", ""),
            sender_id=sender.get("open_id", ""),
            text=_message_text(message_type, message.get("content")),
            message_id=message.get("message_id", ""),
            chat_type=message.get("chat_type", ""),
            message_type=message_type,
            mentions=tuple(mentions),
            mention_keys=tuple(keys),
            mention_names=tuple(names),
            sender_type=(event.get("sender") or {}).get("sender_type") or "",
            created_at=_seconds(message.get("create_time")),
            reply_to=message.get("parent_id") or "",
            thread_id=message.get("thread_id") or "", root_id=message.get("root_id") or "",
        )


def _seconds(milliseconds) -> float:
    try:
        return int(milliseconds or 0) / 1000
    except (TypeError, ValueError):
        return 0.0


def _attachments(message_type: str, raw) -> list[Attachment]:
    """消息内容（JSON 字符串）里的文件和图片，按出现的顺序；没有则为空。"""
    if message_type in ("media", "audio", "sticker", "folder", "merge_forward"):
        return [Attachment(message_type)]
    try:
        content = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return []
    if not isinstance(content, dict):
        return []
    if message_type == "file":
        return [Attachment("file", str(content.get("file_key") or ""), str(content.get("file_name") or ""))]
    if message_type == "image":
        return [Attachment("image", str(content.get("image_key") or ""))]
    if message_type != "post":
        return []
    rows = content.get("content")
    items = [item for row in (rows if isinstance(rows, list) else []) if isinstance(row, list)
             for item in row if isinstance(item, dict)]
    return [Attachment("image", str(item.get("image_key") or "")) if item["tag"] == "img"
            else Attachment("media") for item in items if item.get("tag") in ("img", "media")]


def _message_text(message_type: str, raw) -> str:
    """消息内容（JSON 字符串）里的文字；读不出则为空串。"""
    if message_type not in TEXT_TYPES:
        return ""
    try:
        content = json.loads(raw or "{}")
        text = _post_text(content) if message_type == "post" else content.get("text", "")
    except (ValueError, TypeError, AttributeError):
        return ""
    return text if isinstance(text, str) else ""


def _post_text(content: dict) -> str:
    """富文本里的文字，一段一行，标题在最前。

    @ 在这里也是「@_user_1」占位符，与纯文本消息一致。图片、视频只在另有文字时
    标出位置：只发图片（或只 @ 人加图片）不算写了内容。
    """
    lines, written = [str(content.get("title") or "")], False
    rows = content.get("content")
    for row in rows if isinstance(rows, list) else []:
        line = ""
        for item in row if isinstance(row, list) else []:
            if not isinstance(item, dict):
                continue
            tag, text = item.get("tag"), item.get("text")
            if tag == "at":
                line += str(item.get("user_id") or "")
            elif tag in ("img", "media"):
                line += "（图片）" if tag == "img" else "（视频）"
            elif isinstance(text, str):
                href = item.get("href")
                line += f"[{text}]({href})" if href and href != text else text
                written = written or bool(text.strip())
        lines.append(line)
    if not written and not lines[0].strip():
        lines = [line.replace("（图片）", "").replace("（视频）", "") for line in lines]
    return "\n".join(line for line in lines if line.strip())


def process_webhook(
    payload: dict,
    adapter: FeishuAdapter,
    group_allowlist: list[str] | tuple[str, ...],
    sink: Callable[[InboundMessage], object],
    on_ignored: Callable[[InboundMessage], None] | None = None,
    on_private: Callable[[InboundMessage], bool] | None = None,
    on_card: Callable[[CardAction], dict] | None = None,
    on_recall: Callable[[str, str], None] | None = None,
    on_approval: Callable[[ApprovalTask], None] | None = None,
) -> tuple[int, dict]:
    """webhook 处理核心（与 HTTP 层解耦，便于单测）。

    白名单外的群消息直接忽略（不落盘、不触发后续处理）；
    白名单为空表示不接收任何群消息（fail-close）。
    on_ignored 在消息被忽略时回调，供服务端提示 chat_id。
    on_private 先处理私聊消息（身份绑定），返回 True 表示已处理，
    不再走白名单与落盘。on_card 处理卡片点击并返回响应体。
    on_recall 在有消息被撤回时回调（消息 ID，会话 ID），不看白名单：只会让事情停下。
    on_approval 在审批单有进展时回调；是不是登记过的审批由它自己判断。
    """
    try:
        action = adapter.parse_card_action(payload)
        if action is not None:
            return 200, on_card(action) if on_card is not None else {}
        recalled = adapter.parse_recall(payload)
        if recalled is not None:
            if on_recall is not None and all(recalled):
                on_recall(*recalled)
            return 200, {}
        task = adapter.parse_approval_task(payload)
        if task is not None:
            if on_approval is not None:
                on_approval(task)
            return 200, {}
        status, body, message = adapter.handle_event(payload)
    except FeishuVerificationError:
        return 403, {"error": "verification failed"}
    if message is not None:
        if message.chat_type == "p2p" and on_private is not None and on_private(message):
            return status, body
        if message.chat_id not in group_allowlist:
            if on_ignored is not None:
                on_ignored(message)
            return 200, {"ignored": "chat not in allowlist"}
        sink(message)
    return status, body
