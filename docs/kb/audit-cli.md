# 审计与 CLI

- 需求 ID：`audit-cli`
- 当前状态：已实现

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 5、8 条。append-only JSONL 审计覆盖建档案/入职迁移/记忆/草稿入队与裁决与发送；CLI 子命令 init/onboard/memory/draft/feishu/audit，数据目录默认 ./.coworker。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/audit.py` — Append-only JSONL 审计日志：每行一条事件，只追加不修改。
  - 类 `AuditLog`：`append(self, actor, action, target, detail, via, auth, actor_id, request_id, event_id)`, `tail(self, n)`, `all(self)`
  - 函数 `utc_now_iso()`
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

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_feishu.py`：`RichTextTest`, `ConfigTest`, `TokenAndSendTest`, `EventTest`, `DraftGateTest`, `CliFeishuTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `src/open_ai_coworker/audit.py`
- `src/open_ai_coworker/cli.py`
- `tests/test_open_ai_coworker.py`
- `tests/test_feishu.py`
<!-- kb:generated:end -->
