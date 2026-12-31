# 档案与入职审批

- 需求 ID：`identity-onboarding`
- 当前状态：已实现

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 1 条。档案（姓名/部门/直属上级/scopes/群白名单/敏感群）与入职状态机 draft→pending_supervisor→pending_department→active；上级审批须本人；停用恢复须重新审批。auth_mode=feishu 时两道审批只接受本人点击飞书卡片，审批人固定为名册人员 ID；默认 local 模式身份自报。加锁顺序见 coworker 模块，方案见 docs/AUTH-DESIGN.md。改这块先读 profile 与 onboarding 两个模块及对应测试类。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/profile.py` — AI 同事档案：组织身份（姓名/部门/直属上级）与权限边界声明。
  - 类 `CoworkerProfile`：`sensitive_model_groups(self)`, `memory_peers(self, group_id)`, `to_dict(self)`, `from_dict(cls, data)`
- `src/open_ai_coworker/onboarding.py` — 入职状态机：draft → pending_supervisor → pending_department → active，可 suspended。
  - 类 `InvalidTransition`
  - 类 `Onboarding`：`submit(self, actor)`, `approve_supervisor(self, actor, **identity)`, `approve_department(self, actor, **identity)`, `reject(self, actor, **identity)`, `suspend(self, actor)`, `reinstate(self, actor)`, `is_active(self)`
- `src/open_ai_coworker/coworker.py` — AI 同事状态文件 coworker.json 的读写、认证模式切换与交接。
  - 类 `Handover`
  - 类 `CoworkerStore`：`exists(self)`, `locked(self)`, `load(self)`, `save(self, onboarding)`, `set_auth_mode(self, mode, actor, people, drafts, requirements)`, `handover(self, actor, people, drafts, supervisor, department, department_approver, draft_approvers, allow_same_approver, auto_reply_groups, auto_learn, private_chat_users, add_documents, remove_documents, write_grants, task_groups, file_groups, meeting_groups, approvals, asker_limits, own_rows, memory_circles, add_mailboxes, remove_mailboxes, exemptions, search_groups, make_groups, minutes_groups, add_topics, remove_topics, topic_keywords)`
  - 函数 `pin_approvers(profile, people)`
- `src/open_ai_coworker/people.py` — 人员名册：把审批人的姓名绑定到飞书 open_id（方案见 docs/AUTH-DESIGN.md）。
  - 类 `PeopleStore`：`list(self)`, `find_active(self, name, open_id, person_id)`, `invite(self, name, actor)`, `bind(self, text, open_id)`, `confirm(self, person_id, check, actor)`, `disable(self, person_id, actor)`
- `src/open_ai_coworker/approvals.py` — 卡片审批：入职两道审批、草稿、群里提出的记忆和做法、工作要求、写资料的提议、建任务和约会议的提议，请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。
  - 类 `_Stale`
  - 类 `Ticket`
  - 类 `Outcome`：`approved(self)`
  - 类 `Approvals`：`list(self)`, `create_draft(self, draft_id, actor)`, `create_memory(self, proposal_id, actor)`, `create_practice(self, practice_id, actor)`, `create_import(self, batch_id, actor)`, `create_change(self, change_id, actor)`, `create_todo(self, todo_id, actor)`, `create_meeting(self, item_id, actor)`, `create_work(self, item_id, actor)`, `create_timer(self, timer_id, actor)`, `create_filing(self, item_id, actor)`, `create_precheck(self, record)`, `create_requirements(self, actor)`, `requested(self, kind, target)`, `supervisor(self)`, `create_onboarding(self, actor)`, `void(self, request_id)`, `handover(self, actor, **changes)`, `settle_notices(self)`, `decide(self, request_id, decision, open_id, event_id)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/AUTH-DESIGN.md`](../../docs/AUTH-DESIGN.md) — 操作人身份认证方案（第 1～4 步已实现）

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_people.py`：`PeopleTest`, `AuditIdentityTest`
- `tests/test_approvals.py`：`DecideTest`, `CreateTest`, `CardTest`, `DraftCallbackTest`, `FeishuModeTest`, `CompatibilityTest`
- `tests/test_handover.py`：`LocalTest`, `CardTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `docs/AUTH-DESIGN.md`
- `src/open_ai_coworker/profile.py`
- `src/open_ai_coworker/onboarding.py`
- `src/open_ai_coworker/coworker.py`
- `src/open_ai_coworker/people.py`
- `src/open_ai_coworker/approvals.py`
- `tests/test_open_ai_coworker.py`
- `tests/test_people.py`
- `tests/test_approvals.py`
- `tests/test_handover.py`
<!-- kb:generated:end -->
