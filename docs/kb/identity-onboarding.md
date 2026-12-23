# 档案与入职审批

- 需求 ID：`identity-onboarding`
- 当前状态：已实现

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 1 条。档案（姓名/部门/直属上级/scopes/群白名单/敏感群）与入职状态机 draft→pending_supervisor→pending_department→active；上级审批须本人；停用恢复须重新审批。people 名册把审批人绑定到飞书 open_id，入职审批尚未接入（草稿的卡片审批已接入），方案见 docs/AUTH-DESIGN.md。改这块先读 profile 与 onboarding 两个模块及对应测试类。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/profile.py` — AI 同事档案：组织身份（姓名/部门/直属上级）与权限边界声明。
  - 类 `CoworkerProfile`：`to_dict(self)`, `from_dict(cls, data)`
- `src/open_ai_coworker/onboarding.py` — 入职状态机：draft → pending_supervisor → pending_department → active，可 suspended。
  - 类 `InvalidTransition`
  - 类 `Onboarding`：`submit(self, actor)`, `approve_supervisor(self, actor)`, `approve_department(self, actor)`, `suspend(self, actor)`, `reinstate(self, actor)`, `is_active(self)`
- `src/open_ai_coworker/people.py` — 人员名册：把审批人的姓名绑定到飞书 open_id（方案见 docs/AUTH-DESIGN.md）。
  - 类 `PeopleStore`：`list(self)`, `find_active(self, name, open_id)`, `invite(self, name, actor)`, `bind(self, text, open_id)`, `confirm(self, person_id, check, actor)`, `disable(self, person_id, actor)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/AUTH-DESIGN.md`](../../docs/AUTH-DESIGN.md) — 操作人身份认证方案（第 1、2 步已实现）

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_people.py`：`PeopleTest`, `AuditIdentityTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `docs/AUTH-DESIGN.md`
- `src/open_ai_coworker/profile.py`
- `src/open_ai_coworker/onboarding.py`
- `src/open_ai_coworker/people.py`
- `tests/test_open_ai_coworker.py`
- `tests/test_people.py`
<!-- kb:generated:end -->
