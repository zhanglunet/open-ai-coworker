# IM 抽象与微信研究

- 需求 ID：`im-wechat`
- 当前状态：飞书已实现；微信为研究结论（不接入）

<!-- kb:manual:start -->
需求出处：docs/WECHAT-RESEARCH.md。第二期其他 IM 实现 im.IMAdapter（企微智能机器人长连接优先）；个人微信无官方 API、非官方手段违规，只研究不接入，不留空壳代码。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/im.py` — IM 通道抽象层：各平台（飞书为第一期实现）统一成同一套收发接口。
  - 类 `InboundMessage`
  - 类 `IMAdapter`：`send_text(self, chat_id, content, dedup_key, reply_to)`, `send_private_text(self, open_id, content, dedup_key)`, `parse_event(self, payload)`
  - 函数 `has_mentions(content)`
  - 函数 `mentions_everyone(content)`
  - 函数 `strip_mentions(content)`
  - 函数 `remove_mention(text, key, replacement)`
  - 函数 `readable_mentions(text)`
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

### 需求文档（生成）

- [`docs/WECHAT-RESEARCH.md`](../../docs/WECHAT-RESEARCH.md) — 微信接入研究（第二期 IM 选型）
- [`docs/FEISHU.md`](../../docs/FEISHU.md) — 飞书接入（第一期 MVP）

### 对应测试（生成）

- `tests/test_feishu.py`：`RichTextTest`, `ConfigTest`, `TokenAndSendTest`, `EventTest`, `DraftGateTest`, `CliFeishuTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/WECHAT-RESEARCH.md`
- `docs/FEISHU.md`
- `src/open_ai_coworker/im.py`
- `src/open_ai_coworker/feishu.py`
- `tests/test_feishu.py`
<!-- kb:generated:end -->
