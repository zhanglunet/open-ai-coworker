# 团队记忆

- 需求 ID：`memory`
- 当前状态：已实现（v1）

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 4 条。rule/skill/fact 三类，纠正 supersede 不删旧。source_group 标注来源群；给某群起草时用 list_for_group 取记忆，不要直接用 list。skill 类条目是技能沉淀入口，流程见 docs/SKILLS.md。本体关联 about_person/about_project 存稳定编号（urn:onto:...），写入时原文引用经别名表解析、解析不了保留原文标记未解析；真实别名表由身份注册表导出到数据目录的 aliases.json，合并过的旧编号查询时视同新编号；recall 按人/项目查、敏感群只报数量，history 看纠正链，link_rate 报关联率分母，见 docs/ontology-pilot.md。群里说「记住……」先存为提议（proposals），直属上级在卡片上批准后才写入（serve-webhook --teach 启用，默认关），见 docs/FEISHU.md 第 10 节。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - 类 `AliasResolver`：`from_file(cls, path)`, `resolve(self, ref, entity)`, `names(self, entity)`, `current(self, urn, entity)`
  - 类 `MemoryStore`：`add(self, kind, content, source, supersedes, source_group, about_person, about_project, about_person_ref, about_project_ref, proposal_id)`, `withdraw_proposal(self, proposal_id)`, `withdraw(self, entry_id)`, `correct(self, entry_id, new_content, source, about_person, about_project, about_person_ref, about_project_ref)`, `list(self, kind, include_superseded)`, `list_for_group(self, group_id, policy, kind)`, `split_for_group(self, entries, group_id, policy)`, `recall(self, about_person, about_project, kind, include_superseded, for_group, policy)`, `person_names(self)`, `history(self, entry_id)`, `link_rate(self)`
  - 函数 `validate_link_urn(urn, entity)`
  - 函数 `entry_urn(entry)`
- `src/open_ai_coworker/proposals.py` — 群里提出的记忆：群成员 @ 机器人说「记住……」，直属上级批准后才写入团队记忆。
  - 类 `MemoryProposals`：`list(self, status)`, `get(self, proposal_id)`, `add(self, message, kind, content, proposer)`, `decide(self, proposal_id, approved, actor, **identity)`
  - 函数 `parse_remember(text)`
  - 函数 `name_mentions(text, message)`
- `src/open_ai_coworker/practices.py` — 可复用的做法：群成员教 AI 同事某类事情分几步写，直属上级批准后启用。
  - 类 `PracticeChanged`
  - 类 `PracticeStore`：`list(self, status)`, `get(self, practice_id)`, `current(self, item)`, `for_group(self, group_id, profile)`, `add(self, message, name, when, steps, profile, proposer)`, `decide(self, practice_id, approved, actor, profile, replaces, **identity)`, `preview(cls, items, content, profile)`, `adopt(self, key, content, actor, profile)`, `remove(self, name, actor, group_id)`
  - 函数 `parse_practice(text)`
  - 函数 `check_practice(name, when, steps)`
- `src/open_ai_coworker/approvals.py` — 卡片审批：入职两道审批、草稿、群里提出的记忆和做法、工作要求、写资料的提议、建任务和约会议的提议，请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。
  - 类 `_Stale`
  - 类 `Ticket`
  - 类 `Outcome`：`approved(self)`
  - 类 `Approvals`：`list(self)`, `create_draft(self, draft_id, actor)`, `create_memory(self, proposal_id, actor)`, `create_practice(self, practice_id, actor)`, `create_import(self, batch_id, actor)`, `create_change(self, change_id, actor)`, `create_todo(self, todo_id, actor)`, `create_meeting(self, item_id, actor)`, `create_work(self, item_id, actor)`, `create_timer(self, timer_id, actor)`, `create_filing(self, item_id, actor)`, `create_precheck(self, record)`, `create_requirements(self, actor)`, `requested(self, kind, target)`, `supervisor(self)`, `create_onboarding(self, actor)`, `void(self, request_id)`, `handover(self, actor, **changes)`, `settle_notices(self)`, `decide(self, request_id, decision, open_id, event_id)`
- `src/open_ai_coworker/storage.py` — 状态文件的跨进程锁、原子写与访问权限（纯标准库）。
  - 函数 `make_private_dir(path)`
  - 函数 `private_opener(path, flags)`
  - 函数 `tighten(directory, names)`
  - 函数 `file_lock(path, suffix)`
  - 函数 `write_json(path, data)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/SKILLS.md`](../../docs/SKILLS.md) — 技能层：引用 Superpowers 与 livepowers
- [`docs/ontology-pilot.md`](../../docs/ontology-pilot.md) — Ontology pilot: memory -> Person/Project
- [`docs/FEISHU.md`](../../docs/FEISHU.md) — 飞书接入（第一期 MVP）

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_governance.py`：`SendGateTest`, `ConcurrencyTest`, `SharedInstanceTest`, `InboxTest`, `WebhookGateTest`, `MemoryIsolationTest`
- `tests/test_ontology_memory.py`：`OntologyMemoryTest`
- `tests/test_proposals.py`：`ParseTest`, `StoreTest`, `DecideTest`, `EndToEndTest`
- `tests/test_practices.py`：`ParseTest`, `StoreTest`, `ApprovalTest`, `EndToEndTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `docs/SKILLS.md`
- `docs/ontology-pilot.md`
- `docs/FEISHU.md`
- `src/open_ai_coworker/memory.py`
- `src/open_ai_coworker/proposals.py`
- `src/open_ai_coworker/practices.py`
- `src/open_ai_coworker/approvals.py`
- `src/open_ai_coworker/storage.py`
- `tests/test_open_ai_coworker.py`
- `tests/test_governance.py`
- `tests/test_ontology_memory.py`
- `tests/test_proposals.py`
- `tests/test_practices.py`
<!-- kb:generated:end -->
