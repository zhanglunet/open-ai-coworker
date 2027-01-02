#!/usr/bin/env python3
"""代码+需求知识库生成器（docs/kb/），纯标准库。

方法参考 req-code-kb（https://github.com/zhanglunet/req-code-kb，
MIT）：按需求建页，每页只给最小完备上下文——需求出处、对应代码
模块与关键符号、对应测试、当前状态；另附机器可读 context.jsonl。

- 需求页分人工区与生成区（HTML 注释标记分隔）：生成器只重写
  生成区，人工区原样保留（首次生成时填入默认说明，之后可手改）。
- 生成区内容来自扫描：src/ 用 ast 提取模块 docstring 首行、
  类与函数签名；docs/*.md 标题；tests/ 测试类名。确定性输出，
  同一仓库状态生成结果逐字一致。
- 「随仓更新」靠 CI 门禁：`--check` 时生成结果与仓内不一致
  即非零退出，改了代码/文档没同步知识库的 PR 会红。
  没有独立实时同步服务。

用法：
  python3 scripts/build_kb.py           # 生成/更新 docs/kb/
  python3 scripts/build_kb.py --check   # 只校验是否过期
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

MANUAL_START = "<!-- kb:manual:start -->"
MANUAL_END = "<!-- kb:manual:end -->"
GEN_START = "<!-- kb:generated:start -->"
GEN_END = "<!-- kb:generated:end -->"

# 需求注册表：id / 标题 / 状态 / 需求文档 / 代码文件 / 测试文件 / 人工说明
REQUIREMENTS: list[dict] = [
    {
        "id": "identity-onboarding",
        "title": "档案与入职审批",
        "status": "已实现",
        "docs": ["docs/PRD.md", "docs/AUTH-DESIGN.md"],
        "files": [
            "src/open_ai_coworker/profile.py",
            "src/open_ai_coworker/onboarding.py",
            "src/open_ai_coworker/coworker.py",
            "src/open_ai_coworker/people.py",
            "src/open_ai_coworker/approvals.py",
        ],
        "tests": [
            "tests/test_open_ai_coworker.py",
            "tests/test_people.py",
            "tests/test_approvals.py",
            "tests/test_handover.py",
        ],
        "manual": "需求出处：PRD 第一期范围第 1 条。档案（姓名/部门/直属上级/scopes/群白名单/敏感群）与入职状态机 draft→pending_supervisor→pending_department→active；上级审批须本人；停用恢复须重新审批。auth_mode=feishu 时两道审批只接受本人点击飞书卡片，审批人固定为名册人员 ID；默认 local 模式身份自报。加锁顺序见 coworker 模块，方案见 docs/AUTH-DESIGN.md。改这块先读 profile 与 onboarding 两个模块及对应测试类。换上级、部门或审批人用 CoworkerStore.handover（CLI handover）：保留其余字段、旧批准作废、重新提交入职审批，规则见 docs/AUTH-DESIGN.md「交接」。",
    },
    {
        "id": "permissions",
        "title": "权限边界",
        "status": "已实现",
        "docs": ["docs/PRD.md"],
        "files": [
            "src/open_ai_coworker/permissions.py",
            "src/open_ai_coworker/profile.py",
        ],
        "tests": ["tests/test_open_ai_coworker.py", "tests/test_governance.py", "tests/test_external_groups.py", "tests/test_shared_memory.py"],
        "manual": "需求出处：PRD 第一期范围第 2 条。群白名单、敏感群与外部群记忆隔离（群记忆默认不跨群，档案 memory_circles 指定的几组普通群互通）、写操作默认人工审批（write:auto 免审批）、未声明 scope 拒绝。回答提问可按群授权免逐条审批（authorize_auto_reply）；私聊提问按人授权（authorize_private_chat）。收消息/起草/发送统一走 authorize_group_action（在职+scope+白名单）。L1/L2 分级与任务网的对应见 tasknet-agentnet 页。",
    },
    {
        "id": "memory",
        "title": "团队记忆",
        "status": "已实现（v1）",
        "docs": ["docs/PRD.md", "docs/SKILLS.md", "docs/ontology-pilot.md", "docs/FEISHU.md"],
        "files": [
            "src/open_ai_coworker/memory.py",
            "src/open_ai_coworker/proposals.py",
            "src/open_ai_coworker/practices.py",
            "src/open_ai_coworker/approvals.py",
            "src/open_ai_coworker/storage.py",
        ],
        "tests": ["tests/test_open_ai_coworker.py", "tests/test_governance.py", "tests/test_ontology_memory.py", "tests/test_proposals.py", "tests/test_practices.py"],
        "manual": "需求出处：PRD 第一期范围第 4 条。rule/skill/fact 三类，纠正 supersede 不删旧。source_group 标注来源群；给某群起草时用 list_for_group 取记忆，不要直接用 list。skill 类条目是技能沉淀入口，流程见 docs/SKILLS.md。本体关联 about_person/about_project 存稳定编号（urn:onto:...），写入时原文引用经别名表解析、解析不了保留原文标记未解析；recall 按人/项目查、敏感群只报数量，history 看纠正链，link_rate 报关联率分母，见 docs/ontology-pilot.md。群里说「记住……」先存为提议（proposals），直属上级在卡片上批准后才写入（serve-webhook --teach 启用，默认关），见 docs/FEISHU.md 第 10 节。「记住做法：……」教的分步骤做法单独存（practices），按来源群隔离、保留旧版本，也由直属上级批准，起草时怎么用见模型接入。",
    },
    {
        "id": "drafts-feishu",
        "title": "草稿门与飞书接入",
        "status": "已实现（基本流程已在真实飞书走通，未全面验收）",
        "docs": ["docs/PRD.md", "docs/FEISHU.md"],
        "files": [
            "src/open_ai_coworker/drafts.py",
            "src/open_ai_coworker/approvals.py",
            "src/open_ai_coworker/people.py",
            "src/open_ai_coworker/inbox.py",
            "src/open_ai_coworker/storage.py",
            "src/open_ai_coworker/feishu.py",
            "src/open_ai_coworker/feishu_crypto.py",
            "src/open_ai_coworker/feishu_ws.py",
            "src/open_ai_coworker/cli.py",
        ],
        "tests": [
            "tests/test_approvals.py",
            "tests/test_feishu.py",
            "tests/test_feishu_crypto.py",
            "tests/test_feishu_ws.py",
            "tests/test_hardening.py",
            "tests/test_governance.py",
            "tests/test_open_ai_coworker.py",
        ],
        "manual": "需求出处：PRD 第一期范围第 3、6 条与 docs/FEISHU.md。AI 只起草、人工批准后 sendable、起草人不能自批（例外：档案 auto_reply_groups 里的群回答提问时按授权放行，decided_by 记 auto_reply），send_draft 须过授权检查、跨进程只发一次并标 sent；收消息按 message_id 去重；卡片审批在 approvals，点击人只认飞书回调的 open_id，方案见 docs/AUTH-DESIGN.md；飞书凭据只读环境变量；webhook 始终校验 verification token，配置 FEISHU_ENCRYPT_KEY 后另外验签、解密并拒绝明文（feishu_crypto，可选依赖 cryptography）；serve-ws 用官方 SDK 的长连接收事件（feishu_ws，可选依赖 requirements-ws.txt，版本固定），与 webhook 共用处理流程。真机验收清单和结果在 docs/FEISHU.md，没有打勾的项目不要宣称已验收。",
    },
    {
        "id": "model",
        "title": "模型接入与自动起草",
        "status": "已实现、默认关闭（自动起草、定时任务、巡检、读文档等基本流程已在真实飞书走通，未全面验收）",
        "docs": ["docs/MODEL-DESIGN.md"],
        "files": [
            "src/open_ai_coworker/model.py",
            "src/open_ai_coworker/safe_http.py",
            "src/open_ai_coworker/drafting.py",
            "src/open_ai_coworker/abilities.py",
            "src/open_ai_coworker/requirements.py",
            "src/open_ai_coworker/usage.py",
            "src/open_ai_coworker/autodraft.py",
            "src/open_ai_coworker/timings.py",
            "src/open_ai_coworker/schedules.py",
            "src/open_ai_coworker/timers.py",
            "src/open_ai_coworker/scheduling.py",
            "src/open_ai_coworker/patrol.py",
            "src/open_ai_coworker/learning.py",
            "src/open_ai_coworker/private_chat.py",
            "src/open_ai_coworker/documents.py",
            "src/open_ai_coworker/document_reader.py",
            "src/open_ai_coworker/file_reader.py",
            "src/open_ai_coworker/file_text.py",
            "src/open_ai_coworker/search_service.py",
            "src/open_ai_coworker/search_answer.py",
            "src/open_ai_coworker/minutes.py",
            "src/open_ai_coworker/work_content.py",
            "src/open_ai_coworker/works.py",
            "src/open_ai_coworker/slides.py",
            "src/open_ai_coworker/infographic.py",
            "src/open_ai_coworker/making.py",
            "src/open_ai_coworker/changes.py",
            "src/open_ai_coworker/document_writer.py",
            "src/open_ai_coworker/writing.py",
            "src/open_ai_coworker/progress.py",
            "src/open_ai_coworker/todos.py",
            "src/open_ai_coworker/tasking.py",
            "src/open_ai_coworker/meetings.py",
            "src/open_ai_coworker/booking.py",
            "src/open_ai_coworker/topics.py",
            "src/open_ai_coworker/screening.py",
            "src/open_ai_coworker/exemption_rules.py",
            "src/open_ai_coworker/exemptions.py",
            "src/open_ai_coworker/approval_types.py",
            "src/open_ai_coworker/approval_forms.py",
            "src/open_ai_coworker/filings.py",
            "src/open_ai_coworker/applying.py",
            "src/open_ai_coworker/prechecks.py",
            "src/open_ai_coworker/prechecking.py",
            "src/open_ai_coworker/mailboxes.py",
            "src/open_ai_coworker/mailing.py",
            "src/open_ai_coworker/permissions.py",
            "src/open_ai_coworker/im.py",
            "src/open_ai_coworker/inbox.py",
            "src/open_ai_coworker/memory.py",
            "src/open_ai_coworker/drafts.py",
            "src/open_ai_coworker/approvals.py",
            "scripts/try_cases.py",
            "tests/cases/typical_questions.json",
            "scripts/try_patrol.py",
            "tests/cases/patrol_chats.json",
            "src/open_ai_coworker/practices.py",
            "scripts/try_practices.py",
            "tests/cases/practice_questions.json",
            "scripts/try_private.py",
            "tests/cases/private_questions.json",
            "scripts/try_documents.py",
            "tests/cases/document_questions.json",
            "scripts/try_files.py",
            "tests/cases/file_questions.json",
            "scripts/try_prechecks.py",
            "tests/cases/approval_prechecks.json",
            "scripts/try_topics.py",
            "tests/cases/topic_questions.json",
            "scripts/try_making.py",
            "tests/cases/making_requests.json",
            "scripts/try_minutes.py",
            "tests/cases/meeting_transcripts.json",
        ],
        "tests": [
            "tests/test_model.py",
            "tests/test_mentions.py",
            "tests/test_exemptions.py",
            "tests/test_drafting.py",
            "tests/test_abilities.py",
            "tests/test_autodraft.py",
            "tests/test_responsive.py",
            "tests/test_auto_reply.py",
            "tests/test_private_chat.py",
            "tests/test_learning.py",
            "tests/test_schedules.py",
            "tests/test_timers.py",
            "tests/test_requirements.py",
            "tests/test_typical_cases.py",
            "tests/test_patrol.py",
            "tests/test_patrol_cases.py",
            "tests/test_practice_drafting.py",
            "tests/test_practice_cases.py",
            "tests/test_private_cases.py",
            "tests/test_documents.py",
            "tests/test_files.py",
            "tests/test_writing.py",
            "tests/test_tasking.py",
            "tests/test_booking.py",
            "tests/test_approval_flow.py",
            "tests/test_precheck_cases.py",
            "tests/test_mailing.py",
            "tests/test_search.py",
            "tests/test_minutes.py",
            "tests/test_making_cases.py",
            "tests/test_making.py",
            "tests/test_topics.py",
        ],
        "manual": "需求出处：docs/MODEL-DESIGN.md。要先确认的话题（topics 管登记和裁决人，screening 判断，档案 confirm_topics，默认空）：直接回复和私聊的回答写好后、存草稿前先找关键词、再单独问一次模型，结果存草稿的 topic_check；涉及、拿不准、没判断成或话题改过的不直接发，送写明的确认人，涉及几个人的送直属上级；会漏，不是权限隔离。上网搜索（search_service、search_answer，档案 search_groups 和 search_host，默认空）只认「上网查：……」，搜索词原文发给博查，发之前拦人名、资料名称和禁用词；模型只看搜索词和结果，网址由程序附上，不打开网页；次数在 usage.jsonl 里和模型调用分开计。做 PPT 和信息图（works 管提议和状态，making 管流程，work_content 核对内容，slides 和 infographic 排版，档案 make_groups 授权，默认空）：模型只写内容，程序按固定版式生成；同样内容生成的文件须逐字节相同，批准后据此核对，改排版时不要引入时间和随机数；每份都由直属上级看过文件再批准，不能免审；信息图要可选依赖 Pillow 和中文字体。整理会议纪要（minutes，档案 minutes_groups 授权，默认空）只读提问里附了链接、且提问人是所有者的那份妙记，文字记录不落盘，模型只看要求和记录；负责人和期限由程序到依据的原话里核对，回复一律逐条批准（permissions.authorize_auto_reply 看 minutes_note），不建任务。邮件（mailboxes、mailing，档案 mailboxes 登记，默认空）只在私聊里办、只读，点名的人才能问，结果只给本人，内容不落盘；飞书发信只接受用户本人授权，所以只拟不发；收件人由程序从原信里取，来信不可信。查忙闲、约会议、改期和取消（meetings、booking，档案 meeting_groups 授权，默认关）写日历的每次都逐条批准，日程建在应用自己的日历上，结果只私聊告诉提出人。飞书审批（档案 approval_types 登记，默认空；approval_forms 读写表单）：查进度和代拟（filings、applying）按群授权，代拟的只能由申请人本人在卡片上确认，办完即清空内容；预审（prechecks、prechecking）由 approval_task 事件触发，按清单逐条给结论，依据由程序核对，意见只私聊给审批人；程序里没有同意、拒绝审批的接口，也不要加；改指令前后用 scripts/try_prechecks.py 试。免逐条审批（exemption_rules 管种类、上限和内容条件，exemptions 管暂停、放行和汇总，档案 exemptions 按群按种类授权，默认空）：以上和以下说的逐条批准，开了免审且符合条件的由程序放行，decided_by 记为 exempt；不符合的照旧发卡片；先只用提出人的原话整理（own_words），要参考群里其他消息的不免，不要改成一律给近期消息。建飞书任务并跟进（todos、tasking，档案 task_groups 授权，默认关）每个任务和每条提醒都逐条批准，以飞书里的状态为准，负责人本人确认或飞书标记完成才算办完。被 @ 后起草回复并自动送审（autodraft，serve-webhook --auto-draft 启用，默认关）；auto_reply_groups 里的群不送审、直接回复，判定在 permissions.authorize_auto_reply；收到提问加表情，等批准、没答成时在提问下面回一句写死的说明（autodraft._report_group，同一条提问最多一句，不走草稿门，所以不能放 AI 生成的内容）；在话题里提问时优先用本话题的消息（drafting.topic_messages，按收件箱的 thread_id 和话题开头的消息 ID 认）；近期消息里请它写资料、建任务、约会议的，由 progress 按提议状态附上「办理情况」，新增这类要求时一起补；提问被撤回（im.message.recalled_v1）时取消排队、作废没发出的草稿和没批准的提议；不同群并行（COWORKER_PARALLEL_JOBS），同一个群按顺序；各环节耗时在 timings，用 model jobs 看。自动了解团队（learning，档案 auto_learn 授权，默认关）由单独的线程每小时从飞书读所在的内部群，整理结果存 learned.json，只在来源群使用（以及 private_chat 按提问人所在的群使用）、不进 memory，新进的内部群自动加入白名单和 model_groups；私聊提问（private_chat，档案 private_chat_users 点名，默认关；「新对话」由 ChatStarts 记起点，只影响带哪些问答，不删记录）直接回复，每次向飞书核对提问人所在的群、只用这些群的内容，私聊不进 inbox；模型无工具、只能写草稿；外发须在档案授权并经入职审批，记忆的来源群也须获准外发。工作要求（requirements）由直属上级修改，generate_reply 每次读取，外部群不使用。做法（practices，群里教、上级批准）随起草发给模型，由模型自选或按「名称」点名，草稿的 practice_ids / practice_note 记下参考了哪版，改指令前后用 scripts/try_practices.py 试；外部群和巡检不使用。定时任务（schedules，serve-webhook --schedule 启用，默认关）到点排入同一个队列，按任务+日期去重；群里设定时消息（timers 管识别和提议，scheduling 管整理、送审、取消和到点照发，同时开了 --schedule 和 --auto-draft 才启用，授权看 permissions.authorize_scheduling）每一条由直属上级批准才写进 schedules，设定本身不免审；固定内容到点照批准的原文发，decided_by 记为 preset，不一致就不发、不改成送审；只把提出人的话和他回复的那条消息给模型；用量（usage）每次调用经 UsageLog.call 占名额并记录用途和任务编号，上限有每日次数、每日和每月 token、单个群；超限异常的 notice 是可直接发给提问人的固定文字；预警在 usage.pending_alerts，由 autodraft 在每个任务后检查。群内巡检（patrol，patrol try 试跑、schedule add --patrol 定时）须在档案 patrol_groups 单独授权：模型只返回消息编号，程序核对后用原文拼提醒，草稿的 about 记下所提消息、避免重复，改指令前后用 scripts/try_patrol.py 试。云文档和多维表格（documents 管登记和选取，document_reader 管读取，档案 documents 按群登记，默认空）只在回答群里提问时现读、不落盘，没登记给本群的链接不读；草稿的 documents 记下用到的链接，撤回后不能再批准或发送（permissions.check_draft_documents），改指令前后用 scripts/try_documents.py 试。群里的文件和图片（file_reader 下载，file_text 在限时的子进程里解析，档案 file_groups 按群授权，默认空）只在群里提问时读提问所指的，不落盘；PDF 要可选依赖 pypdf，看图要 COWORKER_MODEL_IMAGES=on；草稿的 file_note 记下读了什么，收回授权后不能再批准或发送（permissions.check_draft_files），改指令前后用 scripts/try_files.py 试。写多维表格和云文档（changes 管提议和状态，document_writer 核对字段、算改前改后并写飞书，writing 管整理、执行和通知，档案 documents 的 write_groups 单独授权，默认空）由群里固定说法提出、直属上级逐条批准（permissions.authorize_write，write:auto 和直接回复都不免）；执行前用同样输入重算，和卡片不一致就不写并重新送审；先落盘 writing 再写，写没写成说不准时记 unknown、不重试。携带凭据的请求一律用 safe_http（禁止重定向）。换模型或改 drafting 的指令前后，用 scripts/try_cases.py 跑典型问题并人工比较。",
    },
    {
        "id": "im-wechat",
        "title": "IM 抽象与微信研究",
        "status": "飞书已实现；微信为研究结论（不接入）",
        "docs": ["docs/WECHAT-RESEARCH.md", "docs/FEISHU.md"],
        "files": [
            "src/open_ai_coworker/im.py",
            "src/open_ai_coworker/feishu.py",
        ],
        "tests": ["tests/test_feishu.py"],
        "manual": "需求出处：docs/WECHAT-RESEARCH.md。第二期其他 IM 实现 im.IMAdapter（企微智能机器人长连接优先）；个人微信无官方 API、非官方手段违规，只研究不接入，不留空壳代码。",
    },
    {
        "id": "tasknet-agentnet",
        "title": "与任务网/AgentNet 结合",
        "status": "领单客户端+模拟服务端已实现，未联调",
        "docs": [
            "docs/TASKNET-AGENTNET.md",
            "docs/DEPLOYMENT-MODES.md",
            "docs/agent-card.example.json",
        ],
        "files": [
            "src/open_ai_coworker/tasknet.py",
            "scripts/mock_tasknet_server.py",
            "src/open_ai_coworker/permissions.py",
            "src/open_ai_coworker/drafts.py",
            "src/open_ai_coworker/audit.py",
        ],
        "tests": ["tests/test_tasknet.py"],
        "manual": "需求出处：docs/TASKNET-AGENTNET.md 与 docs/DEPLOYMENT-MODES.md。三层分工（目录/派单验收/执行）、一套代码双部署模式、公网出站轮询与内网直连同一 HTTP 协议、L1 自动起草/L2 草稿门、数据分级 fail-close、幂等去重落盘。领单客户端与模拟服务端已实现，未与真实任务网/AgentNet 联调；默认执行器只起草不外发。",
    },
    {
        "id": "skills",
        "title": "技能层（引用 Superpowers / livepowers）",
        "status": "引用已落地；装配工具二期",
        "docs": ["docs/SKILLS.md"],
        "files": [
            "src/open_ai_coworker/memory.py",
            "src/open_ai_coworker/profile.py",
        ],
        "tests": [],
        "manual": "需求出处：docs/SKILLS.md。本仓管身份治理，技能包引用 Superpowers（编码方法）与 livepowers（业务工作流），只链接不 vendor。装什么技能才声明什么 scope；记忆 skill 条目是沉淀入口。",
    },
    {
        "id": "portability",
        "title": "导出、导入积累的内容",
        "status": "已实现，未在真实飞书验收",
        "docs": ["docs/PORTABILITY.md", "docs/import-template.md"],
        "files": [
            "src/open_ai_coworker/bundle.py",
            "src/open_ai_coworker/exporting.py",
            "src/open_ai_coworker/importing.py",
            "src/open_ai_coworker/approvals.py",
        ],
        "tests": ["tests/test_portability.py"],
        "manual": "需求出处：issue 91 与 docs/PORTABILITY.md。bundle 管 Markdown 格式的读写，exporting 决定带什么：只带现行有效的工作要求、记忆、做法、定时任务；敏感群、外部群、不在白名单的群和像密钥的内容一律不带，没有开关，提到人的默认不带，没带的逐条报原因。importing 先比对（plan，不写入），再存成待批准的批次，直属上级批准后写入；批准时重新比对，变了就作废；状态 applying 表示写到一半，再批准一次接着写，各存储按 key 去重。导入不带授权，定时任务导入后是暂停的。改格式要保证往返一致，旧格式的文件仍能读，不能读就升格式号。新增一类内容时，先想好隔离规则和人名检查。",
    },
    {
        "id": "guide",
        "title": "上手指南与岗位示例",
        "status": "已写好；示例能导入，回答效果未用真实模型验证",
        "docs": ["docs/GUIDE.md", "docs/examples/team-assistant.md", "docs/examples/internal-helpdesk.md",
                 "docs/examples/project-followup.md"],
        "files": ["src/open_ai_coworker/bundle.py", "src/open_ai_coworker/abilities.py"],
        "tests": ["tests/test_guide.py"],
        "manual": "需求出处：issue 93。给不写代码的人看，不放实现细节。改了群里的固定说法、授权规则、外发内容或限额时，要同步改 docs/GUIDE.md；某项功能在真实飞书验过后，去掉文中的「未验」。岗位示例是 import 能读的内容包，内容全部虚构，单测会真的导入一遍；新增示例要在指南里链接。",
    },
    {
        "id": "audit-cli",
        "title": "审计与 CLI",
        "status": "已实现",
        "docs": ["docs/PRD.md"],
        "files": [
            "src/open_ai_coworker/audit.py",
            "src/open_ai_coworker/cli.py",
        ],
        "tests": ["tests/test_open_ai_coworker.py", "tests/test_feishu.py"],
        "manual": "需求出处：PRD 第一期范围第 5、8 条。append-only JSONL 审计覆盖建档案/入职迁移/记忆/草稿入队与裁决与发送；CLI 子命令 init/onboard/memory/draft/feishu/audit，数据目录默认 ./.coworker。",
    },
    {
        "id": "web-console",
        "title": "只读后台",
        "status": "第一批五页已实现，未经真实租户和反向代理验收",
        "docs": ["docs/WEB-DESIGN.md"],
        "files": [
            "src/open_ai_coworker/web.py",
            "src/open_ai_coworker/web_login.py",
            "src/open_ai_coworker/web_data.py",
            "src/open_ai_coworker/web_pages.py",
        ],
        "tests": ["tests/test_web.py"],
        "manual": "需求出处：docs/WEB-DESIGN.md。直属上级和管理员用浏览器查看总览、待处理、活动记录、用量、权限和群；只能看，批准和授权不在网页上做。独立进程、只监听本机、不写数据目录、不持有密钥。改动时注意：新的正文字段先决定能不能显示（web_data.hidden_draft / hidden_group），文字一律经 web_pages.tag 转义。",
    },
    {
        "id": "public-safe-kb",
        "title": "脱敏、知识库与开发日志",
        "status": "已实现",
        "docs": ["docs/devlog/README.md"],
        "files": [
            "scripts/check_public_safe.py",
            "scripts/build_kb.py",
        ],
        "tests": ["tests/test_public_safe.py", "tests/test_hardening.py", "tests/test_build_kb.py"],
        "manual": "开源仓脱敏：无公司名/真实人名/私有仓链接，示例虚构；check_public_safe.py 通用模式拦截，CI 把关。本知识库由 build_kb.py 生成、CI --check 防过期；开发日志 docs/devlog/ 是时间线，不进 context.jsonl 需求清单。",
    },
]


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = [a.arg for a in node.args.args]
    if node.args.vararg:
        args.append("*" + node.args.vararg.arg)
    args += [a.arg for a in node.args.kwonlyargs]
    if node.args.kwarg:
        args.append("**" + node.args.kwarg.arg)
    return f"{node.name}({', '.join(args)})"


def scan_python(path: Path) -> dict:
    """提取模块 docstring 首行、顶层类（含方法名）与函数签名。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    doc = (ast.get_docstring(tree) or "").strip().splitlines()
    classes = []
    functions = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = [
                _signature(item)
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not item.name.startswith("_")
            ]
            classes.append({"name": node.name, "methods": methods})
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                functions.append(_signature(node))
    return {
        "doc": doc[0] if doc else "",
        "classes": classes,
        "functions": functions,
    }


def scan_test_classes(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name.endswith("Test")
    ]


def doc_title(path: Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.name


def _generated_section(root: Path, req: dict) -> str:
    lines = ["### 代码模块与关键符号（生成）", ""]
    for rel in req["files"]:
        path = root / rel
        if not path.exists():
            lines.append(f"- `{rel}`（缺失，待补）")
            continue
        if path.suffix == ".py":
            info = scan_python(path)
            lines.append(f"- `{rel}` — {info['doc']}")
            for cls in info["classes"]:
                methods = ", ".join(f"`{m}`" for m in cls["methods"])
                lines.append(f"  - 类 `{cls['name']}`" + (f"：{methods}" if methods else ""))
            for fn in info["functions"]:
                lines.append(f"  - 函数 `{fn}`")
        else:
            lines.append(f"- `{rel}`")
    lines += ["", "### 需求文档（生成）", ""]
    for rel in req["docs"]:
        path = root / rel
        title = doc_title(path) if path.exists() and path.suffix == ".md" else rel
        lines.append(f"- [`{rel}`](../../{rel}) — {title}")
    lines += ["", "### 对应测试（生成）", ""]
    if not req["tests"]:
        lines.append("- （暂无直接测试，状态见上）")
    for rel in req["tests"]:
        path = root / rel
        classes = scan_test_classes(path) if path.exists() else []
        lines.append(f"- `{rel}`：" + (", ".join(f"`{c}`" for c in classes) or "（无测试类）"))
    lines += [
        "",
        "### 最小完备上下文清单（生成）",
        "",
        "改本需求前只需读：",
        "",
    ]
    for rel in req["docs"] + req["files"] + req["tests"]:
        lines.append(f"- `{rel}`")
    return "\n".join(lines) + "\n"


def _extract_manual(existing: str | None, default: str) -> str:
    if existing and MANUAL_START in existing and MANUAL_END in existing:
        start = existing.index(MANUAL_START) + len(MANUAL_START)
        end = existing.index(MANUAL_END)
        return existing[start:end].strip("\n")
    return default


def requirement_page(root: Path, req: dict, existing: str | None) -> str:
    manual = _extract_manual(existing, req["manual"])
    return (
        f"# {req['title']}\n\n"
        f"- 需求 ID：`{req['id']}`\n"
        f"- 当前状态：{req['status']}\n\n"
        f"{MANUAL_START}\n{manual}\n{MANUAL_END}\n\n"
        f"{GEN_START}\n{_generated_section(root, req)}{GEN_END}\n"
    )


def code_index_page(root: Path) -> str:
    lines = [
        "# 代码索引（生成）",
        "",
        "由 `scripts/build_kb.py` 扫描生成，勿手改。改代码后跑生成器更新，CI `--check` 把关。",
        "",
        "## src/ 模块",
        "",
    ]
    src = root / "src"
    for path in sorted(src.rglob("*.py")) if src.exists() else []:
        rel = path.relative_to(root).as_posix()
        info = scan_python(path)
        symbols = [c["name"] for c in info["classes"]] + info["functions"]
        lines.append(f"- `{rel}` — {info['doc']}")
        if symbols:
            lines.append("  - " + ", ".join(f"`{s}`" for s in symbols))
    lines += ["", "## docs/ 文档标题", ""]
    docs = root / "docs"
    for path in sorted(docs.glob("*.md")) if docs.exists() else []:
        rel = path.relative_to(root).as_posix()
        lines.append(f"- [`{rel}`](../{path.name}) — {doc_title(path)}")
    lines += ["", "## tests/ 测试类", ""]
    tests = root / "tests"
    for path in sorted(tests.glob("test_*.py")) if tests.exists() else []:
        rel = path.relative_to(root).as_posix()
        classes = scan_test_classes(path)
        lines.append(f"- `{rel}`：" + ", ".join(f"`{c}`" for c in classes))
    lines.append("")
    lines.append("开发日志在 `docs/devlog/`（时间线），不进本索引与 context.jsonl 需求清单。")
    return "\n".join(lines) + "\n"


def index_page() -> str:
    lines = [
        "# 代码+需求知识库",
        "",
        "按需求建页，每页只给最小完备上下文（需求出处、代码模块与关键符号、",
        "对应测试、当前状态），方法参考",
        "[req-code-kb](https://github.com/zhanglunet/req-code-kb)（MIT，",
        "按需求建代码知识库：一个需求只给最小完备上下文）。",
        "",
        "## 开发流程",
        "",
        "1. 改代码/需求前，先查对应需求页的最小上下文清单，只读清单内文件。",
        "2. 改完跑 `python3 scripts/build_kb.py` 更新知识库，随 PR 一起提交；",
        "   需求页人工区可手改，生成区勿手改。",
        "3. CI 跑 `build_kb.py --check` + unittest + 脱敏检查：改了代码/文档",
        "   没同步知识库，PR 就红。「随仓更新」靠 CI 门禁保证，",
        "   没有独立实时同步服务。",
        "",
        "## 需求页",
        "",
        "| 需求 | 状态 | 页 |",
        "|---|---|---|",
    ]
    for req in REQUIREMENTS:
        lines.append(f"| {req['title']} | {req['status']} | [{req['id']}.md]({req['id']}.md) |")
    lines += [
        "",
        "- [code-index.md](code-index.md)：全仓代码/文档/测试索引（生成）",
        "- [context.jsonl](context.jsonl)：机器可读最小上下文清单（每行一条需求）",
        "",
        "## 与开发日志的分工",
        "",
        "知识库是**需求页**（按主题、随代码更新）；",
        "[开发日志](../devlog/README.md) 是**时间线**（每天一篇、可公开发布）。",
        "日志不进 context.jsonl，避免污染最小上下文。",
        "",
    ]
    return "\n".join(lines)


def context_jsonl() -> str:
    lines = []
    for req in REQUIREMENTS:
        record = {
            "requirement": req["id"],
            "title": req["title"],
            "status": req["status"],
            "files": req["files"],
            "docs": req["docs"],
            "tests": req["tests"],
        }
        lines.append(json.dumps(record, ensure_ascii=False, sort_keys=True))
    return "\n".join(lines) + "\n"


def generate(root: Path) -> dict[str, str]:
    """返回 {相对路径: 期望内容}，不写盘。"""
    outputs: dict[str, str] = {}
    for req in REQUIREMENTS:
        rel = f"docs/kb/{req['id']}.md"
        existing_path = root / rel
        existing = (
            existing_path.read_text(encoding="utf-8") if existing_path.exists() else None
        )
        outputs[rel] = requirement_page(root, req, existing)
    outputs["docs/kb/index.md"] = index_page()
    outputs["docs/kb/code-index.md"] = code_index_page(root)
    outputs["docs/kb/context.jsonl"] = context_jsonl()
    return outputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成/校验 docs/kb 知识库")
    parser.add_argument("--check", action="store_true", help="只校验，过期则非零退出")
    parser.add_argument("--root", default=None, help="仓库根目录（默认脚本上级目录）")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else Path(__file__).resolve().parent.parent
    outputs = generate(root)
    stale = []
    for rel, content in sorted(outputs.items()):
        path = root / rel
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current != content:
            stale.append(rel)
            if not args.check:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
    if args.check and stale:
        print("知识库已过期，请跑 python3 scripts/build_kb.py 更新：")
        for rel in stale:
            print(f"  {rel}")
        return 1
    print("知识库已是最新" if not stale else f"已更新 {len(stale)} 个知识库文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
