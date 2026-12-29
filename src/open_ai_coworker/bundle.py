"""内容包：导出和导入共用的 Markdown 格式（说明见 docs/PORTABILITY.md，空白模板见 docs/import-template.md）。

人能直接读、直接改，也能粘贴到别的产品。只有四类内容：工作要求、团队记忆、做法、定时任务。
群一律写成「群1」这样的代号；不含授权、人员和群号。读的时候不猜：看不懂的行报出行号，整个文件不导入。
"""
from __future__ import annotations

import re
import unicodedata

from .schedules import parse_days, parse_time

TITLE = "# AI 同事内容包（格式 1）"
MAX_FILE_BYTES = 1024 * 1024
MAX_MEMORY_CHARS = 2000  # 一条记忆；更长的导出时就说明带不走，免得导入时才发现

REQUIREMENTS = "requirements"
MEMORY = "memory"
PRACTICE = "practice"
SCHEDULE = "schedule"
NAMES = {REQUIREMENTS: "工作要求", MEMORY: "团队记忆", PRACTICE: "做法", SCHEDULE: "定时任务"}
KIND_NAMES = {"rule": "规则", "skill": "方法", "fact": "事实"}
_KINDS = {**{name: kind for kind, name in KIND_NAMES.items()}, "常见问题": "fact"}

INTRO = """这份文件写的是团队教给 AI 同事的内容，可以直接看、直接改，也可以粘贴到别的产品。

- 「群1」这样的是代号，不是群号。没有写群的团队记忆，各内部群都能用。
- 不含授权。导入后，能进哪些群、能用哪个模型、能读哪些资料，都要重新审批。
- 第一个二级标题之前的文字只是说明，导入时忽略。"""

_TITLE = re.compile(r"#\s*AI 同事内容包（格式 ([0-9]+)）\s*")
_MEMORY_HEADING = re.compile(rf"({'|'.join(_KINDS)})(?:（(.+)）)?")
_FIELDS = {
    PRACTICE: ("来源群", "什么时候用", "步骤"),
    SCHEDULE: ("发到", "时间", "星期", "内容", "要求"),
}
_BLOCKS = ("什么时候用", "步骤", "要求")  # 可以写多行的
_MARK = r"\\*(?:#|步骤\s*[：:])"  # 做法的「什么时候用」里可能有像「步骤：」的行
PATROL = "群内巡检"
PROMPT = "按要求起草"


def clean(text: str) -> tuple[str, int]:
    """去掉看不见的字符，返回去掉了几个：审批人看不到的内容不能带进来。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    kept = [
        char for char in text
        if char in "\n\t" or not (unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp", "Co", "Cs")
                                  or "\U000e0100" <= char <= "\U000e01ef")
    ]
    return "".join(kept), len(text) - len(kept)


def _escape(text: str) -> str:
    """正文里像标题、像「步骤：」的行，前面加反斜杠，免得被当成格式。"""
    return re.sub(rf"^(?={_MARK})", r"\\", text, flags=re.MULTILINE)


def _unescape(text: str) -> str:
    return re.sub(rf"^\\(?={_MARK})", "", text, flags=re.MULTILINE)


def days_text(days: list[int]) -> str:
    return "1-7" if len(days) == 7 else ",".join(map(str, days))


def render(items: list[dict]) -> str:
    """写成 Markdown。group 是代号，空串表示没有来源群。"""
    parts = [TITLE, INTRO]
    for kind, name in NAMES.items():
        chosen = [item for item in items if item["type"] == kind]
        if not chosen:
            continue
        parts.append(f"## {name}")
        if kind == REQUIREMENTS:
            parts.append(_escape(chosen[0]["content"]))
        elif kind == MEMORY:
            sections: dict[tuple, list[str]] = {}
            for item in chosen:
                sections.setdefault((item["group"], item["kind"]), []).append(
                    "- " + item["content"].replace("\n", "\n  "))
            for (group, memory_kind), lines in sections.items():
                parts.append(f"### {KIND_NAMES[memory_kind]}" + (f"（{group}）" if group else ""))
                parts.append("\n".join(lines))
        elif kind == PRACTICE:
            for item in chosen:
                parts += [f"### {item['name']}", "\n".join([
                    f"来源群：{item['group']}", f"什么时候用：{_escape(item['when'])}",
                    f"步骤：\n{_escape(item['steps'])}"])]
        else:
            for item in chosen:
                parts += [f"### {item['name']}", "\n".join([
                    f"发到：{item['group']}", f"时间：{item['time']}", f"星期：{days_text(item['days'])}",
                    f"内容：{PATROL if item['patrol'] else PROMPT}",
                    *([] if item["patrol"] else [f"要求：\n{_escape(item['prompt'])}"])])]
    return "\n\n".join(parts) + "\n"


def parse(text: str) -> list[dict]:
    """读内容包；格式有误抛 ValueError，写明每一处的行号。text 须先经过 clean。"""
    lines = text.split("\n")
    first = next((line for line in lines if line.strip()), "")
    title = _TITLE.fullmatch(first)
    if title is None:
        raise ValueError(f"第一行须写成：{TITLE}")
    if title[1] != "1":
        raise ValueError(f"这个文件是格式 {title[1]}，这一版只认格式 1，请先升级")
    items, problems = [], []
    section, heading, start, body = "", "", 0, []

    def flush() -> None:
        if not section or not (heading or any(line.strip() for line in body)):
            return
        try:
            items.extend(_read(section, heading, body))
        except ValueError as exc:
            problems.append(f"第 {start} 行起：{exc}")

    by_name = {name: kind for kind, name in NAMES.items()}
    seen = set()
    for number, line in enumerate(lines, 1):
        level = re.match(r"(#+)\s+(.*)", line)
        if level is None or (len(level[1]) == 1 and not section):
            body.append(line)
            continue
        flush()
        heading, start, body = "", number, []
        name = level[2].strip()
        if level[1] == "##":
            section = by_name.get(name, "")
            if not section:
                problems.append(f"第 {number} 行：不认识「{name}」，二级标题只能是{'、'.join(by_name)}")
            elif section in seen:
                problems.append(f"第 {number} 行：「{name}」写了两次，请合并")
                section = ""
            seen.add(section)
        elif level[1] == "###" and section and section != REQUIREMENTS:
            heading = name
        elif section or level[1] != "###":  # 上一级标题已经报过的，不重复报
            problems.append(f"第 {number} 行：这里不能有标题；正文里以 # 开头的行，请在前面加反斜杠")
    flush()
    if problems:
        raise ValueError("文件没有导入，请先改好：\n" + "\n".join(problems))
    if not items:
        raise ValueError("文件里没有可以导入的内容")
    return items


def _read(section: str, heading: str, body: list[str]) -> list[dict]:
    if section == REQUIREMENTS:
        return [{"type": section, "group": "", "content": _unescape("\n".join(body)).strip()}]
    if not heading:
        raise ValueError(f"「{NAMES[section]}」下面要先写三级标题")
    if section == MEMORY:
        return _read_memory(heading, body)
    fields = _read_fields(_FIELDS[section], body)

    def need(name: str) -> str:
        if not fields.get(name):
            raise ValueError(f"「{heading}」没有写「{name}：」")
        return fields[name]

    if section == PRACTICE:
        return [{"type": section, "group": need("来源群"), "name": heading, "when": need("什么时候用"),
                 "steps": need("步骤")}]
    kind = need("内容")
    if kind not in (PATROL, PROMPT):
        raise ValueError(f"「{heading}」的「内容」只能写{PROMPT}或{PATROL}")
    if kind == PATROL and fields.get("要求"):
        raise ValueError(f"「{heading}」是{PATROL}，不能写「要求」")
    return [{"type": section, "group": need("发到"), "name": heading, "time": parse_time(need("时间")),
             "days": parse_days(need("星期")), "patrol": kind == PATROL,
             "prompt": "" if kind == PATROL else need("要求")}]


def _read_memory(heading: str, body: list[str]) -> list[dict]:
    match = _MEMORY_HEADING.fullmatch(heading)
    if match is None:
        raise ValueError(f"「{heading}」要写成{'、'.join(_KINDS)}之一，来自某个群的在后面加（群1）")
    found: list[list[str]] = []
    for line in body:
        if item := re.match(r"[-*]\s+(.*)", line):
            found.append([item[1]])
        elif found:
            found[-1].append(re.sub(r"^ {1,2}", "", line))
        elif line.strip():
            raise ValueError("每一条要以「- 」开头")
    contents = ["\n".join(lines).strip() for lines in found]
    return [{"type": MEMORY, "group": (match[2] or "").strip(), "kind": _KINDS[match[1]], "content": content}
            for content in contents if content]


def _read_fields(names: tuple[str, ...], body: list[str]) -> dict[str, str]:
    """按固定次序读「名称：内容」。后面的字段已经出现过，就不再当作新的字段，免得截断正文。"""
    fields: dict[str, list[str]] = {}
    current, position = "", 0
    for line in body:
        match = re.match(r"([^：:\s]+)\s*[：:]\s*(.*)", line)
        if match and match[1] in names[position:]:
            current, position = match[1], names.index(match[1]) + 1
            fields[current] = [match[2]]
        elif current in _BLOCKS:
            fields[current].append(line)
        elif line.strip():
            raise ValueError(f"看不懂「{line.strip()[:20]}」；要依次写{'、'.join(names)}")
    return {name: _unescape("\n".join(lines).strip("\n")).strip() for name, lines in fields.items()}


def texts(item: dict) -> str:
    """一项里全部可能写有敏感内容的文字，供检查用。"""
    return "\n".join(item[key] for key in ("name", "when", "steps", "prompt", "content") if item.get(key))


_WORD = r"(?:密码|口令|密钥|验证码|password|passwd|pwd|secret|token|api[ _-]?key|access[ _-]?key)"
_SECRET = re.compile(
    rf"{_WORD}\s*(?:(?:是|为)\s*[:：=]?|[:：=])\s*[\"'“‘「`]?[!-~]{{4,}}"
    rf"|{_WORD}\s*(?=[!-~]*[0-9])(?=[!-~]*[a-z])[!-~]{{6,}}"
    r"|-----BEGIN |://[^/\s:@]+:[^/\s@]+@"
    r"|(?<![a-z0-9])(?:(?:cli|oc|ou|on|om)_|(?:akia|ghp_|sk-|xox[a-z]-))(?=[a-z0-9-]*[0-9])[a-z0-9-]{12,}"
    # 链接里的文档编号、各种令牌，多是一长串字母夹数字
    r"|(?<![a-z0-9])(?=[a-z]*[0-9])(?=[0-9]*[a-z])[a-z0-9]{20,}",
    re.IGNORECASE)


def secret_like(text: str) -> bool:
    """像密码、密钥、群号、账号或文档编号。宁可多拦。"""
    return bool(_SECRET.search(text))
