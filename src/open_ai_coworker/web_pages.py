"""后台的五个页面和登录页，服务端拼出 HTML，不用脚本。见 docs/WEB-DESIGN.md。

所有文字都经 tag() 转义：群消息、草稿、群名里夹带的网页代码只会显示成文字。
"""
from __future__ import annotations

from datetime import datetime
from html import escape
from urllib.parse import urlencode

from .exemption_rules import kinds_text
from .usage import CALLS, DAY, PURPOSE_NAMES, PRICES_ENV
from .web_data import KINDS, ONBOARDING_NAMES, R_FAILED, R_REFUSED, R_WAITING, RESULTS, Activity, View

MAX_ACTIVITIES = 200
DAYS = (1, 7, 30)
_VOID = {"meta", "link", "input", "br"}


class Html(str):
    """已经转义过的 HTML 片段。只由 tag() 和 join() 产生。"""


def join(*children) -> Html:
    return Html("".join(
        child if isinstance(child, Html) else join(*child) if isinstance(child, (list, tuple))
        else "" if child is None else escape(str(child)) for child in children))


def tag(element: str, /, *children, **attrs) -> Html:
    """一个元素。属性名去掉结尾的下划线，其余下划线换成连字符；值为 None 或 False 的不写。"""
    text = "".join(
        f" {key.rstrip('_').replace('_', '-')}" + ("" if value is True else f'="{escape(str(value))}"')
        for key, value in attrs.items() if value is not None and value is not False)
    return Html(f"<{element}{text}>" + ("" if element in _VOID else f"{join(*children)}</{element}>"))


STYLE = """
:root{color-scheme:light dark;--bg:light-dark(#e7e4df,#171513);--panel:light-dark(#fff,#221f1c);--ink:light-dark(#171513,#f1ede7);--mute:light-dark(#625c54,#aba398);--line:light-dark(#d3cec6,#3a3530);--hot:light-dark(#b8321a,#ff8469)}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,"PingFang SC","Microsoft YaHei",sans-serif;overflow-wrap:anywhere}
.app{display:grid;grid-template-columns:216px minmax(0,1fr);min-height:100vh}
aside{background:#171513;color:#f1ede7;padding:20px 12px;display:flex;flex-direction:column;gap:4px;position:sticky;top:0;height:100vh;overflow-y:auto}
aside b{font-size:18px;padding:0 12px}aside small{color:#b5ada2;padding:0 12px 16px;font-size:13px}
aside nav{display:flex;flex-direction:column;gap:2px}
aside nav a{color:inherit;text-decoration:none;padding:10px 12px;border-radius:6px;min-height:44px}
aside nav a[aria-current]{background:#f1ede7;color:#171513;font-weight:700}
aside form{margin-top:auto;padding:16px 12px 0}aside button{background:none;color:#f1ede7;border-color:#5a534b}
:focus-visible{outline:3px solid var(--hot);outline-offset:2px}
main{padding:24px clamp(16px,3vw,40px) 48px;max-width:1240px;width:100%}
h1{font-size:32px;line-height:1.2;margin:0 0 6px}h2{font-size:19px;margin:28px 0 10px}
.panel{background:var(--panel);border-radius:8px;padding:18px 20px}.panel p{margin:0 0 14px}.panel p:last-child{margin:0}
.nums{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));background:var(--panel);border-radius:8px;margin-top:20px}
.nums div{padding:18px 20px;border-left:1px solid var(--line)}.nums div:first-child{border:0}
.nums strong{display:block;font-size:34px;line-height:1.15}
.nums small,.sub{color:var(--mute);font-size:14px}.sub{margin:0 0 20px}.panel+.sub,.scroll+.sub{margin-top:8px}
.hot{color:var(--hot);font-weight:700}
.two{display:grid;grid-template-columns:3fr 2fr;gap:20px}
.bar{display:grid;grid-template-columns:8em minmax(0,1fr) 5em;gap:12px;align-items:center;padding:7px 0;font-size:15px}
.bar svg{display:block;width:100%;height:14px;background:var(--line)}.bar rect{fill:var(--ink)}.bar.over rect{fill:var(--hot)}
.bar span:last-child{text-align:right}.bar.wide{grid-template-columns:minmax(0,1fr) 4em}.bar.wide span:first-child{grid-column:1/-1}
table{width:100%;border-collapse:collapse;background:var(--panel);border-radius:8px;font-size:15px}
th{white-space:nowrap;font-weight:500;color:var(--mute);font-size:14px}th,td{text-align:left;padding:11px 14px;border-bottom:1px solid var(--line);vertical-align:top}
td small{display:block;color:var(--mute)}
.filters{display:flex;flex-wrap:wrap;gap:10px;margin:0 0 14px}
select,button,input{font:inherit;min-height:44px;padding:0 12px;border:1px solid var(--line);border-radius:6px;background:var(--panel);color:var(--ink);max-width:100%}
button{cursor:pointer}.filters select{max-width:min(100%,260px)}.tabs{margin-top:20px}
.tabs a{color:inherit;padding:9px 12px;min-height:44px;display:inline-block}.tabs a[aria-current]{font-weight:700;text-decoration:none}
.scroll{overflow-x:auto;border-radius:8px}.grid table{min-width:760px}.grid td:not(:first-child),.grid th:not(:first-child){text-align:center}
details{background:var(--panel);border-bottom:1px solid var(--line)}summary{padding:13px 16px;cursor:pointer;min-height:44px}
summary span{display:inline-block;margin-right:1em}details ol{margin:0;padding:0 20px 16px 40px;font-size:15px}
details .text{margin:0 16px 14px;padding:0 0 0 14px;border-left:2px solid var(--line);white-space:pre-wrap;font-size:15px}
details .why{margin:0 16px 14px;color:var(--mute);font-size:14px}
.login{max-width:440px;margin:12vh auto;padding:0 16px}.login input{width:100%;margin:6px 0 14px}.login button{background:var(--ink);color:var(--panel);width:100%}
@media(max-width:800px){.app{display:block}aside{padding:14px 12px;position:relative;height:auto}aside small{padding-bottom:8px}aside nav{flex-direction:row;overflow-x:auto}aside nav a{flex:none}aside form{position:absolute;right:12px;top:10px;padding:0}.nums{grid-template-columns:repeat(2,minmax(0,1fr))}.nums div:nth-child(3){border-left:0}.two{grid-template-columns:minmax(0,1fr);gap:0}}
@media(max-width:600px){h1{font-size:26px}.stack thead{display:none}.stack tr{display:block;padding:10px 0;border-bottom:1px solid var(--line)}.stack td{display:block;border:0;padding:3px 14px}.stack td[data-label]:before{content:attr(data-label) "：";color:var(--mute)}.scroll th:first-child,.scroll td:first-child{max-width:45vw;position:sticky;left:0;background:var(--panel)}}
"""


def document(title: str, body: Html) -> str:
    return "<!DOCTYPE html>\n" + tag(
        "html",
        tag("head", tag("meta", charset="utf-8"), tag("title", title),
            tag("meta", name="viewport", content="width=device-width,initial-scale=1"),
            tag("link", rel="stylesheet", href="/style.css")),
        tag("body", body), lang="zh-CN")


def login_page(error: str = "") -> str:
    return document("登录后台", tag(
        "main",
        tag("h1", "登录后台"),
        tag("p", "直属上级：在飞书私聊机器人，说「后台登录」。管理员：在服务器上运行 web login-code。", class_="sub"),
        tag("p", error, class_="hot", role="alert") if error else None,
        tag("form",
            tag("label", "登录码", tag("input", name="code", autocomplete="off", autofocus=True,
                                    required=True, maxlength=40, spellcheck="false")),
            tag("button", "登录", type="submit"), method="post", action="/login"),
        class_="login"))


def message_page(title: str, text: str) -> str:
    return document(title, tag("main", tag("h1", title), tag("p", text),
                               tag("p", tag("a", "回到总览", href="/")), class_="login"))


# ---- 小组件 ----

def _time(view: View, at: float) -> str:
    moment = datetime.fromtimestamp(at)
    same_day = moment.date() == datetime.fromtimestamp(view.now).date()
    return f"{moment:%H:%M}" if same_day else f"{moment:%m-%d %H:%M}"


def _age(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(int(seconds // 60), 0)} 分钟"
    return f"{int(seconds // 3600)} 小时" if seconds < 86400 * 2 else f"{int(seconds // 86400)} 天"


def _bar(label: str, value: float, most: float, text: str, over: bool = False, wide: bool = False) -> Html:
    width = min(100.0, value / most * 100) if most else 0
    return tag("div", tag("span", label),
               tag("svg", tag("rect", width=f"{width:.1f}%", height="100%"), aria_hidden="true"),
               tag("span", text), class_="bar" + (" over" if over else "") + (" wide" if wide else ""))


def _table(heads: list[str], rows: list[list], empty: str) -> Html:
    if not rows:
        return tag("p", empty, class_="panel")
    return tag("table", tag("thead", tag("tr", [tag("th", h, scope="col") for h in heads])),
               tag("tbody", [tag("tr", [tag("td", cell, data_label=head if i else None)
                                        for i, (head, cell) in enumerate(zip(heads, row))])
                             for row in rows]), class_="stack")


def _select(name: str, label: str, options: list[tuple[str, str]], chosen: str) -> Html:
    return tag("select", [tag("option", text, value=value, selected=value == chosen)
                          for value, text in options], name=name, aria_label=label)


def _days(params: dict[str, str]) -> int:
    value = params.get("days", "")
    return int(value) if value in map(str, DAYS) else 7


def _percent(limit, used: int) -> int | None:
    return used * 100 // limit.value if limit.value else None


def _limit_name(view: View, limit) -> str:
    where = f"「{view.group(limit.group)}」" if limit.group else ""
    return f"{where}{'今天' if limit.period == DAY else '本月'}{'次数' if limit.unit == CALLS else ' token'}"


def _usage_text(total: dict) -> list:
    failed = total["calls"] - total["succeeded"]
    cost = total["cost"]
    return [f"{total['calls']}" + (f"（失败或未完成 {failed}）" if failed else ""),
            f"{total['input_tokens']:,}", f"{total['output_tokens']:,}",
            "—" if cost is None else f"约 {cost:.4f} 元" if cost < 1 else f"约 {cost:.2f} 元"]


# ---- 五个页面。各返回正文 ----

def overview(view: View, params: dict[str, str]) -> Html:
    waiting, failed, week = view.waiting(), view.failed_today(), view.answered()
    today = week[-1][1]
    limits = [(limit, used, _percent(limit, used)) for limit, used in view.limits()]
    top = max(limits, key=lambda row: 100 if row[2] is None else row[2])
    share = "已停用" if top[2] is None else f"{top[2]}%"
    alert = view.usage.alert_percent or 100
    notes = []
    status = view.onboarding.status
    if not view.onboarding.is_active:
        notes.append((ONBOARDING_NAMES[status], "现在不接收消息，也不回答。"))
    if view.usage_error:
        notes.append(("用量上限的设置有误", f"{view.usage_error}。这里先按默认上限显示。"))
    for limit, used, percent in limits:
        if percent is None or percent >= alert:
            notes.append((f"{_limit_name(view, limit)}上限{'是 0' if percent is None else f'用了 {percent}%'}",
                          f"到上限后{'当天' if limit.period == DAY else '当月'}不再调用模型，也就不再回答。"))
    for item in waiting:
        if item.stuck:
            notes.append((item.title, f"{item.where}，等了 {_age(view.now - item.since)}。{item.left}。"))
    for item in failed:
        notes.append((f"{item.kind}没有成功", f"{item.where}，{_time(view, item.time)}，{item.status}。"))
    last = view.last_activity()
    most = max(count for _, count in week)
    title = f"今天答了 {today} 条，" + (f"有 {len(waiting)} 件事在等人" if waiting else "没有事在等人")
    return join(
        tag("h1", title),
        tag("p", (f"最近一次活动：{_time(view, last)}。" if last else "还没有活动记录。"),
            "这里不能判断服务现在是否在运行。", class_="sub"),
        tag("div", [tag("div", tag("strong", value, class_="hot" if hot else None), tag("small", label))
                    for value, label, hot in (
                        (today, "今天回答", False), (len(waiting), "在等人处理", bool(waiting)),
                        (len(failed), "今天没有成功", bool(failed)),
                        (share, f"{_limit_name(view, top[0])}上限已用", top[2] is None or top[2] >= alert))],
            class_="nums"),
        tag("div",
            tag("div", tag("h2", "需要留意"), tag("div", [
                tag("p", tag("span", head, class_="hot"), tag("br"), text) for head, text in notes[:10]
            ] or tag("p", "没有。"),
                tag("p", f"另有 {len(notes) - 10} 项没有列出。") if len(notes) > 10 else None, class_="panel")),
            tag("div", tag("h2", "最近 7 天回答数"), tag("div", [
                _bar("今天" if i == 6 else f"周{'一二三四五六日'[day.weekday()]}", count, most, str(count))
                for i, (day, count) in enumerate(week)], class_="panel")),
            class_="two"))


def pending(view: View, params: dict[str, str]) -> Html:
    waiting = view.waiting()
    return join(
        tag("h1", f"{len(waiting)} 件事在等人处理" if waiting else "没有事在等人处理"),
        tag("p", "这里只能看进度。请在飞书私聊里点卡片处理。", class_="sub"),
        _table(["事项", "来自", "等谁", "已等", "卡片还剩"], [
            [[w.title, tag("small", w.note) if w.note else None], w.where, w.who, _age(view.now - w.since),
             tag("span", w.left, class_="hot") if w.stuck else w.left] for w in waiting],
            "草稿、记忆、做法、写资料、任务、会议和审批单都处理完了。"))


def _activity(view: View, item: Activity) -> Html:
    attention = item.result in (R_WAITING, R_FAILED, R_REFUSED)
    return tag(
        "details",
        tag("summary", [tag("span", text) for text in (
            _time(view, item.time), item.kind, " · ".join(filter(None, (item.where, item.who))))],
            tag("span", item.status or item.result, class_="hot" if attention else None)),
        tag("ol", [tag("li", f"{_time(view, at)} {text}")
                   for at, text in sorted(item.steps, key=lambda step: step[0])]),
        tag("p", f"{item.hidden}。", class_="why") if item.hidden else None,
        [tag("p", f"{label}：{text}", class_="text")
         for label, text in (("问题", item.question), ("内容", item.answer)) if text])


def activity(view: View, params: dict[str, str]) -> Html:
    days = _days(params)
    chosen = {
        "kind": params.get("kind") if params.get("kind") in KINDS else "",
        "result": params.get("result") if params.get("result") in RESULTS else "",
        "group": params.get("group") if params.get("group") in view.profile.group_allowlist else "",
    }
    items = [a for a in view.activities(days) if all(
        not value or getattr(a, key) == value for key, value in chosen.items())]
    return join(
        tag("h1", f"{'今天' if days == 1 else f'最近 {days} 天'}有 {len(items)} 条活动"),
        tag("p", "点开一条，看它从提问到发出的每一步。没有成功的提问只保留 7 天。", class_="sub"),
        tag("form",
            _select("days", "时间", [(str(d), "今天" if d == 1 else f"最近 {d} 天") for d in DAYS], str(days)),
            _select("group", "群", [("", "全部群"), *((g, view.group(g)) for g in view.profile.group_allowlist)],
                    chosen["group"]),
            _select("kind", "类型", [("", "全部类型"), *((k, k) for k in KINDS)], chosen["kind"]),
            _select("result", "结果", [("", "全部结果"), *((r, r) for r in RESULTS)], chosen["result"]),
            tag("button", "筛选", type="submit"), method="get", action="/activity", class_="filters"),
        [_activity(view, item) for item in items[:MAX_ACTIVITIES]]
        or tag("p", "没有符合条件的记录。", class_="panel"),
        tag("p", f"另有 {len(items) - MAX_ACTIVITIES} 条没有列出，请缩小范围。", class_="sub")
        if len(items) > MAX_ACTIVITIES else None)


def usage(view: View, params: dict[str, str]) -> Html:
    days = _days(params)
    limits = [(limit, used, _percent(limit, used)) for limit, used in view.limits()]
    top = max(limits, key=lambda row: 100 if row[2] is None else row[2])
    alert = view.usage.alert_percent or 100
    heads = ["次数", "输入 token", "输出 token", "金额"]
    sections = []
    for by, name in (("purpose", "用途"), ("group", "群"), ("model", "模型"), ("day", "日期")):
        sections += [tag("h2", f"按{name}"), _table(
            [name, *heads], [[row, *_usage_text(total)] for row, total in view.usage_rows(by, days)],
            "这段时间没有调用模型。")]
    return join(
        tag("h1", f"{_limit_name(view, top[0])}上限" + ("是 0，已停用" if top[2] is None else f"用了 {top[2]}%")),
        tag("p", "按服务器本地时区统计。模型没返回 token 数的调用不计入 token。",
            "" if view.usage.prices else f"没有填模型单价（{PRICES_ENV}），不折算金额。", class_="sub"),
        tag("p", f"用量上限的设置有误：{view.usage_error}。这里先按默认上限显示。", class_="hot")
        if view.usage_error else None,
        tag("h2", "各项上限"),
        tag("div", [_bar(f"{_limit_name(view, limit)}：{used:,} / {limit.value:,}", used, limit.value,
                         "停用" if percent is None else f"{percent}%", percent is None or percent >= alert, True)
                    for limit, used, percent in limits],
            tag("p", f"每个群每分钟最多 {view.usage.minute_limit} 次。", class_="sub"), class_="panel"),
        tag("nav", [tag("a", "今天" if d == 1 else f"最近 {d} 天", href="/usage?" + urlencode({"days": d}),
                        aria_current="true" if d == days else None) for d in DAYS],
            class_="filters tabs", aria_label="统计时间"),
        sections)


def access(view: View, params: dict[str, str]) -> Html:
    profile = view.profile
    active = view.onboarding.is_active
    columns = (("发给模型", profile.model_groups), ("直接回复", profile.auto_reply_groups),
               ("巡检", profile.patrol_groups), ("读文件", profile.file_groups),
               ("建任务", profile.task_groups), ("约会议", profile.meeting_groups),
               ("上网搜索", profile.search_groups), ("做 PPT 和图片", profile.make_groups), ("整理纪要", profile.minutes_groups))
    paused = view.store.exemptions.paused()
    rows = []
    for group in profile.group_allowlist:
        marks = [text for groups, text in ((profile.sensitive_groups, "敏感"),
                                           (profile.external_groups, "有外部人员")) if group in groups]
        rows.append(tag("tr", tag("td", view.group(group), f"（{'、'.join(marks)}）" if marks else None),
                        [tag("td", "是" if group in groups else "—") for _, groups in columns]))
    approvers = [("直属上级", profile.supervisor), ("部门审批人", profile.department_approver or "没有指定"),
                 *(("草稿审批人", name) for name in profile.draft_approvers),
                 *(("话题确认人", name) for name in dict.fromkeys(t.confirmer for t in profile.confirm_topics))]
    bound = {p["name"] for p in view._people if p["status"] == "active"}
    documents = [[d.name, view.groups(d.groups) or "—",
                  "、".join(d.askers) if d.askers else "群里所有人",
                  f"只给本人的行（{d.own_column}）" if d.own_column else "全部",
                  f"{view.groups(d.write_groups)}，每次先批准（免审的除外）" if d.write_groups else "不能"]
                 for d in profile.documents]
    direct = len(profile.auto_reply_groups)
    return join(
        tag("h1", f"{len(profile.group_allowlist)} 个群，" + (f"{direct} 个可以直接回复" if direct else "回复都要先批准")),
        tag("p", "来自档案，两道入职审批都已通过。" if active else f"档案当前状态：{ONBOARDING_NAMES[view.onboarding.status]}，下面的授权还不生效。",
            "要改请由管理员用 handover 提交，再由两位审批人批准。", class_="sub"),
        tag("h2", "每个群能做什么"),
        tag("div", tag("table", tag("thead", tag("tr", tag("th", "群", scope="col"),
                                                 [tag("th", name, scope="col") for name, _ in columns])),
                       tag("tbody", rows)), class_="scroll grid"),
        tag("p", "没有开「直接回复」的群，每条回复都先批准。", class_="sub"),
        [tag("p", f"免逐条审批：{view.group(g)}的{kinds_text(kinds)}"
             + ("（直属上级已暂停）" if g in paused else "，由程序核对后直接办，有每日上限"), class_="sub")
         for g, kinds in profile.exemptions.items()],
        [tag("p", f"互通团队记忆：{view.groups(circle)}", class_="sub") for circle in profile.memory_circles],
        [tag("p", f"要先确认的话题「{t.name}」：直接回复和私聊提问里涉及的，先由 {t.confirmer} 批准。靠模型判断，会漏。", class_="sub")
         for t in profile.confirm_topics],
        tag("h2", "登记的资料"),
        _table(["名称", "供哪些群", "谁能问", "能看多少", "能否写"], documents, "没有登记资料。"),
        tag("h2", "飞书审批"),
        _table(["名称", "可以在哪些群查进度和代拟", "预审"],
               [[t.name, view.groups(t.groups) or "不代拟", f"{len(t.checks)} 条清单" if t.checks else "不预审"]
                for t in profile.approval_types], "没有登记飞书审批。"),
        tag("h2", "可以读的邮箱"),
        _table(["名称", "谁能问"], [[m.name, "、".join(m.readers)] for m in profile.mailboxes], "没有登记邮箱。"),
        tag("h2", "审批人和模型"),
        _table(["角色", "姓名", "飞书绑定"],
               [[role, name, "已绑定" if name in bound else "没有绑定"] for role, name in approvers], ""),
        tag("div",
            tag("p", f"模型：{profile.model_name}（{profile.model_host}）" if profile.model_host else "没有授权使用模型。"),
            tag("p", f"可以私聊提问的人：{'、'.join(profile.private_chat_users) or '没有'}"),
            tag("p", f"自动了解团队：{'已开' if profile.auto_learn else '没有开'}"), class_="panel"))


PAGES = {"/": ("总览", overview), "/pending": ("待处理", pending), "/activity": ("活动记录", activity),
         "/usage": ("用量", usage), "/access": ("权限和群", access)}


def render(view: View, path: str, params: dict[str, str], name: str) -> str:
    title, page = PAGES[path]
    waiting = len(view.waiting())
    links = [tag("a", f"{label} {waiting}" if href == "/pending" and waiting else label, href=href,
                 aria_current="page" if href == path else None) for href, (label, _) in PAGES.items()]
    profile = view.profile
    return document(f"{title} · {profile.name}", tag(
        "div",
        tag("aside", tag("b", profile.name),
            tag("small", f"{profile.department} · {ONBOARDING_NAMES[view.onboarding.status]}"),
            tag("nav", links, aria_label="页面"),
            tag("form", tag("button", "退出", type="submit", title=f"当前登录：{name}"),
                method="post", action="/logout")),
        tag("main", page(view, params)), class_="app"))
