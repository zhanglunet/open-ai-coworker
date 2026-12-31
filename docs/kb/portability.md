# 导出、导入积累的内容

- 需求 ID：`portability`
- 当前状态：已实现，未在真实飞书验收

<!-- kb:manual:start -->
需求出处：issue 91 与 docs/PORTABILITY.md。bundle 管 Markdown 格式的读写，exporting 决定带什么：只带现行有效的工作要求、记忆、做法、定时任务；敏感群、外部群、不在白名单的群和像密钥的内容一律不带，没有开关，提到人的默认不带，没带的逐条报原因。importing 先比对（plan，不写入），再存成待批准的批次，直属上级批准后写入；批准时重新比对，变了就作废；状态 applying 表示写到一半，再批准一次接着写，各存储按 key 去重。导入不带授权，定时任务导入后是暂停的。改格式要保证往返一致，旧格式的文件仍能读，不能读就升格式号。新增一类内容时，先想好隔离规则和人名检查。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/bundle.py` — 内容包：导出和导入共用的 Markdown 格式（说明见 docs/PORTABILITY.md，空白模板见 docs/import-template.md）。
  - 函数 `clean(text)`
  - 函数 `days_text(days)`
  - 函数 `render(items)`
  - 函数 `parse(text)`
  - 函数 `texts(item)`
  - 函数 `secret_like(text)`
- `src/open_ai_coworker/exporting.py` — 把积累的内容导出成内容包（格式见 bundle，说明见 docs/PORTABILITY.md）。
  - 类 `Export`
  - 函数 `known_names(store, profile)`
  - 函数 `mentions_person(text, names)`
  - 函数 `group_problem(profile, group)`
  - 函数 `collect(store, profile, only, groups, include_people)`
  - 函数 `left_out(store, profile)`
  - 函数 `summary(items)`
- `src/open_ai_coworker/importing.py` — 导入内容包：先和现有内容比对，列成清单，直属上级批准后才写入（格式见 bundle，说明见 docs/PORTABILITY.md）。
  - 类 `ImportChanged`
  - 类 `Imports`：`list(self, status)`, `get(self, batch_id)`, `plan(self, items, profile, groups, replace)`, `submit(self, rows, source, actor)`, `check(self, batch, profile)`, `decide(self, batch_id, approved, actor, profile, **identity)`, `cancel(self, batch_id, actor)`
  - 函数 `item_text(row)`
- `src/open_ai_coworker/approvals.py` — 卡片审批：入职两道审批、草稿、群里提出的记忆和做法、工作要求、写资料的提议、建任务和约会议的提议，请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。
  - 类 `_Stale`
  - 类 `Ticket`
  - 类 `Outcome`：`approved(self)`
  - 类 `Approvals`：`list(self)`, `create_draft(self, draft_id, actor)`, `create_memory(self, proposal_id, actor)`, `create_practice(self, practice_id, actor)`, `create_import(self, batch_id, actor)`, `create_change(self, change_id, actor)`, `create_todo(self, todo_id, actor)`, `create_meeting(self, item_id, actor)`, `create_work(self, item_id, actor)`, `create_timer(self, timer_id, actor)`, `create_filing(self, item_id, actor)`, `create_precheck(self, record)`, `create_requirements(self, actor)`, `requested(self, kind, target)`, `supervisor(self)`, `create_onboarding(self, actor)`, `void(self, request_id)`, `handover(self, actor, **changes)`, `settle_notices(self)`, `decide(self, request_id, decision, open_id, event_id)`

### 需求文档（生成）

- [`docs/PORTABILITY.md`](../../docs/PORTABILITY.md) — 导出、导入和交接：积累的内容能搬走
- [`docs/import-template.md`](../../docs/import-template.md) — AI 同事内容包（格式 1）

### 对应测试（生成）

- `tests/test_portability.py`：`FormatTest`, `ExportTest`, `CompareTest`, `ApproveTest`, `CommandTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PORTABILITY.md`
- `docs/import-template.md`
- `src/open_ai_coworker/bundle.py`
- `src/open_ai_coworker/exporting.py`
- `src/open_ai_coworker/importing.py`
- `src/open_ai_coworker/approvals.py`
- `tests/test_portability.py`
<!-- kb:generated:end -->
