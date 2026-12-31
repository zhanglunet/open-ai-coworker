# Open AI Coworker · 开源 AI 同事

给团队智能体一个**组织身份**：姓名、部门、直属上级、入职审批、独立权限边界、团队记忆、审计留痕。开源、**公网自托管**（部署在你自己的服务器/VPS 上）、零第三方依赖（纯 Python 3.11+ 标准库；仅飞书加密回调需要可选依赖 `cryptography`，飞书长连接需要官方 SDK `lark-oapi`，读群里的 PDF 需要 `pypdf`）。

**当前版本：v0.11.0（早期试用版）**，变更见 [CHANGELOG.md](CHANGELOG.md)，下载见 [Releases](https://github.com/zhanglunet/open-ai-coworker/releases)，项目网站：<https://open-ai-coworker.zhanglu-net.workers.dev/>。

> **只在小范围验过，没有全面验收**：2026-12-25 起在一个飞书租户的内部群里，用长连接和一个真实模型走通了基本流程：收发消息、绑定账号、卡片审批、自动起草、直接回复、自动了解团队、群里教它（记住和做法）、晨报、群内巡检、私聊提问、读写云文档和多维表格、读群里的文件和图片、上网搜索、「新对话」和按话题回答、开通功能后的群内通知；停用、重复点击和旧卡片、防 @所有人也验过，外部群隔离是用内部群模拟的。**只验过一部分的**：免审（写资料和晨报直接办过）、用量上限（只试过单个群的每日次数）、限定谁能问（没有让别人用真实账号问过）、导入（批准以后的只在数据副本里模拟过）。**还没有在真实飞书上验过的**：建飞书任务、约会议、飞书审批、邮件、读妙记、做 PPT 和信息图、要先确认的话题、群之间互通记忆、工作要求、加密回调、敏感群的记忆隔离，以及真正有外部人员的群。各项在当时的版本上验，最新版没有全部重验；任务网领单只用仓库自带的模拟服务端测过。正式使用前，请先按 [真机验收清单](docs/FEISHU.md#真机验收清单) 逐项确认。

**第一次用，或者不写代码**：先看[上手指南](docs/GUIDE.md)，里面有群里怎么用、三个可以直接修改的岗位示例、怎么教它、谁能看到什么、费用怎么估，以及批准之前的检查清单。

## 现在能做什么

| 能力 | 状态 |
|---|---|
| 档案、两道入职审批、停用与恢复 | 已实现 |
| 群白名单、敏感群隔离、草稿人工审批、审计日志 | 已实现 |
| 外部群标记：有外部人员的群只用本群记忆，审批时提醒 | 已实现，在真实飞书用内部群模拟验过，真正有外部人员的群未验收 |
| 团队记忆（可纠正、可追溯、可关联到人员和项目） | 已实现 |
| 在群里教它记东西：@ 它说「记住……」，上级批准后写入 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 在群里教它一套做法（名称、什么时候用、步骤），上级批准后，起草时由模型选用或按名称点名 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 工作要求：直属上级随时修改它的做事方式，起草时按它来 | 已实现，未经真实模型与飞书租户验收 |
| 飞书收发消息、审批人绑定飞书账号、卡片审批 | 已实现，基本流程已在真实飞书走通，未全面验收 |
| 飞书加密回调 | 已实现，默认不启用，未经真实租户验收 |
| 飞书长连接：服务器主动连出去，不需要公网入口 | 已实现，须装可选依赖，基本流程已在真实飞书走通，未全面验收 |
| 被 @ 后调用模型自动起草并送审 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 免逐条审批：指定的群里，建任务、提醒、约会议、写资料、定时消息符合条件的直接办，有每日上限，直属上级随时能关 | 已实现，默认关闭，写资料和晨报已在真实飞书免审办过，建任务、提醒和约会议未验收 |
| 直接回复：获授权的群里被 @ 提问，不逐条审批，自己回答 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 要先确认的话题：直接回复的群和私聊提问里，涉及登记的话题时先私聊问确认人，批准后才发，没回应就不发；靠关键词和模型判断，会漏，不是权限隔离 | 已实现，默认不登记，用真实模型试跑过虚构问答，未经飞书租户验收 |
| 介绍自己的功能：在群里问它会什么，按这个群实际授权的功能列出能用什么、怎么用、哪些还没开通 | 已实现，随自动起草启用，未经真实模型与飞书租户验收 |
| 开通功能后在群里通知：入职审批通过、飞书权限也开好后，自动在那个群里说明新开了什么、怎么用 | 已实现，随自动起草启用，自动发通知已在真实飞书走通，未全面验收 |
| 让提问人知道它在处理：提问上加表情，等批准或失败时回一句固定说明，撤回提问就停下 | 已实现，随自动起草启用，表情、先后顺序、失败和额度用完的说明已在真实飞书试过，撤回等未验收 |
| 私聊提问：只对档案点名的人开放，只用提问人也在的内部群的内容；说「新对话」就不再带上之前的问答 | 已实现，默认关闭，在真实飞书问过几次，未全面验收 |
| 自动了解团队：读所在的内部群，整理分工、项目和约定，回答时使用 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 读云文档和多维表格：只读，只读经审批登记给本群的，回答时写明出处 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 限定谁能问：登记的资料可以只让名单里的人问、只给本人的行，答案私聊发 | 已实现，默认关闭，有权限的人问已在真实飞书走通，别人问只在数据副本里模拟过 |
| 群之间互通记忆：记忆默认只在来源群使用，可以指定几个群互通 | 已实现，默认关闭，未经真实模型与飞书租户验收 |
| 读群里的文件和图片：被 @ 提问时读提问所指的那个，支持文本、PDF、Word、Excel 和图片 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 写多维表格和云文档：新增或更新一行、在文档末尾追加，每次由直属上级在卡片上批准后才写 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 建飞书任务并跟进：把群里说定的事建成任务，到期前后提醒，跟到办完；每个任务、每条提醒都先批准 | 已实现，默认关闭，未经真实模型与飞书租户验收 |
| 查忙闲、约会议：查群成员都有空的时间，约会议、改期、取消；每次由直属上级在卡片上批准后才办 | 已实现，默认关闭，未经真实模型与飞书租户验收 |
| 上网搜索：在群里说「上网查：……」才搜，回答附网页链接；搜索词会发给外部搜索服务博查，拦下认得出的内部信息，次数有上限 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收；可能引用过时的网页 |
| 整理会议纪要：妙记的所有者在群里附上链接，它读文字记录，整理结论和待办，或回答提问；一律先批准后发出，不进会议室，不自动建任务 | 已实现，默认关闭，未经真实模型与飞书租户验收 |
| 做 PPT 和信息图：在群里说「做 PPT：……」或「把上面说的做成 PPT」，按固定版式生成可以接着改的 .pptx；「做信息图：……」画流程、要点或条形图。直属上级先看文件，批准后才发到群里 | 已实现，默认关闭，未经真实模型与飞书租户验收 |
| 飞书审批：群里说一句就能查进度、代拟审批单，由申请人本人确认后才提交；审批单到了审批人手里时按清单预审，意见只私聊给审批人。不代替任何人同意或拒绝 | 已实现，默认关闭，未经真实模型与飞书租户验收 |
| 邮件：档案点名的人私聊它，可以查指定邮箱的邮件、概括、拟回信；只读，不能发信，由本人自己发出 | 已实现，默认关闭，未经真实模型与飞书租户验收 |
| 定时任务：到点自动起草（如晨报），批准后才发 | 已实现，默认关闭，基本流程已在真实飞书走通，未全面验收 |
| 在群里设定时消息：@ 它说「明天早上 9 点提醒大家交周报」，直属上级批准后到点发出（开了定时消息免审的群直接设上），能查看和取消 | 已实现，随定时任务和自动起草一起启用，未经真实模型与飞书租户验收 |
| 交接：换上级或部门不用重建档案，一条命令改好并重新送审 | 已实现，在真实飞书只试过改授权后重新审批，换上级和部门未验收 |
| 群内巡检：找没人回答的问题和到期未办的承诺 | 已实现、默认关闭；批准后才发；基本流程已在真实飞书走通，未全面验收 |
| 用量统计与上限：按天、群、用途、任务看 token，填了单价可折算金额；按次数、token 和单个群设上限，快到时私聊提醒直属上级 | 已实现，随自动起草或定时任务启用，统计已用真实模型核对过，单个群的每日次数上限和提醒已在真实飞书试过，按 token 的上限未验收 |
| 只读后台：用浏览器看待处理、活动记录、用量和权限，不能在网页上批准或授权 | 已实现，须另外启动，已在真实数据上打开过，未全面验收 |
| 导出和导入：把规则、做法、工作要求和定时任务导出成一份 Markdown；导入的由直属上级批准后才用 | 已实现，导出和送审已在真实环境试过，批准之后的只在数据副本里模拟过 |
| 任务网领单客户端 + 模拟服务端 | 已实现，默认只整理文本、不调用模型；未与真实任务网/AgentNet 联调 |
| 其他 IM、业务系统连接器 | 未实现，见[路线图](#mvp-范围与路线图) |

## 与豆包「AI 同事」的差异

字节豆包「AI 同事」把智能体做成飞书通讯录里的正式成员——独立账号、工牌、部门与直属上级、两道入职审批、独立权限、全程审计。本项目对标这套语义，但走另一条路：

| | 豆包 AI 同事 | Open AI Coworker |
|---|---|---|
| 身份 | 飞书通讯录正式编制（平台特权） | 机器人身份模拟编制，档案与审批在自有系统 |
| 部署 | 字节云端 | **开源、公网自托管**：跑在你自己的服务器上，数据在自己手里（内网部署是可选变体，不是主口径） |
| 模型 | 豆包大模型 | BYO 模型（OpenAI 兼容接口，云端或自建；默认不调用） |
| 治理 | 平台权限与审计 | 自有权限策略 + append-only 审计日志 |
| 价格 | 按席位/点数订阅 | MIT 开源，只付自己的模型与算力成本 |

一句话：**豆包有工牌，我们有档案、审批和审计**——编制模拟不了，但治理可以做得更透明。

## 系统架构

![系统架构图：群里有人 @ AI 同事后，消息经飞书接入和自动起草变成草稿，审批人批准后才发回群里，获授权的群不逐条审批；任务网的写操作任务也先进草稿队列；档案、权限、团队记忆、审计与用量为各步共用](site/architecture.svg)

蓝框已实现、本机可试；红色虚线框的代码已写好，但没有充分验证：飞书接入、卡片审批和自动起草只在内部群走通了基本流程，任务网领单没有和真实任务网联调；灰色点线框还没有做。

### 架构六层

1. **身份层**（已实现）：AI 同事档案——姓名/部门/直属上级/可协作范围；入职状态机 `draft → pending_supervisor → pending_department → active`，可停用，停用后恢复须重新审批。审批人可绑定飞书账号、本人点卡片批准（[docs/AUTH-DESIGN.md](docs/AUTH-DESIGN.md)）；默认的 `local` 模式下身份仍是自报的，仅供试用。
2. **权限层**（已实现）：群白名单、敏感群记忆隔离、外部群不带入内部记忆、写操作默认人工审批、scope 能力声明检查。
3. **记忆层**（已实现 v1）：团队记忆（rule/skill/fact），带来源与版本；纠正时旧条目标记 superseded 不删除，可追溯可回滚。条目可关联本体稳定编号（about_person/about_project，见 [docs/ontology-pilot.md](docs/ontology-pilot.md)）。
4. **运行时**（部分实现）：定时起草与群内巡检已实现（见 [docs/MODEL-DESIGN.md](docs/MODEL-DESIGN.md#定时任务)），建飞书任务后到期提醒也已实现；长程任务、沙箱执行未实现。
5. **连接层**（已实现飞书）：IM 抽象层（`im.IMAdapter`）+ 飞书企业自建应用机器人真接入（发送过草稿门、事件订阅 webhook 收消息；**长连接的基本流程已在真实飞书走通，webhook 和加密回调未经真实租户验收**，见 [docs/FEISHU.md](docs/FEISHU.md)）。第二期接其他 IM——企业微信智能机器人长连接优先，个人微信只研究不接入（[docs/WECHAT-RESEARCH.md](docs/WECHAT-RESEARCH.md)）；业务系统走 MCP 连接器（后续期）。
6. **模型与计费**（部分实现）：BYO 模型接入、外发授权（档案写明哪些群可发给哪个模型，随入职审批）、每日与每群限额、用量记录与预警已实现，**已在真实飞书群里配合一个真实模型使用，按 token 的上限未验收**，见 [docs/MODEL-DESIGN.md](docs/MODEL-DESIGN.md)；点数额度与部门成本归集未实现。

草稿队列贯穿各层：AI 只起草回复，人工 approve 后标记 `sendable`，再经 `feishu send-draft` 发出并标记 `sent`（在飞书卡片上批准则自动发送）；未批准的发不出去。例外是[按群授权的直接回复](docs/MODEL-DESIGN.md#直接回复按群授权不逐条审批)：入职审批时批准一次，之后该群里 @ 它的提问由它直接回答；敏感群和有外部人员的群不能这样授权。建任务、约会议等操作可以[按群、按种类免审](docs/MODEL-DESIGN.md#指定的群免逐条审批)。[私聊提问](docs/MODEL-DESIGN.md#私聊提问按人授权)同样批准一次，按人授权。

与任务派单/验收系统（任务网）及智能体目录（AgentNet）的结合已实现通用领单客户端与模拟服务端、**未与真实实例联调**：公网实例以出站轮询领单（内网不开放入站），L1 自动起草、L2 过草稿门，见 [docs/TASKNET-AGENTNET.md](docs/TASKNET-AGENTNET.md)。公网与组织内网用同一套代码、两种部署模式（不 fork 内网版），设计见 [docs/DEPLOYMENT-MODES.md](docs/DEPLOYMENT-MODES.md)。

## 技能层：引用 Superpowers 与 livepowers

本项目管组织身份与治理（档案/审批/权限/记忆/审计），不自研工作方法论；AI 同事的技能包引用两个公开开源项目（只链接引用，不拷贝代码）：

- **[Superpowers](https://github.com/obra/superpowers)**（MIT）：编码类工作方法——brainstorm、写计划、TDD、代码评审等可组合技能。
- **[livepowers](https://github.com/zhanglunet/livepowers)**（MIT）：业务智能体工作流（活产品范式）——探索留证据、成功路径固化为经测试的能力、独立验收；定位「业务智能体的 Superpowers」。

按岗位二选一或叠加装配；团队记忆的 `skill` 类条目是技能沉淀入口（纠正→验证→固化）。装配与档案 scopes、任务网派单的对应关系见 [docs/SKILLS.md](docs/SKILLS.md)。

## 代码+需求知识库与开发日志

开发全程参考代码文档知识库方法：[req-code-kb](https://github.com/zhanglunet/req-code-kb)（MIT，按需求建代码知识库：一个需求只给最小完备上下文，来源是代码、需求文档与群消息，零依赖 Python）。本仓知识库在 [docs/kb/](docs/kb/index.md)：按需求分页（需求出处/代码模块与关键符号/对应测试/当前状态/最小上下文清单）+ 机器可读 `context.jsonl`，由 `scripts/build_kb.py` 扫描代码/文档/测试生成。改代码前先查对应需求页，改完跑生成器更新；CI 的 `--check` 门禁保证知识库随仓同步（没有独立实时同步服务，靠 CI 把关）。

开发日志在 [docs/devlog/](docs/devlog/README.md)：每天一篇、按可公开发布口径写（脱敏、如实标未验收），随当日 PR 提交。日志是时间线，知识库是需求页，两者分工。

## 快速开始

需要 Python 3.11+ 和 git，无需安装其他依赖。

```bash
git clone --branch v0.11.0 https://github.com/zhanglunet/open-ai-coworker.git
cd open-ai-coworker
export PYTHONPATH=src

# 1. 建档案（状态 draft；--groups 填飞书群 chat_id，oc_ 开头）
python3 -m open_ai_coworker init --name 小同 --department 产品部 \
  --supervisor 王经理 --groups oc_group1,oc_secret --sensitive-groups oc_secret

# 2. 入职两道审批（上级审批须直属上级本人）
python3 -m open_ai_coworker onboard submit --actor admin
python3 -m open_ai_coworker onboard approve-supervisor --actor 王经理
python3 -m open_ai_coworker onboard approve-department --actor 部门负责人

# 以上身份是自报的，仅供试用；正式使用请改为审批人在飞书卡片上批准，
# 见 docs/FEISHU.md「启用飞书认证模式」

# 3. 团队记忆：被纠正的规则沉淀下来，全组受益
python3 -m open_ai_coworker memory add --kind rule \
  --content "周报周四 17 点前交" --source 王经理纠正
# 来自某个群的记忆用 --group 标注来源；默认只在该群使用，不会出现在其他群的列表里
# 几个群要互通记忆，用 handover --share-memory 群ID,群ID 指定，见 docs/MODEL-DESIGN.md「指定的群互通记忆」
# 有外部人员的群，建档案时用 --external-groups 标出，见 docs/FEISHU.md 第 3 节
python3 -m open_ai_coworker memory list --group oc_group1
python3 -m open_ai_coworker memory list
# 不该再用的，用 memory withdraw <条目ID> 撤回，记录仍保留

# 4. 回复草稿：AI 起草，人工确认后发送到飞书
python3 -m open_ai_coworker draft add --group oc_group1 --content "收到，明天给结论" --by 小同
python3 -m open_ai_coworker draft list
python3 -m open_ai_coworker draft approve <草稿ID> --by 王经理
export FEISHU_APP_ID=cli_xxxxxxxxxxxx
export FEISHU_APP_SECRET=<开放平台复制，勿提交进仓库>
python3 -m open_ai_coworker feishu send-draft <草稿ID> --by 王经理
# 或让直属上级在飞书卡片上批准，批准后自动发送（须先绑定身份，见 docs/FEISHU.md）
# python3 -m open_ai_coworker feishu request-approval <草稿ID>

# 5. 接收飞书群消息（事件订阅 webhook，公网须 HTTPS 反代）
export FEISHU_VERIFICATION_TOKEN=<事件订阅页的 token>
# 正式使用前请启用加密回调（FEISHU_ENCRYPT_KEY），见 docs/FEISHU.md 第 9 节
python3 -m open_ai_coworker feishu serve-webhook --port 8765
# 服务器没有公网入口时改用长连接 feishu serve-ws，见 docs/FEISHU.md 第 12 节

# 加 --teach 后，群成员可以 @ 机器人说「记住……」，直属上级在卡片上批准后写入
# 团队记忆，见 docs/FEISHU.md 第 10 节

# 6. 审计留痕
python3 -m open_ai_coworker audit tail
```

第 1–3 步和第 6 步在本机即可试用；第 4 步的发送和第 5 步需要飞书应用。

想让 AI 同事被 @ 后自动起草，须先在档案里授权模型外发并重新入职审批，再配置模型地址与密钥、绑定审批人，最后给 `serve-webhook` 加 `--auto-draft`。步骤见 [docs/MODEL-DESIGN.md](docs/MODEL-DESIGN.md#试用)。不想每条回复都批准的群，用 `handover --auto-reply-groups <群ID>` 授权它直接回答。想让它自己读群了解团队、不用人录入资料，用 `handover --auto-learn on`，见[自动了解团队](docs/MODEL-DESIGN.md#自动了解团队读所在的内部群)。要让它根据飞书文档或多维表格回答，用 `handover --add-document` 登记，见[云文档和多维表格](docs/MODEL-DESIGN.md#云文档和多维表格只读登记过的)；不是群里人人能看的，再用 `--document-askers` 限定谁能问、`--document-own-rows` 只给本人的行，答案私聊发，见[限定谁能问](docs/MODEL-DESIGN.md#限定谁能问)；要让它往里写，再用 `handover --allow-write` 单独授权，每次写入仍须批准，见[写多维表格和云文档](docs/MODEL-DESIGN.md#写多维表格和云文档每次先批准)。要让它把群里说定的事建成飞书任务并提醒，用 `handover --task-groups` 授权，见[建飞书任务并跟进](docs/MODEL-DESIGN.md#建飞书任务并跟进每个任务每条提醒都先批准)。要让它查忙闲、约会议，用 `handover --meeting-groups` 授权，见[查忙闲和约会议](docs/MODEL-DESIGN.md#查忙闲和约会议每次先批准)。要让它查审批进度、代拟审批单，或给审批人预审，用 `handover --approval` 和 `--precheck` 登记，见[飞书审批](docs/MODEL-DESIGN.md#飞书审批查进度代拟和预审)。同样的授权下，用 `schedule add` 建定时任务、给 `serve-webhook` 加 `--schedule`，就能每天到点起草晨报。语气、格式、侧重点不合适时，直属上级可以随时修改[工作要求](docs/MODEL-DESIGN.md#工作要求)。换模型前后，可用 [scripts/try_cases.py](scripts/try_cases.py) 跑 29 条虚构的典型问题，人工比较回答。

换直属上级或部门时，用 `handover --supervisor 李小明` 交接：群、授权、记忆和定时任务都保留，重新走入职审批，见 [docs/AUTH-DESIGN.md](docs/AUTH-DESIGN.md#交接换上级或部门)。

教给它的规则、做法和定时任务可以用 `export` 导出成一份 Markdown，换产品或复制给别的团队时带走；用 `import` 导入，直属上级批准后才生效，见 [docs/PORTABILITY.md](docs/PORTABILITY.md)。

想用浏览器看它答了什么、什么在等人、额度用了多少，用 `web serve` 启动只读后台，见 [docs/WEB-DESIGN.md](docs/WEB-DESIGN.md)。

飞书应用创建、权限、事件订阅与真机验收清单见 [docs/FEISHU.md](docs/FEISHU.md)。

项目网站的源文件在 `site/`，用 Cloudflare 发布的步骤见 [docs/WEBSITE.md](docs/WEBSITE.md)。

数据默认存 `./.coworker/`（`coworker.json` / `memory.json` / `drafts.json` / `audit.jsonl` / `inbox.jsonl` / `people.json` / `approvals.json` / `memory_proposals.json` / `requirements.json` / `practices.json` / `usage.jsonl` / `jobs.json` / `schedules.json` / `tasknet.json` / `learned.json` / `changes.json` / `todos.json` / `meetings.json` / `filings.json` / `prechecks.json` / `web_codes.json` / `chat_names.json` / `notices.json` / `exemptions.json` / `imports.json` / `private_chats.json` / `works.json` 及 `.lock` 锁文件；可选的 `aliases.json` 是真实别名表，见 [docs/ontology-pilot.md](docs/ontology-pilot.md#using-the-identity-registry)），可用 `--data-dir` 指定。凭据只走环境变量，绝不落盘。

跑测试与脱敏检查：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 scripts/check_public_safe.py
python3 scripts/build_kb.py --check
```

## MVP 范围与路线图

**第一期（已实现）**：单同事试点——档案+上级+两道审批、群白名单与敏感群隔离、团队记忆 v1、审计日志、**飞书真接入**（自建应用机器人，发送过草稿门、webhook 或长连接收消息落盘；基本流程已在真实飞书走通，未全面验收）。详见 [docs/PRD.md](docs/PRD.md)。

- **第二期（进行中）**：已实现模型接入（被 @ 后自动起草、定时起草、群内巡检，默认关闭；基本流程已在真实飞书走通，未全面验收）、用量记录与预警、任务网领单客户端+模拟服务端（未联调）；未实现的有其他 IM（企业微信智能机器人长连接优先，钉钉/Slack 按同一抽象层；个人微信不接入，见研究文档）、与真实任务网/AgentNet 联调和 1 个业务系统 MCP 连接器、部门成本归集、技能装配清单与档案联动（引用 Superpowers / livepowers，不自研技能格式）。
- **第三期**：多同事分工（协调员+专业智能体）、技能市场/共享（沿用 Superpowers / livepowers 技能格式）、定制工作台、会中实时互动（视全双工模型成熟度）。

## 许可证

MIT，见 [LICENSE](LICENSE)。
