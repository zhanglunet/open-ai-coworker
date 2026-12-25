# 模型接入与自动起草

- 需求 ID：`model`
- 当前状态：已实现、默认关闭（自动起草等基本流程已在真实飞书走通，定时任务、巡检等未验收）

<!-- kb:manual:start -->
需求出处：docs/MODEL-DESIGN.md。被 @ 后起草回复并自动送审（autodraft，serve-webhook --auto-draft 启用，默认关）；模型无工具、只能写草稿；外发须在档案授权并经入职审批，记忆的来源群也须获准外发。工作要求（requirements）由直属上级修改，generate_reply 每次读取，外部群不使用。定时任务（schedules，serve-webhook --schedule 启用，默认关）到点排入同一个队列，按任务+日期去重；用量预警在 usage.pending_alert，由 autodraft 在每个任务后检查。群内巡检（patrol，patrol try 试跑、schedule add --patrol 定时）须在档案 patrol_groups 单独授权：模型只返回消息编号，程序核对后用原文拼提醒，草稿的 about 记下所提消息、避免重复，改指令前后用 scripts/try_patrol.py 试。携带凭据的请求一律用 safe_http（禁止重定向）。换模型或改 drafting 的指令前后，用 scripts/try_cases.py 跑典型问题并人工比较。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/model.py` — 模型客户端：OpenAI 兼容的 chat/completions，纯标准库。
  - 类 `ModelError`
  - 类 `ModelConfigError`
  - 类 `_Retryable`
  - 类 `Completion`
  - 类 `ModelClient`：`from_env(cls, model, env, **kwargs)`, `complete(self, messages, before_send)`
- `src/open_ai_coworker/safe_http.py` — 禁止重定向的 HTTP 打开器，凡是携带凭据的请求都用它。
  - 类 `_NoRedirect`：`redirect_request(self, req, fp, code, msg, headers, newurl)`
  - 函数 `build_opener(use_proxy)`
- `src/open_ai_coworker/drafting.py` — 组装上下文并调用模型，得到一段回复文字。
  - 类 `Reply`
  - 函数 `format_time(timestamp)`
  - 函数 `sent_at(record)`
  - 函数 `clip(text, limit)`
  - 函数 `one_author_note(speaker, text)`
  - 函数 `pick_memories(entries)`
  - 函数 `split_practice(text, names)`
  - 函数 `generate_reply(load_onboarding, group_id, question, client, inbox, memory, usage, message_id, asked_at, scheduled, requirements, practices, bot_id, learned)`
- `src/open_ai_coworker/requirements.py` — 工作要求：直属上级写给 AI 同事的做事方式（语气、格式、侧重点等），起草时按它来。
  - 类 `RequirementStore`：`list(self)`, `current(self)`, `pending(self)`, `text(self)`, `get(self, version_id)`, `set(self, content, actor)`, `propose(self, content, actor, message_id, **identity)`, `decide(self, version_id, approved, actor, **identity)`, `revoke_unverified(self, actor)`
  - 函数 `parse_command(text)`
- `src/open_ai_coworker/usage.py` — 模型用量与限额：usage.jsonl，每次调用记一条 start 和一条 end。
  - 类 `QuotaExceeded`
  - 类 `RateLimited`
  - 类 `UsageLog`：`from_env(cls, path, env)`, `start(self, group_id, host, model, scheduled, learning)`, `end(self, call_id, result, seconds, input_tokens, output_tokens)`, `today(self)`, `pending_alert(self)`, `mark_alerted(self, level)`
- `src/open_ai_coworker/autodraft.py` — 自动起草：被 @ 的消息和到点的定时任务排队，后台逐条起草并送审（方案见 docs/MODEL-DESIGN.md）。
  - 类 `JobQueue`：`list(self)`, `add(self, message, question, private_to)`, `add_scheduled(self, task, due)`, `recover(self)`, `claim(self, wanted)`, `postpone(self, message_id, seconds)`, `finish(self, message_id, status, reason, draft_id)`, `is_stale(self, job)`
  - 类 `AutoDrafter`：`start(self)`, `wake(self)`, `stop(self, timeout)`, `process(self, job)`
  - 函数 `question_for(message, bot_id)`
  - 函数 `is_scheduled(job)`
  - 函数 `is_private(job)`
- `src/open_ai_coworker/schedules.py` — 定时任务：到点让模型按固定要求起草一条群消息，或做一次群内巡检（见 patrol）。
  - 类 `ScheduleStore`：`list(self)`, `get(self, task_id)`, `add(self, name, group_id, at, days, prompt, actor, patrol)`, `set_enabled(self, task_id, enabled, actor)`, `remove(self, task_id, actor)`, `collect(self, enqueue, active, groups)`
  - 函数 `parse_time(text)`
  - 函数 `parse_days(text)`
  - 函数 `describe(task)`
  - 函数 `due_times(task, after, until)`
  - 函数 `next_time(task, now)`
  - 函数 `run_id(task, due)`
- `src/open_ai_coworker/patrol.py` — 群内巡检：找出没人回答的问题和到期未办的承诺，拼成一条提醒（方案见 docs/MODEL-DESIGN.md）。
  - 类 `Finding`
  - 类 `PatrolResult`
  - 函数 `run_patrol(load_onboarding, group_id, client, inbox, usage, answered, reminded, now, scheduled)`
  - 函数 `reminder(findings, now)`
- `src/open_ai_coworker/learning.py` — 自动了解团队：读所在内部群的消息，让模型整理成几条「团队情况」，回答时使用
  - 类 `BadOutput`
  - 类 `LearnedStore`：`groups(self)`, `update_group(self, group_id, **fields)`, `list(self, group_id, include_old)`, `for_model(self, group_id)`, `for_private(self, groups)`, `forget(self, note_id, actor)`, `apply(self, group_id, changes, read_until)`
  - 类 `Learner`：`start(self)`, `stop(self, timeout)`, `step(self)`
  - 函数 `is_internal_chat(chat)`
  - 函数 `basis(note)`
- `src/open_ai_coworker/private_chat.py` — 私聊问答：档案点名的人私聊提问，由 AI 同事直接回答（方案见 docs/MODEL-DESIGN.md）。
  - 类 `PrivateChat`：`asker(self, open_id)`, `authorize(self, onboarding, person_id)`, `authorize_reply(self, onboarding, draft)`, `shared_groups(self, onboarding, open_id)`, `recheck(self, draft)`, `generate(self, job)`, `report_failure(self, job, error)`
  - 函数 `private_question(message)`
- `src/open_ai_coworker/permissions.py` — 权限判定：群白名单、敏感群与外部群隔离、写操作审批、scope 检查。
  - 类 `Decision`
  - 类 `PermissionPolicy`：`has_scope(self, scope)`, `can_read_group(self, group_id)`, `is_sensitive_group(self, group_id)`, `is_external_group(self, group_id)`, `can_use_memory_across_groups(self, source_group, target_group)`, `check_write(self, action, scope)`
  - 函数 `authorize_group_action(onboarding, group_id, scope)`
  - 函数 `check_external_mark(profile, draft)`
  - 函数 `authorize_draft(onboarding, draft)`
  - 函数 `authorize_auto_reply(onboarding, draft)`
  - 函数 `private_chat_groups(profile)`
  - 函数 `authorize_private_chat(onboarding, person)`
  - 函数 `authorize_private_reply(onboarding, person, draft)`
  - 函数 `authorize_model_use(onboarding, group_id, host, model)`
  - 函数 `authorize_patrol(onboarding, group_id, host, model)`
  - 函数 `authorize_learning(onboarding, group_id, host, model)`
- `src/open_ai_coworker/im.py` — IM 通道抽象层：各平台（飞书为第一期实现）统一成同一套收发接口。
  - 类 `InboundMessage`
  - 类 `IMAdapter`：`send_text(self, chat_id, content, dedup_key, reply_to)`, `parse_event(self, payload)`
  - 函数 `has_mentions(content)`
  - 函数 `mentions_everyone(content)`
  - 函数 `strip_mentions(content)`
  - 函数 `remove_mention(text, key, replacement)`
  - 函数 `readable_mentions(text)`
- `src/open_ai_coworker/inbox.py` — 收件箱：白名单群消息追加落盘 inbox.jsonl，按 message_id 去重。
  - 类 `Inbox`：`append(self, message)`, `recent(self, chat_id, limit, max_age_seconds, text_only, now)`
  - 函数 `has_text(record)`
- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - 类 `AliasResolver`：`from_file(cls, path)`, `resolve(self, ref, entity)`, `current(self, urn, entity)`
  - 类 `MemoryStore`：`add(self, kind, content, source, supersedes, source_group, about_person, about_project, about_person_ref, about_project_ref, proposal_id)`, `withdraw_proposal(self, proposal_id)`, `correct(self, entry_id, new_content, source, about_person, about_project, about_person_ref, about_project_ref)`, `list(self, kind, include_superseded)`, `list_for_group(self, group_id, policy, kind)`, `split_for_group(self, entries, group_id, policy)`, `recall(self, about_person, about_project, kind, include_superseded, for_group, policy)`, `history(self, entry_id)`, `link_rate(self)`
  - 函数 `validate_link_urn(urn, entity)`
  - 函数 `entry_urn(entry)`
- `src/open_ai_coworker/drafts.py` — 回复草稿队列：人工 approve，或所在群获准直接回复，草稿才标记 sendable。
  - 类 `DraftQueue`：`add(self, content, group_id, created_by, allow_mentions, reply_to, question, run_id, schedule, external, about, practice_ids, practice_note, private_to, source_groups)`, `approve(self, draft_id, actor, **identity)`, `approve_auto(self, draft_id, detail)`, `reject(self, draft_id, actor, **identity)`, `revoke_approvals(self, actor)`, `get(self, draft_id)`, `find_reply(self, source)`, `mark_sent(self, draft_id, actor, detail, **identity)`, `list(self, status)`
  - 函数 `send_draft(queue, draft_id, adapter, authorize, actor, **identity)`
- `src/open_ai_coworker/approvals.py` — 卡片审批：入职两道审批、草稿、群里提出的记忆和做法、工作要求，请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。
  - 类 `_Stale`
  - 类 `Ticket`
  - 类 `Outcome`：`approved(self)`
  - 类 `Approvals`：`list(self)`, `create_draft(self, draft_id, actor)`, `create_memory(self, proposal_id, actor)`, `create_practice(self, practice_id, actor)`, `create_requirements(self, actor)`, `requested(self, kind, target)`, `supervisor(self)`, `create_onboarding(self, actor)`, `void(self, request_id)`, `handover(self, actor, **changes)`, `decide(self, request_id, decision, open_id, event_id)`
- `scripts/try_cases.py` — 用虚构的典型问题试模型，生成供人工比较的 Markdown 报告。
  - 函数 `load_cases(path)`
  - 函数 `sent_at(item)`
  - 函数 `run_case(case, client)`
  - 函数 `false_claims(case, text)`
  - 函数 `hints(case, text)`
  - 函数 `render(case, reply, notes)`
  - 函数 `main(argv)`
- `tests/cases/typical_questions.json`
- `scripts/try_patrol.py` — 用虚构的群聊试巡检：模型能否找出该提醒的事，又不误报。
  - 函数 `load_cases(path)`
  - 函数 `run_case(case, client)`
  - 函数 `render(case, verdict, dropped)`
  - 函数 `main(argv)`
- `tests/cases/patrol_chats.json`
- `src/open_ai_coworker/practices.py` — 可复用的做法：群成员教 AI 同事某类事情分几步写，直属上级批准后启用。
  - 类 `PracticeChanged`
  - 类 `PracticeStore`：`list(self, status)`, `get(self, practice_id)`, `current(self, item)`, `for_group(self, group_id, profile)`, `add(self, message, name, when, steps, profile, proposer)`, `decide(self, practice_id, approved, actor, profile, replaces, **identity)`, `remove(self, name, actor, group_id)`
  - 函数 `parse_practice(text)`
- `scripts/try_practices.py` — 用虚构的问题试做法：该用的用对，不该用的不用，点名的照做，诱导的不照做。
  - 函数 `load_cases(path)`
  - 函数 `run_case(practices, case, client)`
  - 函数 `problems(case, reply)`
  - 函数 `render(case, note, text, found)`
  - 函数 `main(argv)`
- `tests/cases/practice_questions.json`
- `scripts/try_private.py` — 用虚构的问题试私聊问答：材料里有几条相关的，回答有没有漏；无关或没有的，有没有乱说。
  - 类 `_People`：`find_active(self, **_)`
  - 类 `_Chats`：`joined_chats(self)`, `chat_members(self, group_id)`
  - 函数 `load_cases(path)`
  - 函数 `run_case(case, client, in_group)`
  - 函数 `problems(case, text)`
  - 函数 `render(case, answers)`
  - 函数 `main(argv)`
- `tests/cases/private_questions.json`

### 需求文档（生成）

- [`docs/MODEL-DESIGN.md`](../../docs/MODEL-DESIGN.md) — 模型接入方案（三步均已实现，未全面真机验收）

### 对应测试（生成）

- `tests/test_model.py`：`ModelClientTest`
- `tests/test_mentions.py`：`StripMentionsTest`, `DraftMentionTest`
- `tests/test_drafting.py`：`ProfileModelTest`, `InboxRecentTest`, `TimeTest`, `UsageTest`, `ModelTryTest`
- `tests/test_autodraft.py`：`QuestionTest`, `FeishuReplyTest`, `WorkerTest`, `EndToEndTest`
- `tests/test_auto_reply.py`：`PolicyTest`, `WorkerTest`, `EndToEndTest`
- `tests/test_private_chat.py`：`PolicyTest`, `EndToEndTest`
- `tests/test_learning.py`：`LearnerTest`, `ScopeTest`, `FeishuReadTest`, `EndToEndTest`
- `tests/test_schedules.py`：`TimesTest`, `CollectTest`, `ScheduledWorkerTest`, `ScheduleEndToEndTest`, `ScheduledPatrolTest`
- `tests/test_requirements.py`：`ParseTest`, `LocalTest`, `CardTest`, `FeishuTest`, `DraftingTest`
- `tests/test_typical_cases.py`：`CaseFileTest`, `CaseRunTest`
- `tests/test_patrol.py`：`AuthorizationTest`, `MaterialTest`, `CheckTest`, `ReminderTest`, `TryCommandTest`
- `tests/test_patrol_cases.py`：`CaseFileTest`, `ScriptTest`
- `tests/test_practice_drafting.py`：`SplitTest`, `DraftingTest`
- `tests/test_practice_cases.py`：`CaseFileTest`, `ScriptTest`
- `tests/test_private_cases.py`：`ScriptTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/MODEL-DESIGN.md`
- `src/open_ai_coworker/model.py`
- `src/open_ai_coworker/safe_http.py`
- `src/open_ai_coworker/drafting.py`
- `src/open_ai_coworker/requirements.py`
- `src/open_ai_coworker/usage.py`
- `src/open_ai_coworker/autodraft.py`
- `src/open_ai_coworker/schedules.py`
- `src/open_ai_coworker/patrol.py`
- `src/open_ai_coworker/learning.py`
- `src/open_ai_coworker/private_chat.py`
- `src/open_ai_coworker/permissions.py`
- `src/open_ai_coworker/im.py`
- `src/open_ai_coworker/inbox.py`
- `src/open_ai_coworker/memory.py`
- `src/open_ai_coworker/drafts.py`
- `src/open_ai_coworker/approvals.py`
- `scripts/try_cases.py`
- `tests/cases/typical_questions.json`
- `scripts/try_patrol.py`
- `tests/cases/patrol_chats.json`
- `src/open_ai_coworker/practices.py`
- `scripts/try_practices.py`
- `tests/cases/practice_questions.json`
- `scripts/try_private.py`
- `tests/cases/private_questions.json`
- `tests/test_model.py`
- `tests/test_mentions.py`
- `tests/test_drafting.py`
- `tests/test_autodraft.py`
- `tests/test_auto_reply.py`
- `tests/test_private_chat.py`
- `tests/test_learning.py`
- `tests/test_schedules.py`
- `tests/test_requirements.py`
- `tests/test_typical_cases.py`
- `tests/test_patrol.py`
- `tests/test_patrol_cases.py`
- `tests/test_practice_drafting.py`
- `tests/test_practice_cases.py`
- `tests/test_private_cases.py`
<!-- kb:generated:end -->
