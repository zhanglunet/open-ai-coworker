# 草稿门与飞书接入

- 需求 ID：`drafts-feishu`
- 当前状态：已实现（基本流程已在真实飞书走通，未全面验收）

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 3、6 条与 docs/FEISHU.md。AI 只起草、人工批准后 sendable、起草人不能自批，send_draft 须过授权检查、跨进程只发一次并标 sent；收消息按 message_id 去重；卡片审批在 approvals，点击人只认飞书回调的 open_id，方案见 docs/AUTH-DESIGN.md；飞书凭据只读环境变量；webhook 始终校验 verification token，配置 FEISHU_ENCRYPT_KEY 后另外验签、解密并拒绝明文（feishu_crypto，可选依赖 cryptography）。真机验收清单在 docs/FEISHU.md，未验收前不要宣称已接通生产。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/drafts.py` — 回复草稿队列：人工 approve，或所在群获准直接回复，草稿才标记 sendable。
  - 类 `DraftQueue`：`add(self, content, group_id, created_by, allow_mentions, reply_to, question, run_id, schedule, external, about, practice_ids, practice_note, private_to, source_groups, documents, document_note, todo, file_note, search_note, minutes_note, answer_to, answer_person, own_columns, memory_groups, asked_at, topic_check)`, `approve(self, draft_id, actor, **identity)`, `approve_auto(self, draft_id, detail, actor)`, `reject(self, draft_id, actor, **identity)`, `withdraw(self, message_id)`, `of_schedule(self, schedule_id)`, `cancel_schedule(self, schedule_id)`, `revoke_approvals(self, actor)`, `get(self, draft_id)`, `find_reply(self, source)`, `mark_sent(self, draft_id, actor, detail, message_id, **identity)`, `sent_to(self, group_id, max_age_seconds)`, `list(self, status)`
  - 函数 `send_draft(queue, draft_id, adapter, authorize, actor, **identity)`
- `src/open_ai_coworker/approvals.py` — 卡片审批：入职两道审批、草稿、群里提出的记忆和做法、工作要求、写资料的提议、建任务和约会议的提议，请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。
  - 类 `_Stale`
  - 类 `Ticket`
  - 类 `Outcome`：`approved(self)`
  - 类 `Approvals`：`list(self)`, `create_draft(self, draft_id, actor)`, `create_memory(self, proposal_id, actor)`, `create_practice(self, practice_id, actor)`, `create_import(self, batch_id, actor)`, `create_change(self, change_id, actor)`, `create_todo(self, todo_id, actor)`, `create_meeting(self, item_id, actor)`, `create_work(self, item_id, actor)`, `create_timer(self, timer_id, actor)`, `create_filing(self, item_id, actor)`, `create_precheck(self, record)`, `create_requirements(self, actor)`, `requested(self, kind, target)`, `supervisor(self)`, `create_onboarding(self, actor)`, `void(self, request_id)`, `handover(self, actor, **changes)`, `settle_notices(self)`, `decide(self, request_id, decision, open_id, event_id)`
- `src/open_ai_coworker/people.py` — 人员名册：把审批人的姓名绑定到飞书 open_id（方案见 docs/AUTH-DESIGN.md）。
  - 类 `PeopleStore`：`list(self)`, `find_active(self, name, open_id, person_id)`, `invite(self, name, actor)`, `bind(self, text, open_id)`, `confirm(self, person_id, check, actor)`, `disable(self, person_id, actor)`
- `src/open_ai_coworker/inbox.py` — 收件箱：白名单群消息追加落盘 inbox.jsonl，按 message_id 去重。
  - 类 `Inbox`：`append(self, message)`, `recent(self, chat_id, limit, max_age_seconds, text_only, now, wanted)`
  - 函数 `has_text(record)`
- `src/open_ai_coworker/storage.py` — 状态文件的跨进程锁、原子写与访问权限（纯标准库）。
  - 函数 `make_private_dir(path)`
  - 函数 `private_opener(path, flags)`
  - 函数 `tighten(directory, names)`
  - 函数 `file_lock(path, suffix)`
  - 函数 `write_json(path, data)`
- `src/open_ai_coworker/feishu.py` — 飞书真接入（公网开源版口径）：企业自建应用机器人。
  - 类 `CardAction`
  - 类 `ApprovalTask`
  - 类 `FeishuError`
  - 类 `FeishuConfigError`
  - 类 `FileTooLarge`
  - 类 `Attachment`
  - 类 `FeishuVerificationError`
  - 类 `FeishuAdapter`：`from_env(cls, env, transport, require_verification_token, long_connection)`, `encrypted(self)`, `tenant_access_token(self)`, `bot_open_id(self)`, `granted_scopes(self)`, `joined_chats(self)`, `chat_members(self, chat_id)`, `chat_member_tenants(self, chat_id)`, `history(self, chat_id, start, end)`, `attachments(self, message_id)`, `download(self, message_id, key, kind, limit)`, `wiki_node(self, token)`, `document_text(self, token)`, `table_fields(self, app_token, table_id, view_id)`, `table_records(self, app_token, table_id, view_id, field_names, limit)`, `all_records(self, app_token, table_id, view_id, field_names, limit)`, `table_record(self, app_token, table_id, record_id)`, `add_record(self, app_token, table_id, fields, client_token)`, `update_record(self, app_token, table_id, record_id, fields, client_token)`, `append_text(self, document_id, paragraphs, client_token)`, `create_task(self, title, description, assignee, due, client_token)`, `get_task(self, guid)`, `free_busy(self, open_ids, start, end)`, `own_calendar(self)`, `create_event(self, calendar_id, title, description, start, end, client_token, open_invite)`, `invite(self, calendar_id, event_id, open_ids)`, `get_event(self, calendar_id, event_id, attendees)`, `move_event(self, calendar_id, event_id, start, end)`, `delete_event(self, calendar_id, event_id, notify)`, `approval_definition(self, code)`, `subscribe_approval(self, code)`, `approval_instance(self, instance_code)`, `approvals_of(self, code, open_id, start, end)`, `submit_approval(self, code, open_id, widgets, uuid)`, `approval_file(self, url, limit)`, `mail_ids(self, address, limit, unread)`, `mail(self, address, message_id, form)`, `minute(self, token)`, `minute_transcript(self, token, limit)`, `send_text(self, chat_id, content, dedup_key, reply_to)`, `react(self, message_id, emoji)`, `send_private_text(self, open_id, content, dedup_key)`, `send_private_card(self, open_id, card)`, `upload(self, name, data, image)`, `send_uploaded(self, chat_id, message, dedup_key, reply_to)`, `send_private_uploaded(self, open_id, message, dedup_key)`, `decode_callback(self, raw, headers)`, `handle_event(self, payload)`, `parse_event(self, payload)`, `parse_card_action(self, payload)`, `parse_recall(self, payload)`, `parse_approval_task(self, payload)`
  - 函数 `approval_card(title, lines, request_id, approve_label, person_open_id, reject_label)`
  - 函数 `notice_card(title, lines, request_id, label)`
  - 函数 `toast_response(message)`
  - 函数 `done_response(message)`
  - 函数 `decision_response(message, lines, approved)`
  - 函数 `urllib_transport(method, url, headers, body)`
  - 函数 `urllib_upload(url, headers, fields, field, filename, data)`
  - 函数 `urllib_download(url, headers, limit)`
  - 函数 `process_webhook(payload, adapter, group_allowlist, sink, on_ignored, on_private, on_card, on_recall, on_approval)`
- `src/open_ai_coworker/feishu_crypto.py` — 飞书加密回调：签名校验与 AES-256-CBC 解密。
  - 函数 `crypto_available()`
  - 函数 `sign(timestamp, nonce, encrypt_key, raw)`
  - 函数 `verify_signature(headers, raw, encrypt_key, now)`
  - 函数 `decrypt(encrypted, encrypt_key)`
- `src/open_ai_coworker/feishu_ws.py` — 飞书长连接：主动连到飞书接收事件和卡片点击，不需要公网入口。
  - 类 `LongConnectionError`
  - 类 `_Bridge`
  - 类 `LongConnection`：`connected(self)`, `stop(self)`, `run(self)`
  - 函数 `uses_proxy()`
- `src/open_ai_coworker/cli.py` — 命令行入口。
  - 类 `Store`：`group_name(self, group_id)`, `load_onboarding(self)`, `authorize_reply(self, group_id)`, `readable_groups(self, only)`
  - 函数 `cmd_init(store, args)`
  - 函数 `cmd_onboard(store, args)`
  - 函数 `cmd_handover(store, args)`
  - 函数 `cmd_auth(store, args)`
  - 函数 `cmd_memory(store, args)`
  - 函数 `cmd_practice(store, args)`
  - 函数 `cmd_requirements(store, args)`
  - 函数 `cmd_export(store, args)`
  - 函数 `cmd_import(store, args)`
  - 函数 `cmd_draft(store, args)`
  - 函数 `cmd_model(store, args)`
  - 函数 `cmd_learned(store, args)`
  - 函数 `cmd_notice(store, args)`
  - 函数 `cmd_document(store, args)`
  - 函数 `cmd_change(store, args)`
  - 函数 `cmd_todo(store, args)`
  - 函数 `cmd_meeting(store, args)`
  - 函数 `cmd_mail(store, args)`
  - 函数 `cmd_approval(store, args)`
  - 函数 `cmd_schedule(store, args)`
  - 函数 `cmd_patrol(store, args)`
  - 函数 `cmd_tasknet(store, args)`
  - 函数 `cmd_audit(store, args)`
  - 函数 `cmd_people(store, args)`
  - 函数 `cmd_feishu(store, args)`
  - 函数 `cmd_web(store, args)`
  - 函数 `cmd_search(store, args)`
  - 函数 `cmd_minutes(store, args)`
  - 函数 `build_parser()`
  - 函数 `main(argv)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/FEISHU.md`](../../docs/FEISHU.md) — 飞书接入（第一期 MVP）

### 对应测试（生成）

- `tests/test_approvals.py`：`DecideTest`, `CreateTest`, `CardTest`, `DraftCallbackTest`, `FeishuModeTest`, `CompatibilityTest`
- `tests/test_feishu.py`：`RichTextTest`, `ConfigTest`, `TokenAndSendTest`, `EventTest`, `DraftGateTest`, `CliFeishuTest`
- `tests/test_feishu_crypto.py`：`SignatureTest`, `ConfigTest`, `DecodeTest`, `EndToEndTest`
- `tests/test_feishu_ws.py`：`LongConnectionAdapterTest`, `ServeWsTest`, `GiveUpTest`
- `tests/test_hardening.py`：`PermissionTest`, `MalformedTest`, `WebhookTest`, `LeakGuardTest`
- `tests/test_governance.py`：`SendGateTest`, `ConcurrencyTest`, `SharedInstanceTest`, `InboxTest`, `WebhookGateTest`, `MemoryIsolationTest`
- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `docs/FEISHU.md`
- `src/open_ai_coworker/drafts.py`
- `src/open_ai_coworker/approvals.py`
- `src/open_ai_coworker/people.py`
- `src/open_ai_coworker/inbox.py`
- `src/open_ai_coworker/storage.py`
- `src/open_ai_coworker/feishu.py`
- `src/open_ai_coworker/feishu_crypto.py`
- `src/open_ai_coworker/feishu_ws.py`
- `src/open_ai_coworker/cli.py`
- `tests/test_approvals.py`
- `tests/test_feishu.py`
- `tests/test_feishu_crypto.py`
- `tests/test_feishu_ws.py`
- `tests/test_hardening.py`
- `tests/test_governance.py`
- `tests/test_open_ai_coworker.py`
<!-- kb:generated:end -->
