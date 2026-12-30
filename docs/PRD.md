# PRD · Open AI Coworker 第一期（MVP）

## 背景与定位

对标字节豆包「AI 同事」：团队智能体的分水岭不是聊天能力，而是组织身份——独立档案、直属上级、入职审批、独立权限边界、团队记忆、审计留痕。开源版用机器人身份模拟编制，**公网自托管**（部署在自己的服务器上，内网为可选变体），治理透明。

## 第一期范围（单同事试点）

1. **档案与入职审批**
   - 档案字段：姓名、部门、直属上级、可协作同事、scopes（能力范围）、群白名单、敏感群、有外部人员的群。
   - 状态机：`draft → pending_supervisor → pending_department → active`；可 `suspended`；停用恢复回到 `draft` 重新审批。
   - 直属上级审批只能由档案中的直属上级本人执行；部门审批人可在档案中指定，默认不能与上级是同一人；审批被拒回到 `draft`；非法迁移抛错；每次迁移写审计。
   - 交接：一条命令换直属上级、部门或审批人，群、授权、记忆与定时任务保留；旧批准作废，重新走两道入职审批（docs/AUTH-DESIGN.md「交接」；在真实租户只试过改授权，换上级和部门未验收）。
   - 工作要求：直属上级规定的做事方式（语气、格式、侧重点），可随时整份替换，不用重新入职审批；不改变权限边界，不用于外部群（docs/MODEL-DESIGN.md「工作要求」；未经真实租户验收）。
2. **权限边界**
   - 群白名单：不在白名单的群不可读，也不可起草/发送。
   - 统一闸门：收消息、起草、发送都按当前档案检查在职状态、scope 与群白名单；停用后立即失效。
   - 敏感群隔离：群里沉淀的记忆默认只在来源群使用，敏感群和普通群都一样，因为提问人不一定在来源群里；普通内部群可以由档案指定哪几个互通（`memory_circles`，随入职审批批准，敏感群和外部群不能加入，默认不互通，见 docs/MODEL-DESIGN.md「指定的群互通记忆」；未经真实模型与飞书租户验收）。记忆以 `source_group` 标注来源群，未标注视为内部通用，各内部群都能用。普通群教的、上级批准过的做法仍可在其他普通群使用，敏感群的不行。
   - 外部群：有外部人员的群须人工标出（`external_groups`），起草时只使用来源就是该群的记忆，未标注来源群的通用记忆也不用；草稿卡片提醒审批人；标记之前生成的草稿不能再批准或发送（docs/FEISHU.md 第 3 节；在真实租户用内部群模拟验过隔离和卡片提醒，真正有外部人员的群未验收）。
   - 写操作默认需要人工审批；档案 scopes 含 `write:auto` 才免审批（策略已定义，本期飞书发送不启用，一律走草稿门）；例外是写死的固定文字（自动了解团队进新群时的说明、回在提问下面的「正在等批准」「没能答上来」等，见 docs/MODEL-DESIGN.md「让提问人知道它在处理」），以及按群授权的直接回复、按人授权的私聊提问（`auto_reply_groups`），随入职审批批准一次，只用于回答 @ 它的提问，涉及档案登记的话题（`confirm_topics`）时先经写明的确认人批准，靠模型判断、会漏，不是权限隔离（docs/MODEL-DESIGN.md「直接回复」「要先确认的话题」；默认关闭，直接回复的基本流程已在真实飞书走通，私聊提问在真实飞书问过几次，未全面验收）；未声明的 scope 直接拒绝。写多维表格和云文档不受 `write:auto` 影响，每次都由直属上级在卡片上批准（docs/MODEL-DESIGN.md「写多维表格和云文档」；默认关闭，基本流程已在真实飞书走通，未全面验收）。建飞书任务和任务提醒也一样，逐条批准（docs/MODEL-DESIGN.md「建飞书任务并跟进」；默认关闭，未经真实模型与飞书租户验收）。约会议、改期、取消也一样（docs/MODEL-DESIGN.md「查忙闲和约会议」；默认关闭，未经真实模型与飞书租户验收）。以上几种和定时消息，可以按群、按种类随入职审批批准一次，之后符合条件的不再逐条批准（docs/MODEL-DESIGN.md「指定的群免逐条审批」；默认关闭，还没有在真实飞书免审办过事）。代拟的飞书审批单由申请人本人确认，不是直属上级批准；审批预审的意见由 AI 直接私聊给审批人，它不能同意或拒绝（docs/MODEL-DESIGN.md「飞书审批」；默认关闭，未经真实模型与飞书租户验收）。
3. **只读 + 起草回复，人工确认**
   - AI 只生成回复草稿入队（pending）；人工 approve 后标记 `sendable`，reject 后关闭；起草人与 AI 同事自己不能批准；已裁决草稿不可再次裁决。
   - 发送过草稿门 `send_draft`：只发 sendable，发完标记 `sent` 并写审计；pending/rejected/已 sent 拒绝，防重复发。
4. **团队记忆 v1**
   - 条目：kind（rule/skill/fact）、content、source（谁纠正/来源）、source_group（来源群）、created_at、version。
   - 纠正时新增新版本，旧条目标记 `superseded` 并保留（可追溯、可回滚）；已 superseded 的条目不能再次被替代。
   - 支持按 kind 查询，默认只看 active。
   - 群成员可在群里 @ 机器人说「记住……」提出，直属上级在飞书卡片上批准后才写入，来源群为提出时所在的群（docs/FEISHU.md 第 10 节；默认关闭，基本流程已在真实飞书走通，未全面验收）。
   - 群成员还可以教一套做法（名称、什么时候用、步骤），同样由直属上级批准，单独保存并保留旧版本；起草时由模型选用或按名称点名（docs/FEISHU.md 第 10 节、docs/MODEL-DESIGN.md；默认关闭，基本流程已在真实飞书走通，未全面验收）。
   - 可关联人员与项目的稳定编号，并按编号查询（docs/ontology-pilot.md）；起草时尚未使用这些关联。
5. **审计日志**
   - Append-only JSONL：timestamp / actor / action / target / detail，以及 via / auth（操作人身份是否认证）。
   - 覆盖建档案、交接、入职迁移、记忆写入与群内记忆和做法的提出和裁决、做法的停用、工作要求的修改、草稿入队与裁决。
6. **飞书真接入**（企业自建应用机器人，见 docs/FEISHU.md）
   - IM 抽象层 `im.IMAdapter`（`send_text` / `parse_event` → `InboundMessage`），飞书为第一期实现；第二期其他 IM（企微长连接优先）实现同一接口，个人微信只研究不接入（docs/WECHAT-RESEARCH.md）。
   - 凭据只读环境变量 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_VERIFICATION_TOKEN` / `FEISHU_ENCRYPT_KEY`，不落盘不进日志；tenant_access_token 缓存+提前刷新；HTTP 层可注入以便 mock 单测。
   - 事件订阅 webhook：`url_verification` challenge、verification token 校验（未配置拒绝事件）、`im.message.receive_v1` 解析、白名单外群忽略。加密模式（Encrypt Key/AES）可选，配置 `FEISHU_ENCRYPT_KEY` 后验签、解密并拒绝明文。
   - 代码已实现、mock 单测覆盖；长连接的基本流程已在一个真实租户走通，**webhook、加密回调和多数异常情况未验收**（验收清单和结果在 docs/FEISHU.md）。
7. **与任务网/AgentNet 结合**：通用领单客户端与模拟服务端已实现（docs/TASKNET-AGENTNET.md、docs/DEPLOYMENT-MODES.md），**未与真实任务网/AgentNet 联调**。
8. **CLI**：`init`、`onboard submit/approve-supervisor/approve-department/request-approval/suspend/reinstate`、`auth set/status`、`model try/usage/jobs`、`schedule add/list/try/pause/resume/remove`、`patrol try`、`memory add/list/proposals/request-approval`、`draft add/list/approve/reject`、`feishu send-draft/request-approval/serve-webhook/serve-ws`、`people invite/list/confirm/disable`、`audit tail`；数据目录默认 `./.coworker`，`--data-dir` 可指定。
9. **知识库与开发日志**：docs/kb/ 按需求建页（方法参考 req-code-kb，公开仓 MIT，只链接引用），build_kb.py 生成、CI --check 防过期；开发流程为改前查需求页最小上下文、改后跑生成器随 PR 提交。docs/devlog/ 每天一篇、按可公开发布口径写，随当日 PR 提交。
10. **脱敏**：开源仓不出现公司名、真实人名、私有仓库链接；示例一律虚构名；`scripts/check_public_safe.py` 拦截内部文档链接/内网 IP/疑似密钥/外部仓库链接，CI 同跑。

技术约束：纯 Python 3.11+ 标准库，零第三方依赖（例外：启用飞书加密回调须安装可选依赖 `cryptography`，用飞书长连接须安装官方 SDK `lark-oapi`）；状态存 JSON/JSONL 文件，跨进程文件锁防并发写丢失与重复发送。

已知限制：默认的 `local` 模式下，操作人身份（`--by` / `--actor`）由调用方自报，未做认证，禁止自批只防误操作，不防冒名。`feishu` 模式下审批只接受本人点击飞书卡片。两种模式下，能登录服务器改数据文件的人都须可信。认证方案见 [AUTH-DESIGN.md](AUTH-DESIGN.md)（已实现，含可选的加密回调；卡片审批的基本流程已在真实租户走通，加密回调未经真实租户验收）。

## 非目标（第一期不做）

- 钉钉/企微/Slack 真接入（第二期；个人微信不接入）。
- 模型调用与 Agent 运行时（长程任务、主动工作、沙箱；其中定时起草后来已实现，默认关闭，基本流程已在真实飞书走通，未全面验收）；模型接入方案见 [MODEL-DESIGN.md](MODEL-DESIGN.md)，
  代码已实现、默认关闭，自动起草的基本流程已在真实飞书走通，未全面验收。
- 多同事分工、技能市场、定制工作台、会中实时互动（技能层引用 Superpowers / livepowers 两个公开技能包，见 docs/SKILLS.md；本期只引用不装配工具）。
- 用量计费与部门成本归集。
- Web UI（CLI 先行；后来实现了只读后台，见 [WEB-DESIGN.md](WEB-DESIGN.md)，网页上不能批准和授权）。

## 验收标准

1. CLI 冒烟全流程可跑：init → submit → 两道审批 → active → memory add/list → draft add → approve → audit tail，输出可核对。
2. unittest 全绿，覆盖：状态机合法/非法迁移、上级审批身份校验、停用与重新审批、群白名单、敏感群隔离、写审批默认与 `write:auto`、未声明 scope 拒绝、记忆 supersede 保留旧条目、草稿审批流与防重复裁决、审计追加与 tail、飞书 token 缓存/刷新与发送形状（mock）、challenge 与 token 校验、事件解析、白名单忽略、草稿门（pending 不发/sendable 发并标 sent/防重复发）、脱敏检查拦截与放行。
3. 非法操作有明确报错且不改变状态（如 draft 直接部门审批、上级审批人不对、敏感群不在白名单）。
4. 文档如实标注未验收/未接通项（飞书只在内部群走通基本流程、微信为研究结论、任务网领单未与真实实例联调），不宣称已接通。

## 路线图（第二/三期）

- **第二期**：模型接入（被 @ 后自动起草，优先）、其他 IM（企业微信智能机器人长连接优先，钉钉/Slack 按同一抽象层；个人微信不接入）、任务网领单客户端（出站轮询+回执，已实现、未联调）+ 1 个业务系统 MCP 连接器、例行主动工作（定时起草与群内巡检已实现、基本流程已在真实飞书走通；建飞书任务并催办、查忙闲和约会议、查审批和预审、查邮件和拟回信已实现，未经真实租户验收）、用量计量与预警（已实现）、技能装配清单与档案 scopes 联动（引用 [Superpowers](https://github.com/obra/superpowers) / [livepowers](https://github.com/zhanglunet/livepowers)，MIT，不自研重复轮子）。
- **第三期**：多同事分工、技能市场/共享（沿用上述技能格式）、定制工作台、会中实时互动。
