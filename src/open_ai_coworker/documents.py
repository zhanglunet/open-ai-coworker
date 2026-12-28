"""云文档和多维表格的登记：哪些能读、哪些能写、各供哪些群使用（方案见 docs/MODEL-DESIGN.md）。

登记写在档案里，随入职审批批准；没登记给本群的一律不读，群成员贴出链接也不读。
能读不等于能写：可写的群另外登记，每次写入还要直属上级逐条批准（见 writing）。
飞书没有让应用查「某个人能不能看这份文档」的接口，所以默认按「登记的群里人人可看」来审批；
不是人人可看的，登记时另外限定谁能问，或只给提问人本人的行（restricted）。限定了的只在点名时读，
答案私聊发给提问人，不能写；对不能问的人，和没有登记一样。
本模块只认链接、不访问网络，读取见 document_reader。
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass

DOCX = "docx"
WIKI = "wiki"
TABLE = "base"

MAX_NAME_CHARS = 30
MAX_PER_GROUP = 5  # 没点名时会全部读取并发给模型

_HOST = re.compile(r"([a-z0-9-]+\.)*(feishu\.cn|larkoffice\.com)")
_PATH = re.compile(r"/(docx|wiki|base)/([A-Za-z0-9]+)/?")
# 群消息里的飞书文档链接，含第一版还不支持的种类，用来说明「没有打开」
_LINK = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*(?:feishu\.cn|larkoffice\.com)"
    r"/(?:docx|docs|wiki|base|sheets|file|slides|mindnotes|minutes)/[A-Za-z0-9]+[A-Za-z0-9=&?_%./#-]*",
    re.IGNORECASE)


@dataclass(frozen=True)
class Link:
    kind: str
    token: str
    table: str = ""
    view: str = ""


def parse_link(url: str) -> Link:
    """认出一个能读的飞书文档链接；认不出抛 ValueError。"""
    parts = urllib.parse.urlsplit(url.strip())
    path = _PATH.fullmatch(parts.path)
    if parts.scheme != "https" or not _HOST.fullmatch(parts.netloc.lower()) or path is None:
        raise ValueError("只支持飞书新版文档、知识库和多维表格的网页链接（https 开头）")
    query = urllib.parse.parse_qs(parts.query)
    table, view = (query.get(key, [""])[0] for key in ("table", "view"))
    for value in (table, view):
        if not re.fullmatch(r"[A-Za-z0-9]*", value):
            raise ValueError("链接里的数据表或视图编号不对，请从浏览器地址栏重新复制")
    if path[1] == TABLE and not table:
        raise ValueError("多维表格的链接须指明数据表：在浏览器里打开那张表，再复制地址栏的链接")
    return Link(path[1], path[2], table, view)


@dataclass(frozen=True)
class Document:
    """档案里登记的一份资料。url 只留定位所需的部分，审批卡片上原样展示。"""

    name: str
    url: str
    groups: tuple[str, ...]
    write_groups: tuple[str, ...] = ()  # 可以在哪些群里请它写这份资料
    askers: tuple[str, ...] = ()  # 只有这些人能问，填名册里的姓名；空表示群里人人能问
    own_column: str = ""  # 表格的人员列：只读这一列里有提问人本人的行；空表示整张表

    @classmethod
    def create(cls, name: str, url: str, groups, write_groups=(), askers=(), own_column="") -> "Document":
        if not isinstance(name, str) or not isinstance(url, str):
            raise ValueError("资料的名称和链接必须是文字")
        name = name.strip()
        if not name or len(name) > MAX_NAME_CHARS or re.search(r"[「」\n]", name):
            raise ValueError(f"资料名称须为 1 到 {MAX_NAME_CHARS} 字，不能换行或含「」")
        link = parse_link(url)
        query = {key: value for key, value in (("table", link.table), ("view", link.view)) if value}
        parts = urllib.parse.urlsplit(url.strip())
        clean = f"https://{parts.netloc.lower()}/{link.kind}/{link.token}"
        if not isinstance(own_column, str):
            raise ValueError(f"资料「{name}」的人员列必须是文字")
        own_column = own_column.strip()
        groups, write_groups, askers = (
            tuple(dict.fromkeys(g.strip() for g in items if g.strip()))
            for items in (groups, write_groups, askers))
        if not groups:
            raise ValueError(f"资料「{name}」须写明供哪些群使用")
        if unknown := [g for g in write_groups if g not in groups]:
            raise ValueError(f"资料「{name}」要先登记给这些群读，才能授权写：{unknown}")
        if own_column and (link.kind == DOCX or not link.table):
            raise ValueError(f"资料「{name}」不是写明了数据表的多维表格，不能只给本人的行")
        # 写入前后的内容会出现在审批卡片和通知里，限定范围管不到
        if write_groups and (askers or own_column):
            raise ValueError(f"资料「{name}」限定了谁能问或只给本人的行，不能授权写")
        return cls(name, clean + (f"?{urllib.parse.urlencode(query)}" if query else ""),
                   groups, write_groups, askers, own_column)

    @property
    def restricted(self) -> bool:
        """不是群里人人能看到全部内容，答案不能发在群里。"""
        return bool(self.askers or self.own_column)

    @property
    def link(self) -> Link:
        return parse_link(self.url)

    def to_dict(self) -> dict:
        data = {"name": self.name, "url": self.url, "groups": list(self.groups)}
        # 没授权写的不出现这一项：档案内容不变，升级前发出的入职卡片继续有效
        return {**data,
                **({"write_groups": list(self.write_groups)} if self.write_groups else {}),
                **({"askers": list(self.askers)} if self.askers else {}),
                **({"own_column": self.own_column} if self.own_column else {})}


def check_documents(documents: list[Document]) -> None:
    """名称不能重复；每个群的份数有上限。"""
    names = [doc.name for doc in documents]
    if len(set(names)) != len(names):
        raise ValueError("资料名称不能重复")
    for group in {group for doc in documents for group in doc.groups}:
        if len(for_group(documents, group)) > MAX_PER_GROUP:
            raise ValueError(f"群 {group} 的资料超过 {MAX_PER_GROUP} 份")
        seen: dict[tuple[str, str], Document] = {}
        for doc in for_group(documents, group):
            other = seen.setdefault((doc.link.token, doc.link.table), doc)
            if other is not doc and (other.restricted or doc.restricted):
                raise ValueError(f"「{other.name}」和「{doc.name}」是同一份资料，限定了谁能问的不能在一个群里登记两次")


def for_group(documents: list[Document], group_id: str) -> list[Document]:
    return [doc for doc in documents if group_id in doc.groups]


def writable(documents: list[Document], group_id: str) -> list[Document]:
    return [doc for doc in documents if group_id in doc.write_groups]


def grant_write(documents: list[Document], name: str, groups) -> list[Document]:
    """把某份资料可写的群整份替换；空列表即收回。"""
    if name not in [doc.name for doc in documents]:
        raise ValueError(f"没有登记过资料「{name}」")
    return [Document.create(doc.name, doc.url, doc.groups, groups, doc.askers, doc.own_column)
            if doc.name == name else doc for doc in documents]


def restrict(
    documents: list[Document], name: str, askers=None, own_column: str | None = None,
) -> list[Document]:
    """改某份资料限定的人或人员列；None 表示不变，空的即取消限定。"""
    if name not in [doc.name for doc in documents]:
        raise ValueError(f"没有登记过资料「{name}」")
    return [Document.create(
        doc.name, doc.url, doc.groups, doc.write_groups, doc.askers if askers is None else askers,
        doc.own_column if own_column is None else own_column,
    ) if doc.name == name else doc for doc in documents]


def choose(
    documents: list[Document], question: str, only_named: bool = False,
) -> tuple[list[Document], int]:
    """这次要读哪几份，以及问题里有几个链接不能打开。documents 须已按群和提问人筛过。

    贴了链接或用「名称」点名的，只读点到的；都没有就全读。贴的链接都不能打开时
    什么都不读：问的是那份资料，拿别的来答只会答非所问。only_named 为真时没点名就不读。不能打开的链接不区分原因，
    以免透露它是否登记给了别的群。
    """
    picked = [doc for doc in documents if f"「{doc.name}」" in question]
    unknown = 0
    for url in {match[0].rstrip(".?&#/%-_") for match in _LINK.finditer(question)}:
        try:
            link = parse_link(re.sub(r"(?i)^http:", "https:", url))
        except ValueError:
            link = None
            # 没带数据表编号的表格链接，也算点到登记过的那份
            token = urllib.parse.urlsplit(url).path.rstrip("/").rpartition("/")[2]
            found = [doc for doc in documents if doc.link.kind == TABLE and doc.link.token == token]
        if link is not None:
            found = [doc for doc in documents if doc.link.token == link.token
                     and (not link.table or doc.link.table in ("", link.table))]
        picked += found
        unknown += not found
    if not picked and not unknown:
        # 限定了谁能问的要点名才读：读了就得私聊回答，不能让每个问题都变成私聊
        return [] if only_named else [doc for doc in documents if not doc.restricted], 0
    return [doc for doc in documents if doc in picked], unknown
