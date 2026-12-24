# 团队记忆

- 需求 ID：`memory`
- 当前状态：已实现（v1）

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 4 条。rule/skill/fact 三类，纠正 supersede 不删旧。source_group 标注来源群；给某群起草时用 list_for_group 取记忆，不要直接用 list。skill 类条目是技能沉淀入口，流程见 docs/SKILLS.md。本体关联 about_person/about_project 存稳定编号（urn:onto:...），写入时原文引用经别名表解析、解析不了保留原文标记未解析；recall 按人/项目查、敏感群只报数量，history 看纠正链，link_rate 报关联率分母，见 docs/ontology-pilot.md。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - 类 `AliasResolver`：`from_file(cls, path)`, `resolve(self, ref, entity)`
  - 类 `MemoryStore`：`add(self, kind, content, source, supersedes, source_group, about_person, about_project, about_person_ref, about_project_ref)`, `correct(self, entry_id, new_content, source, about_person, about_project, about_person_ref, about_project_ref)`, `list(self, kind, include_superseded)`, `list_for_group(self, group_id, policy, kind)`, `split_for_group(self, entries, group_id, policy)`, `recall(self, about_person, about_project, kind, include_superseded, for_group, policy)`, `history(self, entry_id)`, `link_rate(self)`
  - 函数 `validate_link_urn(urn, entity)`
  - 函数 `entry_urn(entry)`
- `src/open_ai_coworker/storage.py` — 状态文件的跨进程锁与原子写（纯标准库）。
  - 函数 `file_lock(path, suffix)`
  - 函数 `write_json(path, data)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/SKILLS.md`](../../docs/SKILLS.md) — 技能层：引用 Superpowers 与 livepowers
- [`docs/ontology-pilot.md`](../../docs/ontology-pilot.md) — Ontology pilot: memory -> Person/Project

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_governance.py`：`SendGateTest`, `ConcurrencyTest`, `SharedInstanceTest`, `InboxTest`, `WebhookGateTest`, `MemoryIsolationTest`
- `tests/test_ontology_memory.py`：`OntologyMemoryTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `docs/SKILLS.md`
- `docs/ontology-pilot.md`
- `src/open_ai_coworker/memory.py`
- `src/open_ai_coworker/storage.py`
- `tests/test_open_ai_coworker.py`
- `tests/test_governance.py`
- `tests/test_ontology_memory.py`
<!-- kb:generated:end -->
