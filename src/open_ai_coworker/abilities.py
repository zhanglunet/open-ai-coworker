"""功能清单：按本群现在的授权和服务的启动选项，列出能用什么、怎么用、哪些没开通（见 drafting）。

由程序判定，不让模型自己猜：没授权的说成能用，或能用的说没有，都会误导群成员。能不能用一律问
permissions，与真正执行时是同一套判断。只写本群的情况，不提别的群；限定了谁能问的资料不提，
免得别人知道有。飞书后台的权限开没开，程序不知道，所以授权了但后台没开的仍会列为能用。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .approval_types import types_for
from .documents import for_group, writable
from .exemption_rules import MEETING, SCHEDULE, TODO, WRITE
from .file_text import pdf_available
from .infographic import image_available
from .onboarding import Onboarding
from .permissions import (
    authorize_filing, authorize_learning, authorize_making, authorize_meeting, authorize_minutes, authorize_scheduling, authorize_search, authorize_todo, authorize_write,
)
from .schedules import describe, next_time

ON, OFF, NEVER = "能用", "还没开通", "不能开通"

# 按群授权的功能，开通后会在群里通知（见 notices）
READ_DOCS = "根据登记的飞书云文档、多维表格在群里回答"
WRITE_DOCS = "往登记的资料里写内容"
FILES = "读群里的文件和图片"
TASKS = "建飞书任务并跟进"
MEETINGS = "查忙闲、约会议"
FILINGS = "查飞书审批进度、代拟审批单"
SEARCH = "上网查公开资料"
MINUTES = "读妙记，整理会议结论和待办"
MAKING = "做 PPT 和信息图"


@dataclass(frozen=True)
class Service:
    """服务的启动选项里，档案上看不出来的部分。schedules 是会按时运行的定时任务；
    scheduling 是能不能在群里设定时消息。"""

    teach: bool = False
    schedules: list[dict] = field(default_factory=list)
    scheduling: bool = False


@dataclass(frozen=True)
class Ability:
    name: str
    state: str
    usage: str = ""  # 能用时写明怎么用


def abilities(
    onboarding: Onboarding, group_id: str, host: str, model: str, images: bool,
    service: Service | None = None,
) -> list[Ability]:
    """本群的各项功能。service 不给表示不知道启动选项（如 model try），相应的功能不列。"""
    profile = onboarding.profile
    external = group_id in profile.external_groups
    # 敏感群和外部群有些功能按规定不能授权，不能让人以为找管理员就能开
    guarded = external or group_id in profile.sensitive_groups
    found: list[Ability] = []

    def add(name: str, allowed: bool, usage: str, never: bool = False) -> None:
        found.append(Ability(name, ON, usage) if allowed else Ability(name, NEVER if never else OFF))

    def needs(kind: str, then: str) -> str:
        """「负责人批准后才建」；开了免审的如实说。"""
        if kind in profile.exemptions.get(group_id, ()):
            return f"符合免审条件的直接办，其余负责人批准后{then}"
        return f"负责人批准后{then}"

    add("回答问题", True, "@ 我直接问。"
        + ("回答要经负责人批准才会发出。" if group_id not in profile.auto_reply_groups
           else "我的回答一般会直接发出，涉及少数话题的要先经负责人确认。" if profile.confirm_topics else "我的回答会直接发出。"))
    if service is not None:
        add("记住团队的规则、方法和事实", service.teach, "@ 我说「记住：要记的内容」，负责人批准后才会记住。")
        add("学一套做法", service.teach and not external,
            "@ 我说「记住做法：名称」，另起行写「什么时候用：……」和「步骤：……」，负责人批准后才会启用。", external)
    add("自动了解团队", authorize_learning(onboarding, group_id, host, model).allowed,
        "不用操作，我会定期读本群消息，整理分工、项目和约定，回答时参考。", external)

    # 用词限定在「在群里回答」：限定了谁能问的资料另走私聊，这里既不能透露，也不能说成没有
    public = [doc for doc in for_group(profile.documents, group_id) if not doc.restricted]
    add(READ_DOCS, bool(public),
        f"直接问就行。现在登记的有：{_names(public)}。", external)
    can_write = [doc for doc in writable(profile.documents, group_id)
                 if authorize_write(onboarding, group_id, doc.url).allowed]
    add(WRITE_DOCS, bool(can_write),
        f"@ 我说「更新「资料名称」：要写的内容」，{needs(WRITE, '才写')}。能写的有：{_names(can_write)}。", guarded)

    unsupported = "、".join([*([] if pdf_available() else ["PDF"]), *([] if images else ["图片"])])
    add(FILES, group_id in profile.file_groups,
        "回复那条文件或图片消息，再 @ 我提问。" + (f"现在还读不了{unsupported}。" if unsupported else ""), external)
    add(TASKS, authorize_todo(onboarding, group_id).allowed,
        f"@ 我说「建任务：做什么，谁负责，哪天之前」，{needs(TODO, '才建')}；说「任务列表」看还没办完的。", guarded)
    add(MEETINGS, authorize_meeting(onboarding, group_id).allowed,
        "@ 我说「查忙闲：谁，哪段时间」或「约会议：主题，参会人，哪天几点，开多久」；"
        f"约会议、改期和取消，{needs(MEETING, '才办')}。" + ("只有本公司的同事可以提。" if external else ""),
        group_id in profile.sensitive_groups)
    add(SEARCH, authorize_search(onboarding, group_id).allowed,
        "@ 我说「上网查：要查的内容」，回答附网页链接；不写「上网查：」就不会上网。冒号后面的话会原样发给公司以外的搜索服务，"
        "请不要写内部信息。", guarded)
    add(MINUTES, authorize_minutes(onboarding, group_id).allowed,
        "妙记的所有者 @ 我并附上妙记链接，可以再写上想问的事；别人的妙记要请所有者来发。"
        "回答都要经负责人批准才会发出，待办只列出来，不会自动建任务。", guarded)
    add(MAKING, authorize_making(onboarding, group_id).allowed,
        "@ 我说「做 PPT：主题和要点」，或在群里说清楚后 @ 我说「把上面说的做成 PPT」"
        + ("；「做信息图：……」按模板画流程、要点或条形图，画不了照片和插画" if image_available() else "；现在还画不了信息图")
        + "。只用你的要求和本群近期消息，负责人看过批准后才发到群里。", guarded)
    add(FILINGS, authorize_filing(onboarding, group_id).allowed,
        "@ 我说「我的审批」查进度，说「提交审批「审批名称」：要填的内容」代拟，申请人本人确认后才提交。"
        f"能提的审批有：{_names(types_for(profile.approval_types, group_id))}。", guarded)
    if service is not None:
        add("定时在群里发消息", service.scheduling and authorize_scheduling(onboarding, group_id).allowed,
            "@ 我说「明天早上 9 点提醒大家交周报」「每个工作日 9 点汇总昨天的进展」，或「定时：什么时候，发什么」，"
            f"{needs(SCHEDULE, '才设上')}；说「定时列表」看现在有哪些，说「取消定时 编号」取消。一条可以只发一次、每天或每周几发。", guarded)
        tasks = [task for task in service.schedules if task["group_id"] == group_id and task["enabled"]
                 and not task.get("text") and next_time(task, time.time()) is not None
                 and (not task.get("patrol") or group_id in profile.patrol_groups)]
        # 任务名称是内部起的，不告诉外部人员
        listed = "" if external else "现在有：" + "、".join(f"{t['name']}（{describe(t)}）" for t in tasks) + "。"
        add("按时起草消息", bool(tasks), f"由管理员设定，或在群里提出，起草好的{needs(SCHEDULE, '才发到群里')}。{listed}")
    return found


def sources(onboarding: Onboarding, group_id: str, host: str, model: str) -> list[str]:
    """在群里回答时能参考哪些内容，用来回答「你连了哪些知识库」。"""
    profile = onboarding.profile
    public = [doc for doc in for_group(profile.documents, group_id) if not doc.restricted]
    return [
        "本群最近一天内的部分消息",
        "团队记忆（负责人批准或管理员录入的规则、方法和事实"
        + ("，包括和本群互通记忆的群记下的）" if profile.memory_peers(group_id) else "）"),
        *(["团队情况（从本群消息自动整理，可能有误）"]
          if authorize_learning(onboarding, group_id, host, model).allowed else []),
        *([f"登记的资料：{_names(public)}"] if public else []),
        *(["提问时所指的群文件和图片"] if group_id in profile.file_groups else []),
    ]


def render(items: list[Ability], refer_to: list[str]) -> str:
    lines = ["能用的："]
    lines += [f"- {item.name}：{item.usage}" for item in items if item.state == ON]
    for state, title in ((OFF, "还没开通的（要用请找管理员）："), (NEVER, "这个群按规定不能开通的：")):
        if names := [item.name for item in items if item.state == state]:
            lines.append(title + "；".join(names))
    lines.append("在群里回答时能参考的内容：" + "；".join(refer_to))
    # 私聊问答、查邮件只对点名的人开放。不论开没开都写同一句，既不透露，也不让它断言没有
    lines.append("私聊里能做什么不在这份清单里：问到就说这里看不到，请向管理员确认，不要说有或没有。")
    return "\n".join(lines)


def _names(items) -> str:
    return "、".join(f"「{item.name}」" for item in items)
