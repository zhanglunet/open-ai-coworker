# 代码索引（生成）

由 `scripts/build_kb.py` 扫描生成，勿手改。改代码后跑生成器更新，CI `--check` 把关。

## src/ 模块

- `src/open_ai_coworker/__init__.py` — Open AI Coworker：开源、公网自托管的 AI 同事（组织身份/入职审批/权限/团队记忆/审计）。
- `src/open_ai_coworker/__main__.py` — 
- `src/open_ai_coworker/approvals.py` — 卡片审批：入职两道审批、草稿、群里提出的记忆和做法、工作要求、写资料的提议、建任务的提议，请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。
  - `_Stale`, `Ticket`, `Outcome`, `Approvals`
- `src/open_ai_coworker/audit.py` — Append-only JSONL 审计日志：每行一条事件，只追加不修改。
  - `AuditLog`, `utc_now_iso()`
- `src/open_ai_coworker/autodraft.py` — 自动起草：被 @ 的消息和到点的定时任务排队，后台逐条起草并送审（方案见 docs/MODEL-DESIGN.md）。
  - `JobQueue`, `AutoDrafter`, `question_for(message, bot_id)`, `is_scheduled(job)`, `is_private(job)`, `is_write(job)`, `is_todo(job)`
- `src/open_ai_coworker/changes.py` — 写多维表格和云文档的提议：群成员 @ 机器人提出，直属上级批准后才写入。
  - `ChangeStore`, `parse_request(text)`, `is_explicit(text)`, `wording_note(request, content)`
- `src/open_ai_coworker/cli.py` — 命令行入口。
  - `Store`, `cmd_init(store, args)`, `cmd_onboard(store, args)`, `cmd_handover(store, args)`, `cmd_auth(store, args)`, `cmd_memory(store, args)`, `cmd_practice(store, args)`, `cmd_requirements(store, args)`, `cmd_draft(store, args)`, `cmd_model(store, args)`, `cmd_learned(store, args)`, `cmd_document(store, args)`, `cmd_change(store, args)`, `cmd_todo(store, args)`, `cmd_schedule(store, args)`, `cmd_patrol(store, args)`, `cmd_tasknet(store, args)`, `cmd_audit(store, args)`, `cmd_people(store, args)`, `cmd_feishu(store, args)`, `build_parser()`, `main(argv)`
- `src/open_ai_coworker/coworker.py` — AI 同事状态文件 coworker.json 的读写、认证模式切换与交接。
  - `Handover`, `CoworkerStore`, `pin_approvers(profile, people)`
- `src/open_ai_coworker/document_reader.py` — 读取档案登记过的飞书云文档和多维表格，只读，每次现读，不落盘。
  - `Reading`, `Unsupported`, `Table`, `DocumentReader`, `reason(exc)`, `cell_text(value, field_type)`, `resolve(adapter, link, check)`, `visible_fields(adapter, app_token, link)`, `row_text(values, fields)`, `read_table(adapter, app_token, link, check)`, `partial(total, shown)`, `summarize(readings, unknown_links)`
- `src/open_ai_coworker/document_writer.py` — 把要写的内容核对成一份确定的改动，以及经批准后写进飞书。
  - `NothingToChange`, `Target`, `DocumentWriter`, `writable_fields(fields)`, `options(field)`, `surely_not_written(exc)`, `failure(exc)`
- `src/open_ai_coworker/documents.py` — 云文档和多维表格的登记：哪些能读、哪些能写、各供哪些群使用（方案见 docs/MODEL-DESIGN.md）。
  - `Link`, `Document`, `parse_link(url)`, `check_documents(documents)`, `for_group(documents, group_id)`, `writable(documents, group_id)`, `grant_write(documents, name, groups)`, `choose(documents, question, only_named)`
- `src/open_ai_coworker/drafting.py` — 组装上下文并调用模型，得到一段回复文字。
  - `Reply`, `format_time(timestamp)`, `sent_at(record)`, `clip(text, limit)`, `one_author_note(speaker, text)`, `pick_memories(entries)`, `split_practice(text, names)`, `recent_messages(inbox, group_id, exclude_id, bot_id)`, `generate_reply(load_onboarding, group_id, question, client, inbox, memory, usage, message_id, asked_at, scheduled, requirements, practices, bot_id, learned, documents, files, files_from)`
- `src/open_ai_coworker/drafts.py` — 回复草稿队列：人工 approve，或所在群获准直接回复，草稿才标记 sendable。
  - `DraftQueue`, `send_draft(queue, draft_id, adapter, authorize, actor, **identity)`
- `src/open_ai_coworker/feishu.py` — 飞书真接入（公网开源版口径）：企业自建应用机器人。
  - `CardAction`, `FeishuError`, `FeishuConfigError`, `FileTooLarge`, `Attachment`, `FeishuVerificationError`, `FeishuAdapter`, `approval_card(title, lines, request_id, approve_label, person_open_id)`, `toast_response(message)`, `decision_response(message, lines, approved)`, `urllib_transport(method, url, headers, body)`, `urllib_download(url, headers, limit)`, `process_webhook(payload, adapter, group_allowlist, sink, on_ignored, on_private, on_card)`
- `src/open_ai_coworker/feishu_crypto.py` — 飞书加密回调：签名校验与 AES-256-CBC 解密。
  - `crypto_available()`, `sign(timestamp, nonce, encrypt_key, raw)`, `verify_signature(headers, raw, encrypt_key, now)`, `decrypt(encrypted, encrypt_key)`
- `src/open_ai_coworker/feishu_ws.py` — 飞书长连接：主动连到飞书接收事件和卡片点击，不需要公网入口。
  - `LongConnectionError`, `_Bridge`, `LongConnection`, `uses_proxy()`
- `src/open_ai_coworker/file_reader.py` — 读取群里发的文件和图片：只在有人 @ 它提问时读，读完即弃，不落盘。
  - `FileReading`, `FileReader`, `image_type(data)`, `summarize_files(readings)`
- `src/open_ai_coworker/file_text.py` — 把群文件的内容解析成文字：纯文本、PDF、Word（.docx）、Excel（.xlsx）。
  - `Unreadable`, `_Full`, `_Output`, `_Builder`, `pdf_available()`, `parse(data)`, `extract(data, timeout)`
- `src/open_ai_coworker/im.py` — IM 通道抽象层：各平台（飞书为第一期实现）统一成同一套收发接口。
  - `InboundMessage`, `IMAdapter`, `has_mentions(content)`, `mentions_everyone(content)`, `strip_mentions(content)`, `remove_mention(text, key, replacement)`, `readable_mentions(text)`
- `src/open_ai_coworker/inbox.py` — 收件箱：白名单群消息追加落盘 inbox.jsonl，按 message_id 去重。
  - `Inbox`, `has_text(record)`
- `src/open_ai_coworker/learning.py` — 自动了解团队：读所在内部群的消息，让模型整理成几条「团队情况」，回答时使用
  - `BadOutput`, `LearnedStore`, `Learner`, `is_internal_chat(chat)`, `basis(note)`
- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - `AliasResolver`, `MemoryStore`, `validate_link_urn(urn, entity)`, `entry_urn(entry)`
- `src/open_ai_coworker/model.py` — 模型客户端：OpenAI 兼容的 chat/completions，纯标准库。
  - `ModelError`, `ModelConfigError`, `_Retryable`, `Completion`, `ModelClient`
- `src/open_ai_coworker/onboarding.py` — 入职状态机：draft → pending_supervisor → pending_department → active，可 suspended。
  - `InvalidTransition`, `Onboarding`
- `src/open_ai_coworker/patrol.py` — 群内巡检：找出没人回答的问题和到期未办的承诺，拼成一条提醒（方案见 docs/MODEL-DESIGN.md）。
  - `Finding`, `PatrolResult`, `run_patrol(load_onboarding, group_id, client, inbox, usage, answered, reminded, now, scheduled)`, `reminder(findings, now)`
- `src/open_ai_coworker/people.py` — 人员名册：把审批人的姓名绑定到飞书 open_id（方案见 docs/AUTH-DESIGN.md）。
  - `PeopleStore`
- `src/open_ai_coworker/permissions.py` — 权限判定：群白名单、敏感群与外部群隔离、写操作审批、scope 检查。
  - `Decision`, `PermissionPolicy`, `authorize_group_action(onboarding, group_id, scope)`, `check_external_mark(profile, draft)`, `check_draft_documents(profile, draft)`, `check_draft_files(profile, draft)`, `check_draft_content(profile, draft)`, `authorize_write(onboarding, group_id, url)`, `authorize_todo(onboarding, group_id)`, `authorize_draft(onboarding, draft)`, `authorize_auto_reply(onboarding, draft)`, `private_chat_groups(profile)`, `authorize_private_chat(onboarding, person)`, `authorize_private_reply(onboarding, person, draft)`, `authorize_model_use(onboarding, group_id, host, model)`, `authorize_patrol(onboarding, group_id, host, model)`, `authorize_learning(onboarding, group_id, host, model)`
- `src/open_ai_coworker/practices.py` — 可复用的做法：群成员教 AI 同事某类事情分几步写，直属上级批准后启用。
  - `PracticeChanged`, `PracticeStore`, `parse_practice(text)`
- `src/open_ai_coworker/private_chat.py` — 私聊问答：档案点名的人私聊提问，由 AI 同事直接回答（方案见 docs/MODEL-DESIGN.md）。
  - `PrivateChat`, `private_question(message)`
- `src/open_ai_coworker/profile.py` — AI 同事档案：组织身份（姓名/部门/直属上级）与权限边界声明。
  - `CoworkerProfile`
- `src/open_ai_coworker/proposals.py` — 群里提出的记忆：群成员 @ 机器人说「记住……」，直属上级批准后才写入团队记忆。
  - `MemoryProposals`, `parse_remember(text)`, `name_mentions(text, message)`
- `src/open_ai_coworker/requirements.py` — 工作要求：直属上级写给 AI 同事的做事方式（语气、格式、侧重点等），起草时按它来。
  - `RequirementStore`, `parse_command(text)`
- `src/open_ai_coworker/safe_http.py` — 禁止重定向的 HTTP 打开器，凡是携带凭据的请求都用它。
  - `_NoRedirect`, `build_opener(use_proxy)`
- `src/open_ai_coworker/schedules.py` — 定时任务：到点让模型按固定要求起草一条群消息，或做一次群内巡检（见 patrol）。
  - `ScheduleStore`, `parse_time(text)`, `parse_days(text)`, `describe(task)`, `due_times(task, after, until)`, `next_time(task, now)`, `run_id(task, due)`
- `src/open_ai_coworker/storage.py` — 状态文件的跨进程锁、原子写与访问权限（纯标准库）。
  - `make_private_dir(path)`, `private_opener(path, flags)`, `tighten(directory, names)`, `file_lock(path, suffix)`, `write_json(path, data)`
- `src/open_ai_coworker/tasking.py` — 把群里说定的事建成飞书任务，并跟进到办完（见 docs/MODEL-DESIGN.md）。
  - `Tasking`, `parse_plan(text, count)`, `surely_not_created(exc)`, `todo_line(todo)`, `reminder_text(todo, key)`, `outcome_text(todo)`
- `src/open_ai_coworker/tasknet.py` — 通用领单客户端：与任务网/AgentNet 结合的第一期实现。
  - `TasknetError`, `TasknetConfigError`, `TaskValidationError`, `DeploymentConfig`, `Task`, `Receipt`, `TaskTransport`, `HttpTaskTransport`, `OutboundPollTransport`, `DirectTransport`, `TaskStateStore`, `TasknetClient`, `transport_from_config(config)`, `default_executor(task)`
- `src/open_ai_coworker/todos.py` — 飞书任务的提议和跟进状态：群成员 @ 机器人提出，直属上级批准后才建，之后跟到办完。
  - `TodoStore`, `parse_create(text)`, `parse_command(text)`, `parse_due(text)`, `due_day(due)`, `is_past(due, now)`, `due_text(due)`, `to_feishu_due(due)`, `from_feishu_due(due)`, `reminder_times(due)`, `due_reminder(todo, now)`
- `src/open_ai_coworker/usage.py` — 模型用量与限额：usage.jsonl，每次调用记一条 start 和一条 end。
  - `QuotaExceeded`, `RateLimited`, `UsageLog`
- `src/open_ai_coworker/writing.py` — 群成员请 AI 同事写多维表格和云文档：整理成一条改动、送审、批准后写入（见 docs/MODEL-DESIGN.md）。
  - `Writing`, `parse_plan(text, ids, is_table)`, `refusal(name)`, `outcome_text(change)`

## docs/ 文档标题

- [`docs/AUTH-DESIGN.md`](../AUTH-DESIGN.md) — 操作人身份认证方案（第 1～4 步已实现）
- [`docs/DEPLOYMENT-MODES.md`](../DEPLOYMENT-MODES.md) — 双部署模式：一套代码，公网 / 内网两种部署（第一期已实现）
- [`docs/FEISHU.md`](../FEISHU.md) — 飞书接入（第一期 MVP）
- [`docs/MODEL-DESIGN.md`](../MODEL-DESIGN.md) — 模型接入方案（三步均已实现，未全面真机验收）
- [`docs/PRD.md`](../PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/SKILLS.md`](../SKILLS.md) — 技能层：引用 Superpowers 与 livepowers
- [`docs/TASKNET-AGENTNET.md`](../TASKNET-AGENTNET.md) — 与任务网 / AgentNet 结合（客户端已实现，未联调）
- [`docs/WEBSITE.md`](../WEBSITE.md) — 项目网站：用 Cloudflare 发布
- [`docs/WECHAT-RESEARCH.md`](../WECHAT-RESEARCH.md) — 微信接入研究（第二期 IM 选型）
- [`docs/ontology-pilot.md`](../ontology-pilot.md) — Ontology pilot: memory -> Person/Project

## tests/ 测试类

- `tests/test_approvals.py`：`DecideTest`, `CreateTest`, `CardTest`, `DraftCallbackTest`, `FeishuModeTest`, `CompatibilityTest`
- `tests/test_auto_reply.py`：`PolicyTest`, `WorkerTest`, `EndToEndTest`
- `tests/test_autodraft.py`：`QuestionTest`, `FeishuReplyTest`, `WorkerTest`, `EndToEndTest`
- `tests/test_build_kb.py`：`BuildKbTest`
- `tests/test_documents.py`：`RegistryTest`, `CellTest`, `ReaderTest`, `PolicyTest`, `EndToEndTest`, `CasesTest`
- `tests/test_drafting.py`：`ProfileModelTest`, `InboxRecentTest`, `TimeTest`, `UsageTest`, `ModelTryTest`
- `tests/test_external_groups.py`：`RuleTest`, `FlowTest`, `CardTest`
- `tests/test_feishu.py`：`RichTextTest`, `ConfigTest`, `TokenAndSendTest`, `EventTest`, `DraftGateTest`, `CliFeishuTest`
- `tests/test_feishu_crypto.py`：`SignatureTest`, `ConfigTest`, `DecodeTest`, `EndToEndTest`
- `tests/test_feishu_ws.py`：`LongConnectionAdapterTest`, `ServeWsTest`, `GiveUpTest`
- `tests/test_files.py`：`ProfileTest`, `ParseTest`, `ReaderTest`, `DownloadTest`, `ModelImagesTest`, `EndToEndTest`, `CasesTest`
- `tests/test_governance.py`：`SendGateTest`, `ConcurrencyTest`, `SharedInstanceTest`, `InboxTest`, `WebhookGateTest`, `MemoryIsolationTest`
- `tests/test_handover.py`：`LocalTest`, `CardTest`
- `tests/test_hardening.py`：`PermissionTest`, `MalformedTest`, `WebhookTest`, `LeakGuardTest`
- `tests/test_learning.py`：`LearnerTest`, `ScopeTest`, `FeishuReadTest`, `EndToEndTest`
- `tests/test_mentions.py`：`StripMentionsTest`, `DraftMentionTest`
- `tests/test_model.py`：`ModelClientTest`
- `tests/test_ontology_memory.py`：`OntologyMemoryTest`
- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_patrol.py`：`AuthorizationTest`, `MaterialTest`, `CheckTest`, `ReminderTest`, `TryCommandTest`
- `tests/test_patrol_cases.py`：`CaseFileTest`, `ScriptTest`
- `tests/test_people.py`：`PeopleTest`, `AuditIdentityTest`
- `tests/test_practice_cases.py`：`CaseFileTest`, `ScriptTest`
- `tests/test_practice_drafting.py`：`SplitTest`, `DraftingTest`
- `tests/test_practices.py`：`ParseTest`, `StoreTest`, `ApprovalTest`, `EndToEndTest`
- `tests/test_private_cases.py`：`ScriptTest`
- `tests/test_private_chat.py`：`PolicyTest`, `EndToEndTest`
- `tests/test_proposals.py`：`ParseTest`, `StoreTest`, `DecideTest`, `EndToEndTest`
- `tests/test_public_safe.py`：`ScanTextTest`, `ScanDirTest`
- `tests/test_requirements.py`：`ParseTest`, `LocalTest`, `CardTest`, `FeishuTest`, `DraftingTest`
- `tests/test_schedules.py`：`TimesTest`, `CollectTest`, `ScheduledWorkerTest`, `ScheduleEndToEndTest`, `ScheduledPatrolTest`
- `tests/test_site.py`：`SiteTest`
- `tests/test_tasking.py`：`ParseTest`, `DueTest`, `GrantTest`, `EndToEndTest`
- `tests/test_tasknet.py`：`TaskValidationTest`, `DeploymentConfigTest`, `RunOnceTest`, `MockServerEndToEndTest`
- `tests/test_typical_cases.py`：`CaseFileTest`, `CaseRunTest`
- `tests/test_writing.py`：`ParseTest`, `GrantTest`, `BuildTest`, `EndToEndTest`

开发日志在 `docs/devlog/`（时间线），不进本索引与 context.jsonl 需求清单。
