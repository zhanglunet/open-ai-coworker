"""要先确认的话题：档案里登记哪些话题、由谁确认，和按判断结果决定一条草稿能不能直接发（见 docs/MODEL-DESIGN.md）。

只管原本不经人看就发出的回答：直接回复的群和私聊提问。判断由 screening 在发出前做，结果随草稿保存。
没判断过、没判断成、判断之后话题又改过的，都按要确认处理，不直接发。
判断靠关键词和模型，会漏，不能当作权限隔离。本模块不访问网络。
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .profile import CoworkerProfile

MAX_TOPICS = 10
MAX_NAME_CHARS = 20
MAX_ABOUT_CHARS = 200
MAX_KEYWORDS = 20
MIN_KEYWORD_CHARS = 2  # 一个字的到处都是，等于每条都要确认


@dataclass(frozen=True)
class Topic:
    """name 是给审批人看的名称，about 写明包括什么，confirmer 是确认人的姓名，keywords 出现就算命中。"""

    name: str
    about: str
    confirmer: str
    keywords: tuple[str, ...] = ()

    @classmethod
    def create(cls, name: str, about: str, confirmer: str, keywords: Iterable[str] = ()) -> "Topic":
        if not all(isinstance(value, str) for value in (name, about, confirmer)):
            raise ValueError("话题的名称、范围和确认人必须是文字")
        name, about, confirmer = name.strip(), " ".join(about.split()), confirmer.strip()
        if not name or len(name) > MAX_NAME_CHARS or re.search(r"[「」\n]", name):
            raise ValueError(f"话题名称须为 1 到 {MAX_NAME_CHARS} 字，不能换行或含「」")
        if not about or len(about) > MAX_ABOUT_CHARS:
            raise ValueError(f"话题「{name}」须写明包括什么，不超过 {MAX_ABOUT_CHARS} 字")
        if not confirmer:
            raise ValueError(f"话题「{name}」须写明由谁确认")
        words = tuple(dict.fromkeys(word.strip() for word in keywords if word.strip()))
        if len(words) > MAX_KEYWORDS:
            raise ValueError(f"话题「{name}」的关键词超过 {MAX_KEYWORDS} 个")
        if short := [word for word in words if len(plain(word)) < MIN_KEYWORD_CHARS]:
            raise ValueError(f"话题「{name}」的关键词至少 {MIN_KEYWORD_CHARS} 个字：{short}")
        return cls(name, about, confirmer, words)

    @classmethod
    def from_dict(cls, data: dict) -> "Topic":
        return cls.create(data["name"], data["about"], data["confirmer"], data.get("keywords", ()))

    def to_dict(self) -> dict:
        return {"name": self.name, "about": self.about, "confirmer": self.confirmer,
                **({"keywords": list(self.keywords)} if self.keywords else {})}


def check_topics(topics: list[Topic]) -> None:
    names = [topic.name for topic in topics]
    if len(set(names)) != len(names):
        raise ValueError("要先确认的话题名称不能重复")
    if len(topics) > MAX_TOPICS:
        raise ValueError(f"要先确认的话题超过 {MAX_TOPICS} 个")


def edit_topics(
    topics: list[Topic], remove: list[str], add: list[Topic], keywords: list[tuple[str, list[str]]],
) -> list[Topic]:
    """先撤回，再登记（同名的整条替换），最后换关键词（整份替换）。"""
    found = {topic.name: topic for topic in topics}
    if missing := [name for name in remove if name not in found]:
        raise ValueError(f"没有登记过这些话题：{missing}")
    found = {name: topic for name, topic in found.items() if name not in remove}
    for topic in add:
        found[topic.name] = topic
    for name, words in keywords:
        if name not in found:
            raise ValueError(f"没有登记过话题「{name}」，先登记再写关键词")
        old = found[name]
        found[name] = Topic.create(old.name, old.about, old.confirmer, words)
    return list(found.values())


def describe_topics(topics: list[Topic]) -> str:
    return "；".join(
        f"「{topic.name}」（{topic.about}）由 {topic.confirmer} 确认"
        + (f"，关键词：{'、'.join(topic.keywords)}" if topic.keywords else "") for topic in topics)


def plain(text: str) -> str:
    """比对关键词用：全角半角、大小写和空白不同的，算同一个词。"""
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", text)).casefold()


def keyword_hits(topics: Iterable[Topic], text: str) -> dict[str, str]:
    """话题名称 -> 出现了哪个关键词。"""
    found = plain(text)
    return {topic.name: word for topic in topics
            if (word := next((w for w in topic.keywords if plain(w) in found), None)) is not None}


def rules_digest(topics: list[Topic]) -> str:
    """判断时用的是哪一版话题。改过之后，以前判断为不涉及的不再算数。"""
    text = json.dumps([topic.to_dict() for topic in topics], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_flagged(draft: dict) -> bool:
    """判断过，结果是涉及、拿不准或没判断成。"""
    check = draft.get("topic_check") or {}
    return bool(check.get("hits") or check.get("problem"))


def needs_confirmation(profile: CoworkerProfile, draft: dict) -> bool:
    """这条草稿能不能不经人看就发出：为真则不能。"""
    if is_flagged(draft):
        return True
    return bool(profile.confirm_topics) and (
        (draft.get("topic_check") or {}).get("rules") != rules_digest(profile.confirm_topics))


def is_outdated(profile: CoworkerProfile, draft: dict) -> bool:
    """判断之后话题登记或改过，原来的结果可能漏了新的话题。全部撤回的不算。"""
    check = draft.get("topic_check")
    return bool(check and profile.confirm_topics) and check.get("rules") != rules_digest(profile.confirm_topics)


def confirmers(profile: CoworkerProfile, draft: dict) -> list[str]:
    """该由谁确认，按现在的档案；不是因话题送审的返回空列表，照常由可批准草稿的人批。

    恰好涉及一个人负责的话题时由他确认。涉及几个人的、没判断成的、话题已撤回或改过的，由直属上级确认：
    只找其中一个人，等于绕过了另外几个。
    """
    if is_outdated(profile, draft):
        return [profile.supervisor]
    if not is_flagged(draft):
        # 私聊的内容不发给其他可批准草稿的人
        return [profile.supervisor] if draft.get("private_to") else []
    known = {topic.name: topic.confirmer for topic in profile.confirm_topics}
    people = {known.get(hit["topic"], profile.supervisor) for hit in draft["topic_check"]["hits"]}
    if len(people) == 1 and not draft["topic_check"].get("problem"):
        return list(people)
    return [profile.supervisor]


def confirmation_lines(draft: dict, outdated: bool = False) -> list[str]:
    """确认卡片上写明为什么要确认、谁问的。outdated 见 is_outdated。"""
    if outdated:
        return ["注意：判断之后，要先确认的话题登记或改过，下面的判断可能不全，所以先请你确认", *confirmation_lines(draft)]
    if not is_flagged(draft):
        return ["注意：这条没有按现在登记的话题核对过，所以先请你确认"] if draft.get("private_to") else []
    check = draft["topic_check"]
    lines = [f"注意：涉及要先确认的话题「{hit['topic']}」（{hit['why']}）" for hit in check["hits"]]
    if check.get("problem"):
        lines.append(f"注意：没能判断是否涉及要先确认的话题（{check['problem']}），所以先请你确认")
    return [*lines, "你批准后才会发出；拒绝或 24 小时内没有处理，就不会发，也不会自动放行",
            f"提问人：{check['asker'] or '不在名册里，就是最上方显示的人'}"]
