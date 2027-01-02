# 与任务网/AgentNet 结合

- 需求 ID：`tasknet-agentnet`
- 当前状态：领单客户端+模拟服务端已实现，未联调

<!-- kb:manual:start -->
需求出处：docs/TASKNET-AGENTNET.md。三层分工（目录/派单验收/执行）、公网实例出站领单桥、L1/L2 与草稿门复用、数据分级。本期只有架构与能力卡片示例，未实现领单客户端；二期实现时在本页补代码与测试。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/tasknet.py` — 通用领单客户端：与任务网/AgentNet 结合的第一期实现。
  - 类 `TasknetError`
  - 类 `TasknetConfigError`
  - 类 `TaskValidationError`
  - 类 `DeploymentConfig`：`gateway_host(self)`, `allows(self, data_classification)`, `from_env(cls, env, require_gateway)`, `summary(self)`
  - 类 `Task`：`from_dict(cls, data)`, `to_dict(self)`
  - 类 `Receipt`：`to_dict(self)`
  - 类 `TaskTransport`：`register(self, card)`, `poll(self, capabilities)`, `progress(self, task_id, note, idempotency_key)`, `receipt(self, task_id, result)`, `heartbeat(self)`
  - 类 `HttpTaskTransport`：`register(self, card)`, `heartbeat(self)`, `poll(self, capabilities)`, `progress(self, task_id, note, idempotency_key)`, `receipt(self, task_id, result)`
  - 类 `OutboundPollTransport`
  - 类 `DirectTransport`
  - 类 `TaskStateStore`：`get(self, idempotency_key)`, `find_by_draft(self, draft_id)`, `put(self, idempotency_key, entry)`
  - 类 `TasknetClient`：`actor(self)`, `capability_card(self)`, `register(self)`, `heartbeat(self)`, `run_once(self)`, `submit_approved(self, draft_id, actor)`
  - 函数 `transport_from_config(config)`
  - 函数 `default_executor(task)`
- `scripts/mock_tasknet_server.py` — 模拟任务网服务端：仅供本地自测，非生产实现。
  - 类 `MockTasknetState`：`poll(self, capabilities)`, `record_receipt(self, task_id, result)`, `snapshot(self)`
  - 函数 `seed_tasks()`
  - 函数 `make_server(host, port, tasks, token)`
  - 函数 `main(argv)`
- `src/open_ai_coworker/permissions.py` — 权限判定：群白名单、敏感群与外部群隔离、写操作审批、scope 检查。
  - 类 `Decision`
  - 类 `PermissionPolicy`：`has_scope(self, scope)`, `can_read_group(self, group_id)`, `is_sensitive_group(self, group_id)`, `is_external_group(self, group_id)`, `can_use_memory_across_groups(self, source_group, target_group)`, `can_share_across_groups(self, source_group, target_group)`, `check_write(self, action, scope)`
  - 函数 `authorize_group_action(onboarding, group_id, scope)`
  - 函数 `check_external_mark(profile, draft)`
  - 函数 `may_ask(profile, document, person)`
  - 函数 `check_draft_documents(profile, draft)`
  - 函数 `check_draft_files(profile, draft)`
  - 函数 `check_draft_search(profile, draft)`
  - 函数 `check_draft_minutes(profile, draft)`
  - 函数 `check_draft_memories(profile, draft)`
  - 函数 `check_draft_content(profile, draft)`
  - 函数 `authorize_write(onboarding, group_id, url)`
  - 函数 `authorize_todo(onboarding, group_id)`
  - 函数 `authorize_meeting(onboarding, group_id)`
  - 函数 `authorize_scheduling(onboarding, group_id)`
  - 函数 `authorize_making(onboarding, group_id)`
  - 函数 `authorize_search(onboarding, group_id, host)`
  - 函数 `authorize_minutes(onboarding, group_id)`
  - 函数 `authorize_filing(onboarding, group_id, code)`
  - 函数 `authorize_precheck(onboarding, code, host, model)`
  - 函数 `authorize_draft(onboarding, draft)`
  - 函数 `authorize_auto_reply(onboarding, draft)`
  - 函数 `authorize_exemption(onboarding, group_id, kind, item)`
  - 函数 `private_chat_groups(profile)`
  - 函数 `authorize_private_chat(onboarding, person)`
  - 函数 `readable_mailboxes(onboarding, person)`
  - 函数 `authorize_mail(onboarding, person, name, host, model)`
  - 函数 `authorize_private_reply(onboarding, person, draft)`
  - 函数 `authorize_private_auto(onboarding, person, draft)`
  - 函数 `authorize_model_use(onboarding, group_id, host, model)`
  - 函数 `authorize_patrol(onboarding, group_id, host, model)`
  - 函数 `authorize_learning(onboarding, group_id, host, model)`
- `src/open_ai_coworker/drafts.py` — 回复草稿队列：人工 approve，或所在群获准直接回复，草稿才标记 sendable。
  - 类 `DraftQueue`：`add(self, content, group_id, created_by, allow_mentions, reply_to, question, run_id, schedule, external, about, practice_ids, practice_note, private_to, source_groups, documents, document_note, todo, file_note, search_note, minutes_note, answer_to, answer_person, own_columns, memory_groups, asked_at, topic_check)`, `approve(self, draft_id, actor, **identity)`, `approve_auto(self, draft_id, detail, actor)`, `reject(self, draft_id, actor, **identity)`, `withdraw(self, message_id)`, `of_schedule(self, schedule_id)`, `cancel_schedule(self, schedule_id)`, `revoke_approvals(self, actor)`, `get(self, draft_id)`, `find_reply(self, source)`, `mark_sent(self, draft_id, actor, detail, message_id, **identity)`, `sent_to(self, group_id, max_age_seconds)`, `list(self, status)`
  - 函数 `send_draft(queue, draft_id, adapter, authorize, actor, **identity)`
- `src/open_ai_coworker/audit.py` — Append-only JSONL 审计日志：每行一条事件，只追加不修改。
  - 类 `AuditLog`：`append(self, actor, action, target, detail, via, auth, actor_id, request_id, event_id)`, `tail(self, n)`, `all(self)`
  - 函数 `utc_now_iso()`

### 需求文档（生成）

- [`docs/TASKNET-AGENTNET.md`](../../docs/TASKNET-AGENTNET.md) — 与任务网 / AgentNet 结合（客户端已实现，未联调）
- [`docs/DEPLOYMENT-MODES.md`](../../docs/DEPLOYMENT-MODES.md) — 双部署模式：一套代码，公网 / 内网两种部署（第一期已实现）
- [`docs/agent-card.example.json`](../../docs/agent-card.example.json) — docs/agent-card.example.json

### 对应测试（生成）

- `tests/test_tasknet.py`：`TaskValidationTest`, `DeploymentConfigTest`, `RunOnceTest`, `MockServerEndToEndTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/TASKNET-AGENTNET.md`
- `docs/DEPLOYMENT-MODES.md`
- `docs/agent-card.example.json`
- `src/open_ai_coworker/tasknet.py`
- `scripts/mock_tasknet_server.py`
- `src/open_ai_coworker/permissions.py`
- `src/open_ai_coworker/drafts.py`
- `src/open_ai_coworker/audit.py`
- `tests/test_tasknet.py`
<!-- kb:generated:end -->
