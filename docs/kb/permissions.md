# 权限边界

- 需求 ID：`permissions`
- 当前状态：已实现

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 2 条。群白名单、敏感群记忆隔离、写操作默认人工审批（write:auto 免审批）、未声明 scope 拒绝。收消息/起草/发送统一走 authorize_group_action（在职+scope+白名单）。L1/L2 分级与任务网的对应见 tasknet-agentnet 页。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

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
- `src/open_ai_coworker/profile.py` — AI 同事档案：组织身份（姓名/部门/直属上级）与权限边界声明。
  - 类 `CoworkerProfile`：`sensitive_model_groups(self)`, `memory_peers(self, group_id)`, `to_dict(self)`, `from_dict(cls, data)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_governance.py`：`SendGateTest`, `ConcurrencyTest`, `SharedInstanceTest`, `InboxTest`, `WebhookGateTest`, `MemoryIsolationTest`
- `tests/test_external_groups.py`：`RuleTest`, `FlowTest`, `CardTest`
- `tests/test_shared_memory.py`：`RuleTest`, `FlowTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `src/open_ai_coworker/permissions.py`
- `src/open_ai_coworker/profile.py`
- `tests/test_open_ai_coworker.py`
- `tests/test_governance.py`
- `tests/test_external_groups.py`
- `tests/test_shared_memory.py`
<!-- kb:generated:end -->
