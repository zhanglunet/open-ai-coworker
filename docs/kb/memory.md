# 团队记忆

- 需求 ID：`memory`
- 当前状态：已实现（v1）

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 4 条。rule/skill/fact 三类，纠正 supersede 不删旧。source_group 标注来源群；给某群起草时用 list_for_group 取记忆，不要直接用 list。skill 类条目是技能沉淀入口，流程见 docs/SKILLS.md。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - 类 `MemoryStore`：`add(self, kind, content, source, supersedes, source_group)`, `correct(self, entry_id, new_content, source)`, `list(self, kind, include_superseded)`, `list_for_group(self, group_id, policy, kind)`
- `src/open_ai_coworker/storage.py` — 状态文件的跨进程锁与原子写（纯标准库）。
  - 函数 `file_lock(path, suffix)`
  - 函数 `write_json(path, data)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/SKILLS.md`](../../docs/SKILLS.md) — 技能层：引用 Superpowers 与 livepowers

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`
- `tests/test_governance.py`：`SendGateTest`, `ConcurrencyTest`, `SharedInstanceTest`, `InboxTest`, `WebhookGateTest`, `MemoryIsolationTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `docs/SKILLS.md`
- `src/open_ai_coworker/memory.py`
- `src/open_ai_coworker/storage.py`
- `tests/test_open_ai_coworker.py`
- `tests/test_governance.py`
<!-- kb:generated:end -->
